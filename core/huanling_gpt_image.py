"""
HuanLing GPT Image 图像生成节点（简化版）

调用逻辑参考 huanling_gpt_image_plugin.py：
- 提交到 /v1/images/generations/async 或 /v1/images/edits/async
- 轮询 task_id 对应的 /v1/images/tasks/{id}（或服务端返回的同源 poll_url）
- 比例 + 分辨率换算成 size；支持预设尺寸与自定义宽高
- 模型列表通过 GET /v1/images/models 动态拉取，不在节点里写死默认模型
"""

import asyncio
import base64
import gzip
import hashlib
import http.client
import json
import logging
import os
import random
import re
import ssl
import threading
import time
import zlib
from io import BytesIO
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote, unquote, urljoin, urlsplit, urlunsplit
from email.utils import parsedate_to_datetime
from datetime import timezone

import numpy as np
from PIL import Image
import torch

from cozy_comfyui.node import CozyBaseNode
from cozy_comfyui import InputType, deep_merge
from cozy_comfyui.lexicon import Lexicon

try:
    from server import PromptServer
except Exception:  # 单测/非 ComfyUI 环境没有 server 模块
    PromptServer = None

try:
    from aiohttp import web
except Exception:  # aiohttp 是 ComfyUI 的依赖，这里保持可独立导入
    web = None

logger = logging.getLogger(__name__)

# ==============================================================================
# === 常量 ===
# ==============================================================================

DEFAULT_API_BASE = "https://api.huanling.icu/v1"
API_KEY_ENV_NAMES = ("HUANLING_IMAGE_API_KEY", "HUANLING_API_KEY")
API_BASE_ENV_NAMES = ("HUANLING_IMAGE_API_BASE", "HUANLING_API_BASE")

PATH_MODELS = "/images/models"
PATH_GENERATIONS_ASYNC = "/images/generations/async"
PATH_EDITS_ASYNC = "/images/edits/async"
PATH_TASKS = "/images/tasks"

# 比例是节点侧包装：选中后忽略 size / custom_width / custom_height，
# 按分辨率换算成官方允许的 WxH，再按原 Images API 发送 size。
RATIO_NONE = "none"
RATIO_SIZE_MAP_1K: Dict[str, str] = {
    "1:1": "1024x1024",
    "3:2": "1536x1024",
    "2:3": "1024x1536",
    "4:3": "1280x960",
    "3:4": "960x1280",
    "5:4": "1280x1024",
    "4:5": "1024x1280",
    "16:9": "1536x864",
    "9:16": "864x1536",
    "2:1": "1536x768",
    "1:2": "768x1536",
    "21:9": "1792x768",
    "9:21": "768x1792",
    "3:1": "1920x640",
    "1:3": "640x1920",
}

# 2K 规格：常用比例使用主站专属规格；其余比例按 1K 比例放大到最长边不超过 2560。
# 上游按最长边判定分辨率档位，超过 2560 会被按 3K 计费，因此所有 2K 尺寸都压在 2560 以内。
RATIO_SIZE_MAP_2K: Dict[str, str] = {
    "1:1": "2048x2048",
    "3:2": "2496x1664",
    "2:3": "1664x2496",
    "4:3": "2304x1728",
    "3:4": "1728x2304",
    "5:4": "2240x1792",
    "4:5": "1792x2240",
    "16:9": "2560x1440",
    "9:16": "1440x2560",
    "2:1": "2560x1280",
    "1:2": "1280x2560",
    "21:9": "2464x1056",
    "9:21": "1056x2464",
    "3:1": "2544x848",
    "1:3": "848x2544",
}
RATIO_NAMES: Tuple[str, ...] = tuple(RATIO_SIZE_MAP_1K)
RATIO_ENUM: Tuple[str, ...] = (RATIO_NONE, *RATIO_NAMES)

RESOLUTION_1K = "1K"
RESOLUTION_2K = "2K"
RESOLUTION_ENUM: Tuple[str, ...] = (RESOLUTION_1K, RESOLUTION_2K)
DEFAULT_RESOLUTION = RESOLUTION_2K

PRESET_SIZES: Tuple[str, ...] = ("auto", "1024x1024", "1536x1024", "1024x1536")
CUSTOM_SIZE_VALUE = "custom"
DEFAULT_SIZE = "1024x1024"

QUALITY_OPTIONS: Tuple[str, ...] = ("auto", "low", "medium", "high", "xhigh", "max")
BACKGROUNDS: Tuple[str, ...] = ("auto", "opaque", "transparent")
OUTPUT_FORMATS: Tuple[str, ...] = ("png", "jpeg", "webp")

MAX_PROMPT_CHARS = 32_000
# 幻灵异步编辑接口当前本站最多接受 5 张源图片
MAX_IMAGE_INPUTS = 5
MAX_UPLOAD_BYTES = 50 * 1024 * 1024
MAX_DOWNLOAD_BYTES = 256 * 1024 * 1024

# 官方自定义尺寸约束：16 的倍数、宽高比 1:3–3:1、单边 ≤3840、总像素 655,360–8,294,400
_MIN_PIXELS = 655_360
_MAX_PIXELS = 8_294_400
_MAX_SIDE = 3_840
_MAX_2K_SIDE = 2_560
_MAX_ASPECT_RATIO = 3.0

# 提交/轮询超时。官方单任务最长约 30 分钟，默认轮询总超时留 5 分钟余量。
SUBMIT_TIMEOUT_SECONDS = 180.0
DEFAULT_TIMEOUT_SECONDS = 2100
DEFAULT_POLL_INTERVAL_SECONDS = 3
POLL_REQUEST_TIMEOUT_SECONDS = 30.0
POLL_INITIAL_WAIT_CAP_SECONDS = 30.0
POLL_MAX_CONSECUTIVE_ERRORS = 6

MODEL_CACHE_TTL = 120.0

_SIZE_RE = re.compile(r"^(\d+)x(\d+)$")
_TASK_PATH_RE = re.compile(r"/images/tasks/([^/?#]+)")

FAILED_STATUSES = {"failed", "error", "cancelled", "canceled", "interrupted"}
COMPLETED_STATUSES = {"completed", "succeed", "succeeded", "success", "done"}


# ==============================================================================
# === 错误与通用工具 ===
# ==============================================================================

class HuanLingError(RuntimeError):
    """统一的 HuanLing 请求错误，保留 HTTP 状态、错误码与原始响应。"""

    def __init__(
        self,
        message: str,
        *,
        status: Optional[int] = None,
        code: Optional[str] = None,
        payload: Any = None,
        task_id: Optional[str] = None,
        network: bool = False,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.payload = payload
        self.task_id = task_id
        self.network = network


def _extract_param(value: Any, default: Any = None) -> Any:
    """兼容 CozyBaseNode 的 INPUT_IS_LIST 行为：把 [x] 还原成 x。"""
    if isinstance(value, (list, tuple)):
        return value[0] if value else default
    return value if value is not None else default


def _as_int(value: Any, default: int, minimum: Optional[int] = None, maximum: Optional[int] = None) -> int:
    """把输入安全转成 int，并做区间裁剪。"""
    try:
        result = int(float(_extract_param(value, default)))
    except (TypeError, ValueError):
        result = default
    if minimum is not None:
        result = max(minimum, result)
    if maximum is not None:
        result = min(maximum, result)
    return result


def _as_str(value: Any, default: str = "") -> str:
    """把输入安全转成去空白的字符串。"""
    value = _extract_param(value, default)
    if value is None:
        return default
    return str(value).strip()


def _decode_body(raw: bytes) -> str:
    """把响应体解码成文本，优先 UTF-8。"""
    for encoding in ("utf-8", "gbk", "latin-1"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _preview(text: str, limit: int = 600) -> str:
    """截断长文本，避免日志/报错被巨量响应淹没。"""
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    return f"{text[:limit]}..."


def _looks_like_error(payload: Any) -> Optional[str]:
    """从响应里提取 API 侧的错误描述。"""
    if not isinstance(payload, dict):
        return None
    error = payload.get("error")
    if isinstance(error, dict):
        message = error.get("message") or error.get("detail")
        if isinstance(message, str) and message.strip():
            return message.strip()
        return _preview(json.dumps(error, ensure_ascii=False), 400)
    if isinstance(error, str) and error.strip():
        return error.strip()
    for key in ("message", "detail", "msg"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _error_code(payload: Any) -> Optional[str]:
    """提取 error.code / code。"""
    if not isinstance(payload, dict):
        return None
    error = payload.get("error")
    if isinstance(error, dict):
        code = error.get("code") or error.get("type")
        if isinstance(code, str) and code.strip():
            return code.strip()
    for key in ("code", "error_code"):
        code = payload.get(key)
        if isinstance(code, str) and code.strip():
            return code.strip()
    return None


def _normalize_api_base(raw: str) -> str:
    """
    规范化 Base URL，返回形如 https://api.huanling.icu/v1 的根地址。

    允许用户填写域名、带 /v1 的地址，或直接粘贴完整 endpoint。
    """
    base = (raw or "").strip()
    if not base:
        for env_name in API_BASE_ENV_NAMES:
            value = os.environ.get(env_name, "").strip()
            if value:
                base = value
                break
    base = base or DEFAULT_API_BASE
    base = base.rstrip("/")
    if "://" not in base:
        base = f"https://{base}"
    parts = urlsplit(base)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise ValueError(f"api_base 非法: {raw}")

    # 允许用户直接粘贴 endpoint，裁掉已知接口路径
    path = parts.path.rstrip("/")
    path = re.sub(
        r"/images/(?:models|generations|edits|tasks)(?:/.*)?$",
        "",
        path,
        flags=re.IGNORECASE,
    )
    if not path.lower().endswith("/v1"):
        path = f"{path}/v1" if path else "/v1"
    normalized = urlunsplit((parts.scheme, parts.netloc, path, "", ""))
    return normalized.rstrip("/")


def _resolve_api_key(raw_key: str) -> str:
    """API Key 优先取节点输入，其次读取环境变量。"""
    api_key = (raw_key or "").strip()
    if not api_key:
        for env_name in API_KEY_ENV_NAMES:
            value = os.environ.get(env_name, "").strip()
            if value:
                api_key = value
                break
    if not api_key:
        names = " / ".join(API_KEY_ENV_NAMES)
        raise ValueError(f"请填写 HuanLing API Key（节点参数 api_key），或设置环境变量 {names}")
    return api_key


def _auth_header(api_key: str) -> str:
    """允许填写裸 Key 或已带 Bearer 前缀的 Key。"""
    api_key = (api_key or "").strip()
    return api_key if api_key.lower().startswith("bearer ") else f"Bearer {api_key}"


# ==============================================================================
# === 尺寸换算 ===
# ==============================================================================

def _ratio_is_disabled(raw: Any) -> bool:
    """比例是否等价于「无」；此时不参与尺寸换算。"""
    return str(raw or "").strip() in ("", "无", "none", "None", "NONE", "auto", "AUTO")


def _normalize_pixel_size(
    raw: str, *, field: str = "size", max_side: int = _MAX_SIDE
) -> str:
    """按官方约束归一化 宽x高；不合法时抛出 ValueError。"""
    text = raw.strip().lower().replace("×", "x").replace("*", "x")
    match = _SIZE_RE.match(text)
    if not match:
        raise ValueError(f"不支持的 {field}: {raw!r}，应为 auto 或 宽x高（例如 1024x1024）")
    width, height = int(match.group(1)), int(match.group(2))
    if width <= 0 or height <= 0:
        raise ValueError(f"不支持的 {field}: {raw!r}")
    if width % 16 != 0 or height % 16 != 0:
        raise ValueError(f"{field} 的宽高必须是 16 的倍数: {width}x{height}")
    if max(width, height) > max_side:
        raise ValueError(f"{field} 单边不能超过 {max_side} 像素: {width}x{height}")
    if max(width, height) / min(width, height) > _MAX_ASPECT_RATIO + 1e-9:
        raise ValueError(f"{field} 宽高比需在 1:3–3:1 之间: {width}x{height}")
    pixels = width * height
    if pixels < _MIN_PIXELS or pixels > _MAX_PIXELS:
        raise ValueError(
            f"{field} 总像素需在 {_MIN_PIXELS}–{_MAX_PIXELS} 之间: {width}x{height}（{pixels}）"
        )
    return f"{width}x{height}"


def _ratio_pixel_size(ratio: str, resolution: str) -> str:
    """比例 + 分辨率 → 实际请求的 宽x高。"""
    if resolution == RESOLUTION_1K:
        size = RATIO_SIZE_MAP_1K[ratio]
        max_side = _MAX_SIDE
    else:
        size = RATIO_SIZE_MAP_2K[ratio]
        # 2K 最长边硬性限制在 2560 以内（超过会被上游按 3K 判定）
        max_side = _MAX_2K_SIDE
    return _normalize_pixel_size(
        size, field=f"比例 {ratio} 的 {resolution} 尺寸", max_side=max_side
    )


def _request_size(
    ratio: str,
    resolution: str,
    size: str,
    custom_width: int,
    custom_height: int,
) -> str:
    """计算实际发送给 Images API 的 size 字段。"""
    if ratio != RATIO_NONE:
        return _ratio_pixel_size(ratio, resolution)
    if size == CUSTOM_SIZE_VALUE:
        if custom_width <= 0 or custom_height <= 0:
            raise ValueError("尺寸选择「自定义」时，请填写自定义宽度和高度")
        return _normalize_pixel_size(
            f"{custom_width}x{custom_height}", field="自定义尺寸"
        )
    if size in PRESET_SIZES:
        return size
    return _normalize_pixel_size(size, field="size")


def _parse_retry_after(raw: Any) -> Optional[float]:
    """解析 Retry-After（只接受 0~3600 秒的数字）。"""
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        seconds = float(raw.strip())
    except ValueError:
        return None
    if seconds <= 0 or seconds > 3600:
        return None
    return seconds


def _task_id_from_location(location: Any) -> str:
    """从 Location / poll_url 的路径末段提取任务 ID。"""
    if not isinstance(location, str) or not location.strip():
        return ""
    path = location.strip().split("?", 1)[0].split("#", 1)[0].rstrip("/")
    return unquote(path.rsplit("/", 1)[-1].strip())


def _is_same_origin(url: str, base_url: str) -> bool:
    try:
        target = urlsplit(url)
        base = urlsplit(base_url)
    except ValueError:
        return False
    return (
        target.scheme.lower() == base.scheme.lower()
        and target.netloc.lower() == base.netloc.lower()
    )


def _resolve_poll_url(base_url: str, raw: Any, *, task_id: str) -> str:
    """解析任务查询地址；查询会带 API Key，因此只接受与基准地址同源的绝对 URL。"""
    value = raw.strip() if isinstance(raw, str) else ""
    if not value:
        return f"{base_url}{PATH_TASKS}/{quote(task_id, safe='')}"
    if value.startswith(("http://", "https://")):
        if _is_same_origin(value, base_url):
            return value
        logger.warning(
            "[HuanLing GPT Image] 返回跨域 poll_url，已改用基准地址构造 task_id=%s",
            task_id,
        )
        return f"{base_url}{PATH_TASKS}/{quote(task_id, safe='')}"
    base_parts = urlsplit(base_url)
    base_path = base_parts.path.rstrip("/")
    origin = f"{base_parts.scheme}://{base_parts.netloc}"
    if value.startswith("/"):
        # 服务端可能返回带 /v1 前缀的路径；基准地址本身也带 /v1，需避免拼成 /v1/v1
        if base_path and value.startswith(base_path + "/"):
            return origin + value
        if value.startswith("/v1/"):
            return origin + value
        return f"{base_url}{value}"
    if value.startswith("v1/"):
        return f"{origin}/{value}"
    return f"{base_url}/{value}"


# ==============================================================================
# === 轻量 HTTP 客户端（不引入 requests 依赖） ===
# ==============================================================================

def _ssl_context() -> ssl.SSLContext:
    """兼容企业代理/自签证书链；可用 WBLESS_SSL_VERIFY=0 临时关闭校验。"""
    context = ssl.create_default_context()
    flag = os.environ.get("WBLESS_SSL_VERIFY", "1").strip().lower()
    if flag in ("0", "false", "no", "off"):
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    return context


def _decompress_body(raw: bytes, headers: Dict[str, str]) -> bytes:
    """http.client 不会自动解压响应体，这里按 Content-Encoding 处理。"""
    encoding = (headers.get("content-encoding") or "").strip().lower()
    if not raw or not encoding:
        return raw
    if encoding == "gzip":
        try:
            return gzip.decompress(raw)
        except Exception:
            return raw
    if encoding == "deflate":
        try:
            return zlib.decompress(raw)
        except Exception:
            try:
                return zlib.decompress(raw, -zlib.MAX_WBITS)
            except Exception:
                return raw
    return raw


def _http_request(
    method: str,
    url: str,
    headers: Optional[Dict[str, str]] = None,
    body: Optional[bytes] = None,
    timeout: float = 120.0,
) -> Tuple[int, bytes, Dict[str, str]]:
    """发起一次请求，返回 (status, raw_body, lower_headers)。网络异常转为 HuanLingError。"""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https"):
        raise HuanLingError(f"不支持的 URL 协议: {url}")
    is_https = parts.scheme == "https"
    port = parts.port or (443 if is_https else 80)
    conn_class = http.client.HTTPSConnection if is_https else http.client.HTTPConnection
    host = parts.hostname or ""
    if not host:
        raise HuanLingError(f"URL 缺少主机名: {url}")
    host_label = f"{host}:{parts.port}" if parts.port else host
    path = parts.path or "/"
    if parts.query:
        path = f"{path}?{parts.query}"

    request_headers = dict(headers or {})
    request_headers.setdefault("Host", host_label)
    request_headers.setdefault("Accept", "application/json")
    request_headers.setdefault("User-Agent", "ComfyUI-WBLESS/HuanLing")

    conn = None
    try:
        if is_https:
            conn = conn_class(host, port, timeout=timeout, context=_ssl_context())
        else:
            conn = conn_class(host, port, timeout=timeout)
        conn.request(method, path, body=body, headers=request_headers)
        response = conn.getresponse()
        raw = response.read()
        response_headers = {k.lower(): v for k, v in response.getheaders()}
        raw = _decompress_body(raw, response_headers)
        return response.status, raw, response_headers
    except (OSError, http.client.HTTPException, ssl.SSLError) as exc:
        raise HuanLingError(f"网络请求失败: {exc}", network=True) from exc
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _request_json(
    method: str,
    url: str,
    headers: Optional[Dict[str, str]] = None,
    body: Optional[bytes] = None,
    timeout: float = 120.0,
) -> Tuple[int, Any, str, Dict[str, str]]:
    """请求并尝试解析 JSON；解析失败时把原始文本一并返回。"""
    status, raw, response_headers = _http_request(method, url, headers, body, timeout)
    text = _decode_body(raw)
    try:
        payload = json.loads(text) if text.strip() else {}
    except ValueError:
        payload = None
    return status, payload, text, response_headers


def _download_bytes(url: str, timeout: float = 120.0, max_redirects: int = 5) -> bytes:
    """下载结果图片字节；结果地址可能是签名 CDN 跳转，不携带任何 API Key。"""
    current = url
    for _ in range(max_redirects + 1):
        parts = urlsplit(current)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise HuanLingError(f"结果图片 URL 非法: {_preview(current, 160)}")
        is_https = parts.scheme == "https"
        port = parts.port or (443 if is_https else 80)
        conn_class = http.client.HTTPSConnection if is_https else http.client.HTTPConnection
        path = parts.path or "/"
        if parts.query:
            path = f"{path}?{parts.query}"
        conn = None
        try:
            if is_https:
                conn = conn_class(parts.hostname, port, timeout=timeout, context=_ssl_context())
            else:
                conn = conn_class(parts.hostname, port, timeout=timeout)
            conn.request(
                "GET",
                path,
                headers={"Accept": "image/*,*/*;q=0.8", "User-Agent": "ComfyUI-WBLESS"},
            )
            response = conn.getresponse()
            status = response.status
            response_headers = {k.lower(): v for k, v in response.getheaders()}
            if status in (301, 302, 303, 307, 308):
                location = response_headers.get("location")
                if not location:
                    raise HuanLingError("结果图片重定向缺少 Location")
                current = urljoin(current, location)
                continue
            if status != 200:
                raise HuanLingError(f"下载结果图片失败：HTTP {status}")
            chunks: List[bytes] = []
            total = 0
            while True:
                chunk = response.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_DOWNLOAD_BYTES:
                    raise HuanLingError(
                        f"结果图片超过 {MAX_DOWNLOAD_BYTES // 1048576}MB 下载上限"
                    )
                chunks.append(chunk)
            raw = b"".join(chunks)
            return _decompress_body(raw, response_headers)
        except (OSError, http.client.HTTPException, ssl.SSLError) as exc:
            raise HuanLingError(f"下载结果图片网络异常: {exc}", network=True) from exc
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
    raise HuanLingError("下载结果图片跳转次数过多")


# ==============================================================================
# === 模型目录（前端动态拉取用） ===
# ==============================================================================

_CATALOG_CACHE: Dict[Tuple[str, str], Tuple[float, List[Dict[str, Any]]]] = {}
_CATALOG_LOCK = threading.Lock()


def _key_fingerprint(api_key: str) -> str:
    """缓存键只保存 Key 的哈希，不落原始密钥。"""
    return hashlib.sha256((api_key or "").encode("utf-8")).hexdigest()[:16]


def _normalize_catalog_payload(payload: Any) -> List[Dict[str, Any]]:
    """
    把 GET /v1/images/models 的响应统一成 [{"id", "image_capability"}]。

    目录通常是 {"data": [...]}，这里同时兼容 models/items/裸数组。
    """
    raw: List[Any]
    if isinstance(payload, list):
        raw = payload
    elif isinstance(payload, dict):
        raw = []
        for key in ("data", "models", "items", "result"):
            value = payload.get(key)
            if isinstance(value, list):
                raw = value
                break
            if isinstance(value, dict):
                nested = next(
                    (
                        value.get(sub)
                        for sub in ("data", "models", "items")
                        if isinstance(value.get(sub), list)
                    ),
                    None,
                )
                if isinstance(nested, list):
                    raw = nested
                    break
    else:
        raw = []

    models: List[Dict[str, Any]] = []
    seen = set()
    for item in raw:
        if isinstance(item, str):
            model_id = item.strip()
            capability: Dict[str, Any] = {}
        elif isinstance(item, dict):
            candidate = item.get("id") or item.get("model") or item.get("name")
            if not isinstance(candidate, str):
                continue
            model_id = candidate.strip()
            capability = item.get("image_capability")
            if not isinstance(capability, dict):
                capability = item.get("image_capabilities")
            if not isinstance(capability, dict):
                capability = {}
        else:
            continue
        if not model_id or model_id in seen:
            continue
        seen.add(model_id)
        models.append({"id": model_id, "image_capability": dict(capability)})
    return models


def _fetch_image_models(
    api_base: str,
    api_key: str,
    timeout: float = 30.0,
    use_cache: bool = True,
    refresh: bool = False,
) -> List[Dict[str, Any]]:
    """拉取当前 Key 分组的生图模型目录，带进程内缓存。"""
    api_base = _normalize_api_base(api_base)
    cache_key = (api_base, _key_fingerprint(api_key))
    now = time.time()
    if use_cache and not refresh:
        with _CATALOG_LOCK:
            entry = _CATALOG_CACHE.get(cache_key)
            if entry is not None and now - entry[0] < MODEL_CACHE_TTL:
                return entry[1]

    headers = {"Authorization": _auth_header(api_key), "Accept": "application/json"}
    try:
        status, payload, text, _ = _request_json(
            "GET", f"{api_base}{PATH_MODELS}", headers, None, timeout
        )
    except HuanLingError as exc:
        raise HuanLingError(
            f"读取模型目录失败: {exc}",
            status=exc.status,
            code=exc.code,
            payload=exc.payload,
            network=exc.network,
        ) from exc
    if status != 200:
        detail = _looks_like_error(payload) or _preview(text)
        raise HuanLingError(
            f"读取模型目录失败：HTTP {status}{f' - {detail}' if detail else ''}",
            status=status,
            code=_error_code(payload),
            payload=payload,
        )
    if payload is None:
        raise HuanLingError(f"模型目录响应不是合法 JSON：{_preview(text)}")

    models = _normalize_catalog_payload(payload)
    with _CATALOG_LOCK:
        for key, (timestamp, _) in list(_CATALOG_CACHE.items()):
            if now - timestamp > MODEL_CACHE_TTL * 4:
                _CATALOG_CACHE.pop(key, None)
        _CATALOG_CACHE[cache_key] = (time.time(), models)
    return models


# ==============================================================================
# === 参考图输入端口 ===
# ==============================================================================

_MISSING = object()


def _image_input_spec(index: int) -> Tuple[str, Dict[str, Any]]:
    """单个参考图槽位的 ComfyUI 类型定义。"""
    return ("IMAGE", {
        "lazy": False,
        "tooltip": f"参考图 {index}。连上后会自动追加下一个端口，最多 {MAX_IMAGE_INPUTS} 张。",
    })


class OptionalImageInputs(dict):
    """
    参考图端口映射：只显示 image_1，但对任意 image_N 都返回类型定义。

    ComfyUI 会把 optional 中声明的输入全部渲染出来，因此这里只让 image_1 出现在迭代结果中，
    同时让校验/执行期对任意 image_N 都能通过；真正的端口由前端按连接情况动态添加。
    """

    def __init__(self) -> None:
        super().__init__({"image_1": _image_input_spec(1)})

    @staticmethod
    def _slot_index(key: Any) -> Optional[int]:
        if not isinstance(key, str) or not key.startswith("image_"):
            return None
        suffix = key[len("image_"):]
        if not suffix.isdigit():
            return None
        index = int(suffix)
        return index if 1 <= index <= MAX_IMAGE_INPUTS else None

    def __contains__(self, key: Any) -> bool:
        return self._slot_index(key) is not None or super().__contains__(key)

    def get(self, key: Any, default: Any = None) -> Any:
        if self._slot_index(key) is not None and not super().__contains__(key):
            return _image_input_spec(int(str(key)[len("image_"):]))
        return super().get(key, default)

    def __getitem__(self, key: Any) -> Any:
        value = self.get(key, _MISSING)
        if value is _MISSING:
            raise KeyError(key)
        return value


# ==============================================================================
# === 模型目录查询路由（前端避免 CORS，并支持服务端环境变量 Key） ===
# ==============================================================================

def _register_routes() -> None:
    if PromptServer is None or web is None:
        return
    try:
        routes = PromptServer.instance.routes

        @routes.post("/wbless/huanling/models")
        async def _wbless_huanling_models(request):
            try:
                body = await request.json()
            except Exception:
                return web.json_response(
                    {"error": {"message": "请求体不是合法 JSON"}}, status=400
                )
            if not isinstance(body, dict):
                return web.json_response(
                    {"error": {"message": "请求体必须是 JSON 对象"}}, status=400
                )

            api_key = str(body.get("api_key") or "").strip()
            if not api_key:
                for env_name in API_KEY_ENV_NAMES:
                    api_key = os.environ.get(env_name, "").strip()
                    if api_key:
                        break
            if not api_key:
                names = " / ".join(API_KEY_ENV_NAMES)
                return web.json_response(
                    {"error": {"message": f"请填写 api_key，或设置环境变量 {names}"}},
                    status=400,
                )

            try:
                api_base = _normalize_api_base(str(body.get("api_base") or ""))
            except Exception as exc:
                return web.json_response(
                    {"error": {"message": str(exc)}}, status=400
                )

            refresh = bool(body.get("refresh"))
            try:
                models = await asyncio.to_thread(
                    _fetch_image_models,
                    api_base,
                    api_key,
                    30.0,
                    not refresh,
                    refresh,
                )
            except HuanLingError as exc:
                status = (
                    exc.status
                    if isinstance(exc.status, int) and 400 <= exc.status < 600
                    else 502
                )
                return web.json_response(
                    {"error": {"message": str(exc), "status": exc.status}},
                    status=status,
                )
            except Exception as exc:
                logger.warning("[HuanLing GPT Image] 拉取模型目录异常: %s", exc)
                return web.json_response(
                    {"error": {"message": f"获取模型列表失败：{exc}"}}, status=502
                )

            return web.json_response({"object": "list", "data": models})

    except Exception as exc:
        logger.warning("[HuanLing GPT Image] 注册模型列表接口失败: %s", exc)


_register_routes()


# ==============================================================================
# === multipart ===
# ==============================================================================

def _build_multipart(
    fields: Dict[str, Any],
    files: List[Tuple[str, str, str, bytes]],
) -> Tuple[bytes, str]:
    """构造 multipart/form-data；单图用 image，多图用重复 image[] 字段。"""
    boundary = f"----WBLESSHuanLing{random.randint(10 ** 11, 10 ** 12 - 1)}"
    chunks: List[bytes] = []
    for key, value in fields.items():
        if value is None:
            continue
        if isinstance(value, bool):
            value = "true" if value else "false"
        chunks.append(f"--{boundary}\r\n".encode("utf-8"))
        chunks.append(
            f'Content-Disposition: form-data; name="{key}"\r\n\r\n'.encode("utf-8")
        )
        chunks.append(str(value).encode("utf-8"))
        chunks.append(b"\r\n")
    for field, filename, mime, data in files:
        safe_name = str(filename).replace('"', "_").replace("\r", "").replace("\n", "")
        chunks.append(f"--{boundary}\r\n".encode("utf-8"))
        chunks.append(
            (
                f'Content-Disposition: form-data; name="{field}"; '
                f'filename="{safe_name}"\r\n'
            ).encode("utf-8")
        )
        chunks.append(f"Content-Type: {mime}\r\n\r\n".encode("utf-8"))
        chunks.append(data)
        chunks.append(b"\r\n")
    chunks.append(f"--{boundary}--\r\n".encode("utf-8"))
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


# ==============================================================================
# === 节点 ===
# ==============================================================================

class HuanLingGptImageNode(CozyBaseNode):
    """
    HuanLing GPT Image 图像生成

    文生图走 /v1/images/generations/async；连接参考图后走 /v1/images/edits/async。
    提交后轮询任务，输出接口返回的全部图片。
    """

    NAME = "HuanLing GPT Image"
    FUNCTION = "run"
    DESCRIPTION = (
        "HuanLing GPT Image generation via async OpenAI Images compatible protocol "
        "(text-to-image / multi-reference image edit)."
    )

    @classmethod
    def INPUT_TYPES(cls) -> InputType:
        d = super().INPUT_TYPES()
        optional_inputs: Dict[str, Any] = OptionalImageInputs()
        d = deep_merge(d, {
            "required": {
                # ---- 鉴权与地址 ----
                "api_key": ("STRING", {
                    "default": "",
                    "multiline": False,
                    "placeholder": "HuanLing API Key；留空读取环境变量",
                    "tooltip": (
                        "HuanLing 生图分组的 API Key（Bearer）。留空时读取环境变量 "
                        "HUANLING_IMAGE_API_KEY / HUANLING_API_KEY。"
                    ),
                }),
                "api_base": ("STRING", {
                    "default": DEFAULT_API_BASE,
                    "multiline": False,
                    "placeholder": DEFAULT_API_BASE,
                    "tooltip": (
                        f"API Base URL，默认 {DEFAULT_API_BASE}；留空读取环境变量 "
                        "HUANLING_IMAGE_API_BASE / HUANLING_API_BASE。"
                    ),
                }),

                # ---- 提示词与模型 ----
                "prompt": ("STRING", {
                    "default": "",
                    "multiline": True,
                    "placeholder": "图像描述或编辑要求",
                    "tooltip": "图像生成的文本描述或参考图编辑要求，最长 32000 字符。",
                }),
                "model": ("STRING", {
                    "default": "",
                    "multiline": False,
                    "placeholder": "填写 API Key 后刷新模型列表并选择模型",
                    "tooltip": (
                        "模型 ID。前端会从 GET /v1/images/models 拉取当前 Key 分组的可用模型；"
                        "节点不内置默认模型列表。"
                    ),
                }),

                # ---- 尺寸（比例优先，与原插件一致） ----
                "ratio": ("STRING", {
                    "default": RATIO_NONE,
                    "multiline": False,
                    "placeholder": "none 或 1:1、16:9 等比例",
                    "tooltip": (
                        "比例选择非 none 时忽略 size / custom_width / custom_height，"
                        "按「分辨率」换算成实际请求尺寸。"
                    ),
                }),
                "resolution": ("STRING", {
                    "default": DEFAULT_RESOLUTION,
                    "multiline": False,
                    "placeholder": "1K 或 2K",
                    "tooltip": (
                        "比例非 none 时生效：1K 使用 1K 基准尺寸；2K 使用 2K 规格"
                        "（最长边限制在 2560 内，避免被上游按 3K 判定）。"
                    ),
                }),
                "size": ("STRING", {
                    "default": DEFAULT_SIZE,
                    "multiline": False,
                    "placeholder": "auto / 1024x1024 / 1536x1024 / 1024x1536 / custom",
                    "tooltip": (
                        "比例选择 none 时生效。custom 使用下方自定义宽高；"
                        "自定义尺寸需为 16 的倍数、宽高比 1:3–3:1、单边 ≤3840、"
                        "总像素 655,360–8,294,400。"
                    ),
                }),
                "custom_width": ("INT", {
                    "default": 0, "min": 0, "max": _MAX_SIDE, "step": 16,
                    "tooltip": "仅 size=custom 且 ratio=none 时生效。",
                }),
                "custom_height": ("INT", {
                    "default": 0, "min": 0, "max": _MAX_SIDE, "step": 16,
                    "tooltip": "仅 size=custom 且 ratio=none 时生效。",
                }),

                # ---- 质量 / 背景 / 输出格式 ----
                "quality": ("STRING", {
                    "default": "auto",
                    "multiline": False,
                    "placeholder": "auto / low / medium / high / xhigh / max",
                    "tooltip": (
                        "画质参数。不同模型支持范围不同（部分模型额外支持 xhigh/max），"
                        "以所选模型实际能力为准。"
                    ),
                }),
                "background": ("STRING", {
                    "default": "auto",
                    "multiline": False,
                    "placeholder": "auto / opaque / transparent",
                    "tooltip": "背景参数；transparent 需要 png 或 webp 输出格式。",
                }),
                "output_format": ("STRING", {
                    "default": "png",
                    "multiline": False,
                    "placeholder": "png / jpeg / webp",
                    "tooltip": "输出编码格式。",
                }),

                # ---- 异步轮询控制 ----
                "timeout": ("INT", {
                    "default": DEFAULT_TIMEOUT_SECONDS, "min": 60, "max": 3600, "step": 30,
                    "tooltip": "轮询任务的总超时时间（秒），默认 2100 秒（35 分钟）。",
                }),
                "poll_interval": ("INT", {
                    "default": DEFAULT_POLL_INTERVAL_SECONDS, "min": 1, "max": 60, "step": 1,
                    "tooltip": "轮询间隔（秒）；服务端返回 Retry-After 时优先采用。",
                }),
            },
            "optional": optional_inputs,
        })
        return Lexicon._parse(d)

    RETURN_TYPES = ("IMAGE", "STRING")
    RETURN_NAMES = ("images", "response")
    OUTPUT_IS_LIST = (True, False)

    @classmethod
    def IS_CHANGED(cls, *args, **kwargs):
        """强制禁用缓存，确保每次执行都真正调用 API。"""
        return time.time()

    # ------------------------------------------------------------------
    # 图像编解码
    # ------------------------------------------------------------------

    @staticmethod
    def _tensor_to_pil(image_tensor: Any) -> Image.Image:
        """把 ComfyUI 的 IMAGE tensor 转成 PIL Image（保留 alpha）。"""
        if isinstance(image_tensor, (list, tuple)):
            if not image_tensor:
                raise ValueError("图像输入为空")
            image_tensor = image_tensor[0]
        if not isinstance(image_tensor, torch.Tensor):
            image_tensor = torch.as_tensor(image_tensor)

        tensor = image_tensor.detach().cpu()
        if tensor.ndim == 4:
            tensor = tensor[0]
        if tensor.ndim == 2:
            tensor = tensor.unsqueeze(-1)
        if tensor.ndim != 3:
            raise ValueError(f"图像张量维度错误: {tuple(tensor.shape)}")

        channels = tensor.shape[-1]
        array = tensor.clamp(0.0, 1.0).mul(255).round().to(torch.uint8).numpy()
        if channels == 1:
            array = array[..., 0]
        elif channels == 2:
            array = array[..., :2]
        elif channels == 3:
            array = array[..., :3]
        elif channels >= 4:
            array = array[..., :4]
        else:
            raise ValueError(f"不支持的通道数: {channels}")
        return Image.fromarray(array)

    @staticmethod
    def _pil_to_png_bytes(image: Image.Image) -> bytes:
        """编码为 PNG（无损，保留透明通道）。"""
        buffer = BytesIO()
        image.save(buffer, format="PNG", compress_level=6)
        return buffer.getvalue()

    @staticmethod
    def _pil_to_jpeg_bytes(image: Image.Image, quality: int = 92) -> bytes:
        """编码为 JPEG（压掉 alpha，用于超出上传限制时降级）。"""
        if image.mode in ("RGBA", "LA", "P"):
            rgba = image.convert("RGBA")
            background = Image.new("RGB", rgba.size, (255, 255, 255))
            background.paste(rgba, mask=rgba.split()[-1])
            image = background
        elif image.mode != "RGB":
            image = image.convert("RGB")
        buffer = BytesIO()
        image.save(buffer, format="JPEG", quality=quality)
        return buffer.getvalue()

    def _encode_upload(self, image_tensor: Any, slot: int) -> Tuple[bytes, str, str, bool, bool]:
        """
        把输入图像编码为待上传字节。

        返回 (bytes, filename, mime, fell_back_to_jpeg, downscaled)。
        优先 PNG 保留透明通道；超过 50MB 时降级 JPEG，仍超出则逐级缩小。
        """
        pil_image = self._tensor_to_pil(image_tensor)
        data = self._pil_to_png_bytes(pil_image)
        if len(data) <= MAX_UPLOAD_BYTES:
            return data, f"ref_image_{slot}.png", "image/png", False, False

        logger.warning(
            "[HuanLing GPT Image] 参考图 %s PNG 体积 %.2fMB 超过 50MB 限制，尝试降级为 JPEG（透明通道会丢失）",
            slot,
            len(data) / 1048576,
        )
        data = self._pil_to_jpeg_bytes(pil_image)
        if len(data) <= MAX_UPLOAD_BYTES:
            return data, f"ref_image_{slot}.jpg", "image/jpeg", True, False

        resample = getattr(getattr(Image, "Resampling", Image), "LANCZOS", 1)
        for scale in (0.8, 0.64, 0.5, 0.4, 0.3):
            new_size = (
                max(64, int(pil_image.width * scale)),
                max(64, int(pil_image.height * scale)),
            )
            resized = pil_image.resize(new_size, resample)
            data = self._pil_to_jpeg_bytes(resized, quality=88)
            if len(data) <= MAX_UPLOAD_BYTES:
                logger.warning(
                    "[HuanLing GPT Image] 参考图 %s 已缩放到 %sx%s 并转为 JPEG 上传",
                    slot,
                    new_size[0],
                    new_size[1],
                )
                return data, f"ref_image_{slot}.jpg", "image/jpeg", True, True
        raise ValueError(f"参考图 {slot} 压缩后仍超过 50MB 上传限制，请先缩小图片")

    @staticmethod
    def _bytes_to_tensor(data: bytes) -> torch.Tensor:
        """把图片字节流转成 ComfyUI IMAGE tensor（有 alpha 则保留 4 通道）。"""
        image = Image.open(BytesIO(data))
        try:
            image.seek(0)
        except Exception:
            pass
        if image.mode not in ("RGB", "RGBA", "L", "LA"):
            has_alpha = "A" in image.getbands() or (
                image.mode == "P" and "transparency" in image.info
            )
            image = image.convert("RGBA" if has_alpha else "RGB")
        array = np.array(image).astype(np.float32) / 255.0
        if array.ndim == 2:
            array = array[:, :, None]
        return torch.from_numpy(array)[None, ...]

    @staticmethod
    def _decode_base64_image(raw: str, task_id: Optional[str], index: int) -> bytes:
        """解码 base64 结果（兼容 data: URL 前缀）。"""
        value = (raw or "").strip()
        if value.startswith("data:"):
            _, _, value = value.partition(",")
        try:
            return base64.b64decode(value, validate=False)
        except Exception as exc:
            raise ValueError(
                f"任务 {task_id or '未知'} 第 {index} 张图片 base64 解码失败: {exc}"
            ) from exc

    # ------------------------------------------------------------------
    # 参考图收集
    # ------------------------------------------------------------------

    @staticmethod
    def _slot_has_content(value: Any) -> bool:
        """未连接槽位可能是 None / [] / [None]，这些都不算有参考图。"""
        if value is None:
            return False
        if isinstance(value, (list, tuple)):
            return any(item is not None for item in value)
        return True

    def _collect_reference_tensors(self, kw: Dict[str, Any]) -> List[Tuple[int, Any]]:
        """按端口顺序收集已连接的参考图。"""
        references: List[Tuple[int, Any]] = []
        for index in range(1, MAX_IMAGE_INPUTS + 1):
            value = kw.get(f"image_{index}")
            if not self._slot_has_content(value):
                continue
            if isinstance(value, (list, tuple)):
                value = next(item for item in value if item is not None)
            references.append((index, value))
        return references

    # ------------------------------------------------------------------
    # 提交与轮询
    # ------------------------------------------------------------------

    @staticmethod
    def _parse_task_handle(
        status: int,
        payload: Any,
        text: str,
        headers: Dict[str, str],
        api_base: str,
    ) -> Dict[str, Any]:
        """解析 /async 提交响应，得到 task_id、poll_url、状态与 Retry-After。"""
        location = headers.get("location")
        if not isinstance(payload, dict):
            task_id = _task_id_from_location(location)
            if task_id:
                return {
                    "task_id": task_id,
                    "poll_url": _resolve_poll_url(api_base, location, task_id=task_id),
                    "status": "processing",
                    "retry_after": _parse_retry_after(headers.get("retry-after")),
                }
            raise HuanLingError(
                f"幻灵提交响应不是合法 JSON 任务对象：{_preview(text)}",
                status=502,
                payload=payload,
            )

        task_id = payload.get("task_id") or payload.get("id")
        if not isinstance(task_id, str) or not task_id.strip():
            task_id = _task_id_from_location(location)
        if not task_id:
            raise HuanLingError(
                f"幻灵提交响应缺少 task_id：{_preview(text)}",
                status=502,
                payload=payload,
            )
        task_id = task_id.strip()
        return {
            "task_id": task_id,
            "poll_url": _resolve_poll_url(
                api_base,
                payload.get("poll_url") or location,
                task_id=task_id,
            ),
            "status": str(payload.get("status") or "").strip().lower(),
            "retry_after": _parse_retry_after(headers.get("retry-after")),
        }

    def _submit_task(
        self,
        *,
        api_base: str,
        api_key: str,
        body_bytes: bytes,
        content_type: str,
        endpoint: str,
        log_summary: str,
    ) -> Dict[str, Any]:
        """提交异步任务；网络异常时不自动重提（该接口无提交幂等保证）。"""
        url = f"{api_base}{endpoint}"
        headers = {
            "Authorization": _auth_header(api_key),
            "Accept": "application/json",
            "Content-Type": content_type,
            "Content-Length": str(len(body_bytes)),
        }
        logger.info("[HuanLing GPT Image] 提交任务 url=%s %s", url, log_summary)
        try:
            status, payload, text, response_headers = _request_json(
                "POST", url, headers, body_bytes, timeout=SUBMIT_TIMEOUT_SECONDS
            )
        except HuanLingError as exc:
            if not exc.network:
                raise
            raise HuanLingError(
                f"幻灵异步提交网络异常或超时（{SUBMIT_TIMEOUT_SECONDS:.0f}s）: {exc}；"
                "未取得 task_id 前请勿盲目重试（接口无提交幂等保证）",
                network=True,
            ) from exc

        detail = _looks_like_error(payload)
        suffix = f"：{detail}" if detail else ""
        code = _error_code(payload)
        if status in (401, 403):
            raise HuanLingError(
                f"幻灵 API Key 无效、分组未开放生图或无权限（HTTP {status}）{suffix}",
                status=status,
                code=code,
                payload=payload,
            )
        if status == 402:
            raise HuanLingError(
                f"幻灵账户余额不足或额度受限{suffix}",
                status=status,
                code=code,
                payload=payload,
            )
        if status == 404:
            raise HuanLingError(
                f"幻灵接口或模型不存在（HTTP 404）{suffix}",
                status=status,
                code=code,
                payload=payload,
            )
        if status == 429:
            raise HuanLingError(
                f"幻灵提交触发限流，请稍后重试{suffix}",
                status=status,
                code=code,
                payload=payload,
            )
        if status >= 500:
            raise HuanLingError(
                f"幻灵上游异常 HTTP {status}{suffix}",
                status=status,
                code=code,
                payload=payload,
            )
        if status not in (200, 202):
            raise HuanLingError(
                f"幻灵拒绝了提交请求 HTTP {status}{suffix}",
                status=status,
                code=code,
                payload=payload,
            )

        handle = self._parse_task_handle(
            status, payload, text, response_headers, api_base
        )
        logger.info(
            "[HuanLing GPT Image] 异步任务已受理 task_id=%s status=%s",
            handle["task_id"],
            handle["status"] or "processing",
        )
        return handle

    def _poll_task(
        self,
        *,
        api_key: str,
        handle: Dict[str, Any],
        timeout: int,
        poll_interval: int,
    ) -> Dict[str, Any]:
        """轮询异步任务，直到完成/失败/超时；期间绝不重新提交。"""
        task_id = handle["task_id"]
        deadline = time.time() + timeout
        interval = max(1.0, float(poll_interval))
        headers = {
            "Authorization": _auth_header(api_key),
            "Accept": "application/json",
        }
        consecutive_errors = 0
        poll_count = 0
        wait = handle.get("retry_after") or interval
        wait = min(max(1.0, float(wait)), POLL_INITIAL_WAIT_CAP_SECONDS)

        logger.info(
            "[HuanLing GPT Image] 开始轮询 task_id=%s interval=%.1fs timeout=%ss",
            task_id,
            interval,
            timeout,
        )
        while True:
            remaining = deadline - time.time()
            if remaining <= 0:
                raise TimeoutError(
                    f"幻灵异步任务轮询超时 task_id={task_id}；"
                    "任务仍可能在后台完成，请凭 task_id 稍后查询，不要重新提交"
                )
            sleep_seconds = min(max(0.0, wait) + random.uniform(0.0, 1.0), max(0.0, remaining))
            time.sleep(sleep_seconds)
            wait = interval

            remaining = deadline - time.time()
            if remaining <= 0:
                raise TimeoutError(
                    f"幻灵异步任务轮询超时 task_id={task_id}；"
                    "任务仍可能在后台完成，请凭 task_id 稍后查询，不要重新提交"
                )
            poll_count += 1
            try:
                status, payload, text, response_headers = _request_json(
                    "GET",
                    handle["poll_url"],
                    headers,
                    None,
                    timeout=min(POLL_REQUEST_TIMEOUT_SECONDS, max(5.0, remaining)),
                )
            except HuanLingError as exc:
                if not exc.network:
                    raise
                consecutive_errors += 1
                logger.warning(
                    "[HuanLing GPT Image] 任务查询网络异常 task_id=%s consecutive=%s: %s",
                    task_id,
                    consecutive_errors,
                    exc,
                )
                if consecutive_errors >= POLL_MAX_CONSECUTIVE_ERRORS:
                    raise HuanLingError(
                        f"幻灵任务查询连续 {consecutive_errors} 次网络异常 task_id={task_id}；"
                        "任务可能仍在后台执行，请凭 task_id 稍后查询",
                        status=504,
                        task_id=task_id,
                        network=True,
                    ) from exc
                continue

            consecutive_errors = 0
            if status in (401, 403):
                raise HuanLingError(
                    "幻灵任务查询鉴权失败，请确认使用提交任务时的同一把 API Key",
                    status=status,
                    task_id=task_id,
                    payload=payload,
                )
            if status == 404:
                raise HuanLingError(
                    f"幻灵任务不存在 task_id={task_id}；请核对任务 ID、原 Key 与有效期",
                    status=404,
                    task_id=task_id,
                    payload=payload,
                )
            if status == 429 or status >= 500:
                retry_after = _parse_retry_after(response_headers.get("retry-after"))
                wait = max(interval, retry_after or interval)
                logger.info(
                    "[HuanLing GPT Image] 任务查询暂时失败 task_id=%s http=%s wait=%.1fs",
                    task_id,
                    status,
                    wait,
                )
                continue
            if status != 200:
                raise HuanLingError(
                    f"幻灵任务查询失败 HTTP {status} task_id={task_id}",
                    status=status,
                    task_id=task_id,
                    payload=payload,
                )
            if payload is None:
                logger.warning(
                    "[HuanLing GPT Image] 任务查询响应非 JSON task_id=%s poll=%s",
                    task_id,
                    poll_count,
                )
                continue

            task_status = (
                str(payload.get("status") or "").strip().lower()
                if isinstance(payload, dict)
                else ""
            )
            if task_status in COMPLETED_STATUSES:
                logger.info(
                    "[HuanLing GPT Image] 任务完成 task_id=%s poll_count=%s",
                    task_id,
                    poll_count,
                )
                return payload
            if task_status in FAILED_STATUSES:
                message = _looks_like_error(payload) or "生成失败"
                billing = payload.get("billing") if isinstance(payload, dict) else None
                billing_suffix = (
                    f"；billing={json.dumps(billing, ensure_ascii=False)}"
                    if billing is not None
                    else ""
                )
                if task_status == "interrupted":
                    prefix = (
                        f"幻灵任务中断 task_id={task_id}：{message}；"
                        "可能已产生生成费用，请核实结果与费用，不要自动重新生成"
                    )
                else:
                    prefix = f"幻灵生成失败 task_id={task_id}：{message}"
                raise HuanLingError(
                    prefix + billing_suffix,
                    status=502,
                    task_id=task_id,
                    payload=payload,
                )
            if task_status not in ("processing", ""):
                logger.warning(
                    "[HuanLing GPT Image] 任务未知状态 task_id=%s status=%s",
                    task_id,
                    task_status,
                )

    # ------------------------------------------------------------------
    # 结果解析
    # ------------------------------------------------------------------

    def _extract_images(
        self,
        body: Dict[str, Any],
        *,
        task_id: str,
        timeout: int,
    ) -> Tuple[List[torch.Tensor], List[str], Any]:
        """从完成任务体里遍历全部 data 取图；返回 (images, warnings, billing)。"""
        result = body.get("result") if isinstance(body, dict) else None
        data: Optional[List[Any]] = None
        if isinstance(result, dict) and isinstance(result.get("data"), list):
            data = result["data"]
        elif isinstance(body, dict) and isinstance(body.get("data"), list):
            data = body["data"]
        if not data and isinstance(body, dict):
            convenience = body.get("image_url")
            if isinstance(convenience, str) and convenience.strip():
                data = [{"url": convenience.strip()}]
        if not data:
            raise HuanLingError(
                f"幻灵任务已完成，但 result.data[] 中没有图片 task_id={task_id}",
                status=502,
                task_id=task_id,
                payload=body,
            )

        images: List[torch.Tensor] = []
        warnings: List[str] = []
        download_timeout = min(300.0, max(60.0, float(timeout)))
        for index, item in enumerate(data, start=1):
            b64_value = None
            url_value = None
            if isinstance(item, dict):
                b64_value = item.get("b64_json") or item.get("base64")
                url_value = item.get("url") or item.get("image_url")
            elif isinstance(item, str):
                if item.startswith(("http://", "https://")):
                    url_value = item
                elif len(item) > 256:
                    b64_value = item

            if not b64_value and not url_value:
                warnings.append(f"第 {index} 张缺少 url/b64_json")
                continue

            errors: List[str] = []
            loaded = False
            if isinstance(b64_value, str) and b64_value.strip():
                try:
                    raw = self._decode_base64_image(b64_value, task_id, index)
                    if not raw:
                        raise ValueError("解码结果为空")
                    images.append(self._bytes_to_tensor(raw))
                    loaded = True
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"b64_json: {exc}")
            if not loaded and isinstance(url_value, str) and url_value.strip():
                try:
                    raw = _download_bytes(url_value.strip(), timeout=download_timeout)
                    if not raw:
                        raise RuntimeError("下载结果为空")
                    images.append(self._bytes_to_tensor(raw))
                    loaded = True
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"url: {exc}")

            if not loaded:
                detail = "；".join(errors)[:300] if errors else "无可用图片数据"
                warnings.append(f"第 {index} 张读取失败: {detail}")
                logger.warning(
                    "[HuanLing GPT Image] 第 %s 张读取失败 task_id=%s: %s",
                    index,
                    task_id,
                    detail,
                )

        if not images:
            raise HuanLingError(
                f"幻灵任务已返回结果但全部图片读取失败 task_id={task_id}；"
                "图片下载/转存失败不等于上游生成失败，请凭 task_id 核对交付，不要直接重提",
                status=502,
                task_id=task_id,
                payload=body,
            )

        billing = body.get("billing") if isinstance(body, dict) else None
        if billing is None and isinstance(result, dict):
            billing = result.get("billing")
        warning = body.get("warning") if isinstance(body, dict) else None
        if warning is None and isinstance(result, dict):
            warning = result.get("warning")
        if warning:
            if isinstance(warning, str):
                text_warning = warning.strip()
            elif isinstance(warning, dict):
                text_warning = _looks_like_error(warning) or _preview(
                    json.dumps(warning, ensure_ascii=False), 400
                )
            else:
                text_warning = _preview(str(warning), 400)
            if text_warning and text_warning not in warnings:
                warnings.append(text_warning)
        return images, warnings, billing

    # ------------------------------------------------------------------
    # 主流程
    # ------------------------------------------------------------------

    def run(self, **kw) -> Tuple[List[torch.Tensor], str]:
        """节点主入口。"""
        api_key = _resolve_api_key(_as_str(kw.get("api_key")))
        api_base = _normalize_api_base(_as_str(kw.get("api_base")))
        prompt = _as_str(kw.get("prompt"))
        model = _as_str(kw.get("model"))
        ratio_raw = _as_str(kw.get("ratio"), RATIO_NONE) or RATIO_NONE
        ratio = RATIO_NONE if _ratio_is_disabled(ratio_raw) else ratio_raw
        resolution = (_as_str(kw.get("resolution"), DEFAULT_RESOLUTION) or DEFAULT_RESOLUTION).upper()
        size = _as_str(kw.get("size"), DEFAULT_SIZE) or DEFAULT_SIZE
        custom_width = _as_int(kw.get("custom_width"), 0, 0, _MAX_SIDE)
        custom_height = _as_int(kw.get("custom_height"), 0, 0, _MAX_SIDE)
        quality = (_as_str(kw.get("quality"), "auto") or "auto").lower()
        background = (_as_str(kw.get("background"), "auto") or "auto").lower()
        output_format = (_as_str(kw.get("output_format"), "png") or "png").lower()
        timeout = _as_int(kw.get("timeout"), DEFAULT_TIMEOUT_SECONDS, 60, 3600)
        poll_interval = _as_int(kw.get("poll_interval"), DEFAULT_POLL_INTERVAL_SECONDS, 1, 60)

        if not prompt:
            raise ValueError("提示词不能为空")
        if len(prompt) > MAX_PROMPT_CHARS:
            raise ValueError(f"prompt 长度 {len(prompt)} 超过上限 {MAX_PROMPT_CHARS}")
        if not model:
            raise ValueError("请先填写 API Key 并刷新模型列表，然后选择模型")
        if ratio != RATIO_NONE and ratio not in RATIO_SIZE_MAP_1K:
            raise ValueError(
                f"不支持的 ratio: {ratio!r}，可选值：{' / '.join(RATIO_ENUM)}"
            )
        if ratio != RATIO_NONE and resolution not in RESOLUTION_ENUM:
            raise ValueError(
                f"不支持的 resolution: {resolution!r}，可选值：{' / '.join(RESOLUTION_ENUM)}"
            )
        if background not in BACKGROUNDS:
            raise ValueError(f"不支持的 background: {background}")
        if output_format not in OUTPUT_FORMATS:
            raise ValueError(f"不支持的 output_format: {output_format}")
        if background == "transparent" and output_format not in ("png", "webp"):
            raise ValueError("background=transparent 时必须使用 png 或 webp 输出格式")

        try:
            size_value = _request_size(ratio, resolution, size, custom_width, custom_height)
        except ValueError as exc:
            raise ValueError(str(exc)) from exc

        # ---- 参考图编码 ----
        references = self._collect_reference_tensors(kw)
        if len(references) > MAX_IMAGE_INPUTS:
            raise ValueError(
                f"最多支持 {MAX_IMAGE_INPUTS} 张参考图，当前连接了 {len(references)} 张"
            )
        warnings: List[str] = []
        files: List[Tuple[str, str, str, bytes]] = []
        if references:
            field_name = "image" if len(references) == 1 else "image[]"
            for slot, tensor in references:
                data, filename, mime, fell_back, downscaled = self._encode_upload(tensor, slot)
                files.append((field_name, filename, mime, data))
                if downscaled:
                    warnings.append(f"参考图 {slot} 已缩小并转为 JPEG 上传（超过 50MB 限制）")
                elif fell_back:
                    warnings.append(f"参考图 {slot} 已转为 JPEG 上传（超过 50MB 限制，透明通道丢失）")
                logger.info(
                    "[HuanLing GPT Image] 参考图 %s: %s (%.1fKB, %s)",
                    slot,
                    filename,
                    len(data) / 1024,
                    mime,
                )

        # ---- 组装请求体（与原插件保持一致：n=1、response_format=url） ----
        payload: Dict[str, Any] = {
            "model": model,
            "prompt": prompt,
            "n": 1,
            "size": size_value,
            "quality": quality,
            "background": background,
            "output_format": output_format,
            "response_format": "url",
        }
        if files:
            body_bytes, content_type = _build_multipart(payload, files)
            endpoint = PATH_EDITS_ASYNC
            mode = "edits"
        else:
            body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            content_type = "application/json"
            endpoint = PATH_GENERATIONS_ASYNC
            mode = "generations"

        log_summary = (
            f"model={model} mode={mode} ratio={ratio} resolution="
            f"{resolution if ratio != RATIO_NONE else '-'} size={size_value} "
            f"quality={quality} background={background} output_format={output_format} "
            f"ref_count={len(references)} prompt_length={len(prompt)} base={api_base}"
        )

        handle = self._submit_task(
            api_base=api_base,
            api_key=api_key,
            body_bytes=body_bytes,
            content_type=content_type,
            endpoint=endpoint,
            log_summary=log_summary,
        )
        completed = self._poll_task(
            api_key=api_key,
            handle=handle,
            timeout=timeout,
            poll_interval=poll_interval,
        )
        images, image_warnings, billing = self._extract_images(
            completed,
            task_id=handle["task_id"],
            timeout=timeout,
        )
        warnings.extend(image_warnings)

        logger.info(
            "[HuanLing GPT Image] 成功获取 %s 张图像 task_id=%s mode=%s",
            len(images),
            handle["task_id"],
            mode,
        )
        response = json.dumps(
            {
                "task_id": handle["task_id"],
                "model": model,
                "mode": mode,
                "ratio": ratio,
                "resolution": resolution if ratio != RATIO_NONE else None,
                "size": size_value,
                "quality": quality,
                "background": background,
                "output_format": output_format,
                "image_count": len(images),
                "billing": billing,
                "warnings": warnings,
            },
            ensure_ascii=False,
            indent=2,
        )
        return (images, response)


NODE_CLASS_MAPPINGS = {
    "HuanLing GPT Image": HuanLingGptImageNode,
}

NODE_DISPLAY_NAME_MAPPINGS = {
    "HuanLing GPT Image": "HuanLing GPT Image",
}
