/**
 * HuanLing GPT Image 节点前端实现（简化版）
 *
 * 设计要点：
 * - 模型列表通过本地 ComfyUI 路由 /wbless/huanling/models 拉取，
 *   后端请求 GET /v1/images/models，避免浏览器 CORS 问题，并支持服务端环境变量 Key。
 * - 节点不内置默认模型列表；模型选项完全来自当前 Key 的分组目录。
 * - 参数与 huanling_gpt_image_plugin.py 对齐：比例/分辨率/尺寸/自定义宽高/质量/背景/输出格式。
 * - 参考图端口保持“已连接 + 1”，最多 5 张。
 */

import { app } from "../../../scripts/app.js";
import { nodeFitHeightRobustly } from "../util.js";

const _id = "HuanLing GPT Image";
const MAX_IMAGE_INPUTS = 5;
const DEFAULT_API_BASE = "https://api.huanling.icu/v1";
const MODEL_PROXY_ENDPOINT = "/wbless/huanling/models";

const RATIO_NONE = "none";
const RATIO_SIZE_MAP_1K = {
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
};
const RATIO_SIZE_MAP_2K = {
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
};
const RATIO_NAMES = Object.keys(RATIO_SIZE_MAP_1K);
const RATIO_OPTIONS = [RATIO_NONE, ...RATIO_NAMES];
const RESOLUTION_OPTIONS = ["1K", "2K"];
const SIZE_OPTIONS = ["auto", "1024x1024", "1536x1024", "1024x1536", "custom"];
const QUALITY_OPTIONS = ["auto", "low", "medium", "high", "xhigh", "max"];
const BACKGROUND_OPTIONS = ["auto", "opaque", "transparent"];
const OUTPUT_FORMAT_OPTIONS = ["png", "jpeg", "webp"];

const MIN_PIXELS = 655360;
const MAX_PIXELS = 8294400;
const MAX_SIDE = 3840;
const MAX_2K_SIDE = 2560;
const MAX_ASPECT_RATIO = 3.0;

// ==============================================================================
// === 纯函数工具 ===
// ==============================================================================

/**
 * 与后端 _normalize_api_base 保持一致：允许域名、带 /v1 的地址或完整 endpoint。
 * 返回空字符串时表示交给后端按环境变量/默认值处理。
 */
function normalizeApiBase(raw) {
    let base = String(raw || "").trim();
    if (!base) return "";
    if (!/^https?:\/\//i.test(base)) base = `https://${base}`;
    try {
        const url = new URL(base);
        let path = url.pathname.replace(/\/+$/, "");
        path = path.replace(/\/images\/(?:models|generations|edits|tasks)(?:\/.*)?$/i, "");
        if (!path.toLowerCase().endsWith("/v1")) {
            path = `${path}/v1`;
        }
        return `${url.origin}${path}`.replace(/\/+$/, "");
    } catch (err) {
        return base.replace(/\/+$/, "");
    }
}

function catalogIds(payload) {
    const raw = Array.isArray(payload)
        ? payload
        : Array.isArray(payload?.data)
            ? payload.data
            : Array.isArray(payload?.models)
                ? payload.models
                : [];
    const ids = [];
    for (const item of raw) {
        const id = typeof item === "string"
            ? item.trim()
            : (item && typeof item.id === "string" ? item.id.trim() : "");
        if (id && !ids.includes(id)) ids.push(id);
    }
    return ids;
}

function getWidget(node, name) {
    return node.widgets?.find(w => w.name === name);
}

/**
 * 后端把参数声明为 STRING，避免 ComfyUI 按固定列表拦截动态值；
 * 前端把这些控件替换成 combo 控件，目录加载后即可下拉选择。
 */
function ensureComboWidget(node, name, defaults, afterChange) {
    if (!node.widgets) return null;
    const widgetIndex = node.widgets.findIndex(w => w.name === name);
    if (widgetIndex === -1) return null;
    const currentWidget = node.widgets[widgetIndex];
    if (currentWidget.type === "combo" && currentWidget.options) {
        return currentWidget;
    }

    // 空字符串也要保留（模型在未选择时必须保持为空），只有 undefined/null 才回退默认值
    const initialValue =
        currentWidget.value !== undefined && currentWidget.value !== null
            ? currentWidget.value
            : (defaults[0] ?? "");
    const originalCallback = currentWidget.callback;
    node.widgets.splice(widgetIndex, 1);
    const comboWidget = node.addWidget(
        "combo",
        name,
        initialValue,
        function () {
            originalCallback?.apply(this, arguments);
            afterChange?.();
        },
        { values: defaults.slice() }
    );
    // addWidget 会追加到末尾，挪回原位置以保持工作流里控件值顺序不变
    node.widgets.pop();
    comboWidget.options = comboWidget.options || {};
    if (!Array.isArray(comboWidget.options.values) || comboWidget.options.values.length === 0) {
        comboWidget.options.values = defaults.slice();
    }
    // 保留工作流里已有的值，避免加载时被误清空
    if (initialValue && !comboWidget.options.values.includes(initialValue)) {
        comboWidget.options.values.push(initialValue);
    }
    comboWidget.value = initialValue;
    if (currentWidget.tooltip) comboWidget.tooltip = currentWidget.tooltip;
    comboWidget._wblessHuanlingWrapped = true;
    node.widgets.splice(widgetIndex, 0, comboWidget);
    return comboWidget;
}

function ensureCombos(node) {
    const onChange = () => validateInputs(node);
    // 模型在目录成功拉取前保持普通文本框，避免出现空的/误导性的默认下拉列表
    ensureComboWidget(node, "ratio", RATIO_OPTIONS, onChange);
    ensureComboWidget(node, "resolution", RESOLUTION_OPTIONS, onChange);
    ensureComboWidget(node, "size", SIZE_OPTIONS, onChange);
    ensureComboWidget(node, "quality", QUALITY_OPTIONS, onChange);
    ensureComboWidget(node, "background", BACKGROUND_OPTIONS, onChange);
    ensureComboWidget(node, "output_format", OUTPUT_FORMAT_OPTIONS, onChange);
}

function preserveComboValues(node) {
    const names = ["ratio", "resolution", "size", "quality", "background", "output_format"];
    for (const name of names) {
        const widget = getWidget(node, name);
        if (!widget || widget.type !== "combo") continue;
        const value = widget.value;
        if (value === undefined || value === null || value === "") continue;
        const values = Array.isArray(widget.options?.values) ? widget.options.values : [];
        if (!values.includes(value)) {
            widget.options = widget.options || {};
            widget.options.values = [...values, value];
        }
    }
}

function pixelSizeError(width, height, label) {
    if (!Number.isInteger(width) || !Number.isInteger(height) || width <= 0 || height <= 0) {
        return `${label} 的宽高必须是正整数`;
    }
    if (width % 16 !== 0 || height % 16 !== 0) {
        return `${label} 的宽高必须是 16 的倍数：${width}x${height}`;
    }
    if (Math.max(width, height) > MAX_SIDE) {
        return `${label} 单边不能超过 ${MAX_SIDE} 像素：${width}x${height}`;
    }
    if (Math.max(width, height) / Math.min(width, height) > MAX_ASPECT_RATIO + 1e-9) {
        return `${label} 宽高比需在 1:3–3:1 之间：${width}x${height}`;
    }
    const pixels = width * height;
    if (pixels < MIN_PIXELS || pixels > MAX_PIXELS) {
        return `${label} 总像素需在 ${MIN_PIXELS}–${MAX_PIXELS} 之间：${width}x${height}`;
    }
    return "";
}

/**
 * 旧版节点保存过 huanling_config，且控件数量/顺序与简化版不同。
 * 加载旧工作流时按旧索引迁移到新参数，避免 widgets_values 错位后误用。
 */
function migrateLegacyWorkflow(node, info) {
    if (!info?.huanling_config) return false;
    const old = Array.isArray(info.widgets_values) ? info.widgets_values : null;
    if (!old || old.length < 15) return false;

    const oldSize = String(old[4] ?? "").trim();
    const oldAspect = String(old[5] ?? "").trim();
    const oldResolution = String(old[6] ?? "").trim().toUpperCase();
    const oldQuality = String(old[8] ?? "").trim().toLowerCase();
    const oldBackground = String(old[9] ?? "").trim().toLowerCase();
    const oldOutputFormat = String(old[10] ?? "").trim().toLowerCase();
    const oldTimeout = Number(old[12]);
    const oldPollInterval = Number(old[13]);

    let ratio = RATIO_NONE;
    if (RATIO_NAMES.includes(oldAspect)) ratio = oldAspect;
    else if (RATIO_NAMES.includes(oldSize)) ratio = oldSize;

    const migrated = {
        api_key: old[0] ?? "",
        api_base: old[1] ?? DEFAULT_API_BASE,
        prompt: old[2] ?? "",
        model: old[3] ?? "",
        ratio,
        resolution: RESOLUTION_OPTIONS.includes(oldResolution) ? oldResolution : "2K",
        size: "1024x1024",
        custom_width: 0,
        custom_height: 0,
        quality: QUALITY_OPTIONS.includes(oldQuality) ? oldQuality : "auto",
        background: BACKGROUND_OPTIONS.includes(oldBackground) ? oldBackground : "auto",
        output_format: OUTPUT_FORMAT_OPTIONS.includes(oldOutputFormat) ? oldOutputFormat : "png",
        timeout: Number.isFinite(oldTimeout)
            ? Math.min(3600, Math.max(60, Math.round(oldTimeout)))
            : 2100,
        poll_interval: Number.isFinite(oldPollInterval)
            ? Math.min(60, Math.max(1, Math.round(oldPollInterval)))
            : 3,
    };
    for (const [name, value] of Object.entries(migrated)) {
        const widget = getWidget(node, name);
        if (widget) widget.value = value;
    }
    return true;
}

// ==============================================================================
// === 动态参考图端口 ===
// ==============================================================================

function manageImageInputs(node) {
    const dynamicInputs = (node.inputs || []).filter(i => i.name && i.name.startsWith("image_"));
    const connected = dynamicInputs.reduce(
        (count, input) => count + (input.link !== null ? 1 : 0),
        0
    );
    const desired = Math.max(1, Math.min(MAX_IMAGE_INPUTS, connected + 1));

    let current = dynamicInputs.length;
    while (current < desired) {
        node.addInput(`image_${current + 1}`, "IMAGE");
        current++;
    }
    while (current > desired) {
        const last = node.inputs?.[node.inputs.length - 1];
        if (!last || !String(last.name).startsWith("image_") || last.link !== null) break;
        node.removeInput(node.inputs.length - 1);
        current--;
    }
    for (const input of node.inputs || []) {
        if (input.name?.startsWith("image_")) {
            input.tooltip = `参考图（最多 ${MAX_IMAGE_INPUTS} 张；连接后自动追加端口）`;
        }
    }
    if (connected > MAX_IMAGE_INPUTS) {
        console.warn(`[HuanLing GPT Image] 最多支持 ${MAX_IMAGE_INPUTS} 张参考图，当前连接了 ${connected} 张。`);
    }
    nodeFitHeightRobustly(node);
}

// ==============================================================================
// === 参数校验 ===
// ==============================================================================

function validateInputs(node) {
    const ratio = String(getWidget(node, "ratio")?.value || RATIO_NONE);
    const resolution = String(getWidget(node, "resolution")?.value || "2K").toUpperCase();
    const size = String(getWidget(node, "size")?.value || "1024x1024").trim();
    const width = Number(getWidget(node, "custom_width")?.value || 0);
    const height = Number(getWidget(node, "custom_height")?.value || 0);
    const prompt = String(getWidget(node, "prompt")?.value || "").trim();
    const model = String(getWidget(node, "model")?.value || "").trim();

    if (!prompt) {
        console.warn("[HuanLing GPT Image] 提示词为空，运行时会被拒绝。");
    }
    if (!model) {
        console.warn("[HuanLing GPT Image] 尚未选择模型；请先填写 API Key 并刷新模型列表。");
    }

    if (ratio !== RATIO_NONE) {
        if (!RATIO_NAMES.includes(ratio)) {
            console.warn(`[HuanLing GPT Image] 不支持的 ratio: ${ratio}`);
        }
        if (!RESOLUTION_OPTIONS.includes(resolution)) {
            console.warn(`[HuanLing GPT Image] 不支持的 resolution: ${resolution}`);
        }
        const sizeValue = getWidget(node, "size")?.value;
        if (sizeValue && sizeValue !== "1024x1024") {
            console.info("[HuanLing GPT Image] 已启用比例，本次会忽略 size / 自定义宽高。");
        }
    } else if (size === "custom") {
        console.info(`[HuanLing GPT Image] 自定义尺寸：${width}x${height}`);
        if (width <= 0 || height <= 0) {
            console.warn("[HuanLing GPT Image] 尺寸选择「自定义」时，请填写自定义宽度和高度。");
        } else {
            const error = pixelSizeError(width, height, "自定义尺寸");
            if (error) console.warn(`[HuanLing GPT Image] ${error}`);
        }
    } else if (!["auto", "1024x1024", "1536x1024", "1024x1536"].includes(size)) {
        const match = /^(\d+)x(\d+)$/i.exec(size);
        if (!match) {
            console.warn(`[HuanLing GPT Image] size 非法: ${size}`);
        } else {
            const error = pixelSizeError(parseInt(match[1], 10), parseInt(match[2], 10), "size");
            if (error) console.warn(`[HuanLing GPT Image] ${error}`);
        }
    }

    const background = String(getWidget(node, "background")?.value || "auto");
    const outputFormat = String(getWidget(node, "output_format")?.value || "png");
    if (background === "transparent" && !["png", "webp"].includes(outputFormat)) {
        console.warn("[HuanLing GPT Image] background=transparent 时必须使用 png 或 webp 输出格式。");
    }

    const timeout = Number(getWidget(node, "timeout")?.value || 0);
    const pollInterval = Number(getWidget(node, "poll_interval")?.value || 0);
    if (timeout && pollInterval && pollInterval > timeout) {
        console.warn(
            `[HuanLing GPT Image] 轮询间隔(${pollInterval}s) 大于总超时(${timeout}s)，可能一次都没轮询就超时。`
        );
    }
}

// ==============================================================================
// === 模型目录拉取 ===
// ==============================================================================

function setModelOptions(node, ids) {
    const widget = getWidget(node, "model");
    if (!widget) return;
    widget.options = widget.options || {};
    const current = String(widget.value || "").trim();
    widget.options.values = ids.slice();
    if (current && !ids.includes(current)) {
        console.warn(
            `[HuanLing GPT Image] 当前模型 ${current} 不在当前 Key 的模型目录中，已清空，请重新选择。`
        );
        widget.value = "";
    }
    // 当前为空时保持为空，不自动选择第一个模型
}

async function refreshModels(node, manual = false) {
    ensureCombos(node);
    const apiKeyWidget = getWidget(node, "api_key");
    const modelWidget = getWidget(node, "model");
    if (!apiKeyWidget || !modelWidget) return;

    const apiKey = String(apiKeyWidget.value || "").trim();
    const rawBase = String(getWidget(node, "api_base")?.value || "").trim();
    const apiBase = normalizeApiBase(rawBase);
    const requestKey = `${apiKey}|${apiBase}`;
    if (node._huanlingLoading && node._huanlingLoadingKey === requestKey) {
        if (manual) console.info("[HuanLing GPT Image] 模型列表正在刷新，请稍候...");
        return;
    }
    // Key/地址变化时允许新请求取代旧请求，避免旧 Key 的结果覆盖新配置
    node._huanlingAbortController?.abort();
    const controller = new AbortController();
    node._huanlingAbortController = controller;
    node._huanlingLoading = true;
    node._huanlingLoadingKey = requestKey;
    const seq = (node._huanlingFetchSeq = (node._huanlingFetchSeq || 0) + 1);

    const timer = setTimeout(() => controller.abort(), 30000);
    try {
        const response = await fetch(MODEL_PROXY_ENDPOINT, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
                api_key: apiKey,
                api_base: apiBase,
                refresh: !!manual,
            }),
            signal: controller.signal,
        });
        const payload = await response.json().catch(() => null);
        if (!response.ok) {
            throw new Error(
                payload?.error?.message ||
                payload?.message ||
                `HTTP ${response.status}`
            );
        }
        if (seq !== node._huanlingFetchSeq) return; // 已被更新的一次刷新取代

        const ids = catalogIds(payload);
        if (ids.length === 0) {
            throw new Error("模型目录为空（该 Key 可能未开放生图分组或没有模型权限）");
        }
        // 目录加载成功后才把模型文本框替换为下拉框
        ensureComboWidget(node, "model", ids, () => validateInputs(node));
        setModelOptions(node, ids);
        const comboWidget = getWidget(node, "model");
        if (comboWidget) {
            comboWidget.tooltip = `模型列表来自当前 Key 分组（共 ${ids.length} 个）；右键可刷新。`;
        }
        console.info(`[HuanLing GPT Image] 已加载 ${ids.length} 个模型：${ids.join(", ")}`);
        validateInputs(node);
        node.graph?.setDirtyCanvas(true, true);
    } catch (err) {
        if (seq !== node._huanlingFetchSeq) return; // 已被新请求取代，不输出过期错误
        console.error("[HuanLing GPT Image] 获取模型列表失败：", err);
        modelWidget.tooltip =
            `模型列表获取失败：${err?.message || err}；右键“刷新模型列表”重试。`;
        if (manual) {
            alert(`获取模型列表失败：${err?.message || err}`);
        }
    } finally {
        clearTimeout(timer);
        if (seq === node._huanlingFetchSeq) {
            node._huanlingLoading = false;
        }
    }
}

function scheduleModelRefresh(node, delay = 500) {
    if (node._huanlingRefreshTimer) {
        clearTimeout(node._huanlingRefreshTimer);
    }
    node._huanlingRefreshTimer = setTimeout(() => {
        node._huanlingRefreshTimer = null;
        refreshModels(node, false);
    }, delay);
}

function setupCallbacks(node) {
    const watched = ["prompt", "model", "custom_width", "custom_height", "timeout", "poll_interval"];
    for (const name of watched) {
        const widget = getWidget(node, name);
        if (!widget || widget._wblessHuanlingWrapped) continue;
        const original = widget.callback;
        widget.callback = function () {
            original?.apply(this, arguments);
            validateInputs(node);
        };
        widget._wblessHuanlingWrapped = true;
    }

    for (const name of ["api_key", "api_base"]) {
        const widget = getWidget(node, name);
        if (!widget || widget._wblessHuanlingKeyWrapped) continue;
        const original = widget.callback;
        widget.callback = function () {
            original?.apply(this, arguments);
            scheduleModelRefresh(node, 600);
        };
        widget._wblessHuanlingKeyWrapped = true;
    }
}

// ==============================================================================
// === 节点生命周期 ===
// ==============================================================================

function initializeNode(node) {
    node.title = "HuanLing GPT Image";
    ensureCombos(node);
    manageImageInputs(node);
    setupCallbacks(node);
    validateInputs(node);
    nodeFitHeightRobustly(node);
    scheduleModelRefresh(node, 150);
}

function buildHelpText() {
    return [
        "🔑 HuanLing GPT Image 使用帮助",
        "",
        "1. API Key / 地址：",
        "   • 填写幻灵生图分组的 Key；留空读取环境变量 HUANLING_IMAGE_API_KEY / HUANLING_API_KEY",
        "   • api_base 默认 https://api.huanling.icu/v1，留空读取 HUANLING_IMAGE_API_BASE / HUANLING_API_BASE",
        "   • 不要把 Key 写进公开分享的工作流",
        "",
        "2. 模型列表：",
        "   • 填写 Key 后自动调用 GET /v1/images/models 拉取当前分组的模型",
        "   • 节点不内置默认模型列表；请在拉取后手动选择模型，右键可刷新",
        "",
        "3. 尺寸规则（与原插件一致）：",
        "   • ratio 非 none 时忽略 size / custom_width / custom_height，按 resolution（1K/2K）换算实际像素",
        "   • ratio 为 none 时使用 size；size=custom 时使用 custom_width / custom_height",
        "   • 自定义尺寸：16 的倍数、宽高比 1:3–3:1、单边 ≤3840、总像素 655360–8294400",
        "",
        "4. 参考图：",
        "   • 不接参考图 → POST /v1/images/generations/async（JSON）",
        "   • 接参考图 → POST /v1/images/edits/async（multipart，单图 image / 多图 image[]）",
        "   • 最多 5 张参考图，单张最大 50MB",
        "",
        "5. 异步任务：",
        "   • 提交后返回 task_id / poll_url，节点自动轮询直到 completed",
        "   • 默认轮询总超时 2100 秒、间隔 3 秒；本地超时请凭 task_id 稍后核对，不要重新提交",
        "   • 输出会遍历 result.data 的全部图片，response 里包含 task_id、billing、warnings",
    ].join("\n");
}

// ==============================================================================
// === 注册扩展 ===
// ==============================================================================

app.registerExtension({
    name: "wbless.node." + _id,
    async beforeRegisterNodeDef(nodeType, nodeData) {
        if (nodeData.name !== _id) return;

        const originalOnNodeCreated = nodeType.prototype.onNodeCreated;
        nodeType.prototype.onNodeCreated = function () {
            originalOnNodeCreated?.apply(this, arguments);
            initializeNode(this);
        };

        const originalOnConnectionsChange = nodeType.prototype.onConnectionsChange;
        nodeType.prototype.onConnectionsChange = function (type, index, connected, link_info, slot) {
            originalOnConnectionsChange?.apply(this, arguments);
            if (type === 1) {
                const input = this.inputs?.[index];
                if (input?.name?.startsWith("image_")) {
                    setTimeout(() => {
                        manageImageInputs(this);
                        validateInputs(this);
                    }, 10);
                }
            }
        };

        const originalOnConfigure = nodeType.prototype.onConfigure;
        nodeType.prototype.onConfigure = function (info) {
            originalOnConfigure?.apply(this, arguments);
            setTimeout(() => {
                migrateLegacyWorkflow(this, info);
                ensureCombos(this);
                preserveComboValues(this);
                manageImageInputs(this);
                setupCallbacks(this);
                validateInputs(this);
                scheduleModelRefresh(this, 100);
                nodeFitHeightRobustly(this);
            }, 50);
        };

        const originalOnRemoved = nodeType.prototype.onRemoved;
        nodeType.prototype.onRemoved = function () {
            if (this._huanlingRefreshTimer) {
                clearTimeout(this._huanlingRefreshTimer);
                this._huanlingRefreshTimer = null;
            }
            this._huanlingAbortController?.abort();
            originalOnRemoved?.apply(this, arguments);
        };

        const originalGetExtraMenuOptions = nodeType.prototype.getExtraMenuOptions;
        nodeType.prototype.getExtraMenuOptions = function (_, options) {
            originalGetExtraMenuOptions?.apply(this, arguments);
            options.push({
                content: "刷新模型列表",
                callback: () => refreshModels(this, true),
            });
            options.push(null);
            options.push({
                content: "API 使用帮助",
                callback: () => alert(buildHelpText()),
            });
        };
    },
});
