/* 多平台数据处理工作台 — 前端逻辑
 * 纯原生 JS，无构建。与后端校验规则镜像，双重防线。
 */
"use strict";

const $ = (sel) => document.querySelector(sel);
const $$ = (sel) => document.querySelectorAll(sel);
const collator = new Intl.Collator("zh-Hans-CN", { numeric: true });

let meta = { gpu: false, models: {}, completed: 0 };
let articles = [];
let reviewLibraryKeys = null;
let activeUp = null;      // UP主分组过滤
let libSort = "time";
let libAsc = false;
let es = null;            // EventSource
let taskRunId = "";
let taskCursor = 0;
let taskSync = null;
let taskRetryTimer = null;
let lastLibraryRun = "";
let configTesting = false;
let taskBusy = false;
let activeSeasonTotal = 0;
let startSubmitting = false;
let policyTimer = null;
let requestPolicy = {};
let recheckSubmitting = false;
let cooldownCancelling = false;
let importing = false;
let browserSubmitting = false;
let browserCollecting = false;
let browserList = null;
let taskStateKnown = false;
let configReady = false;
let loadingWorkbench = false;
const loadErrors = new Map();
let executingPlatform = null;
let dySnapshot = {}, dyKnown = false, dyBusy = false, dySync = null, dyRecords = [], dyRecord = null;
let dyPreviewInput = null, dyDraftVersion = 0, dyHistoryRequest = 0, dyPolicyTimer = null, dyFinishedRun = "";
let dyCollection = null, dyCollectionPinned = false, dyCollectionRequest = 0, dyCollectionsRequest = 0;
let dyCollections = [];
const douyinCollectionLabels = { author: "博主作品", mix: "指定合集", video_mix: "视频所属合集" };
const douyinStatusLabels = { saved: "已保存", idle: "空闲", running: "运行中", stopping: "停止中，等待当前步骤安全结束", done: "已完成", done_with_failures: "本轮结束，仍有失败项", stopped: "已停止", paused: "访问已暂停", error: "任务失败", pending: "仍有未处理项", incomplete: "仍有未处理项" };

function renderConnection() {
  const messages = [...loadErrors.values()];
  if (loadingWorkbench && !messages.length) messages.push("正在读取工作台状态…");
  $("#connection-message").textContent = messages.join(" ｜ ");
  $("#connection-banner").hidden = !messages.length;
  $("#btn-reload-state").disabled = loadingWorkbench;
  $("#btn-reload-state").hidden = !loadErrors.size;
  queueReviewRender();
}

function clearLoadError(key) {
  if (loadErrors.delete(key)) renderConnection();
}

/* ================= 通用 ================= */

function fmtDuration(sec) {
  if (!sec) return "";
  const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60), s = Math.floor(sec % 60);
  return (h ? h + ":" : "") + String(m).padStart(2, "0") + ":" + String(s).padStart(2, "0");
}

function el(tag, cls, text) {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (text !== undefined) n.textContent = text;
  return n;
}

function errorText(detail, fallback) {
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail)) return detail.map((item) => item.msg || fallback).join("；");
  return fallback;
}

/* ================= Tab 切换 ================= */
function showTab(name, { collection = false } = {}) {
  const nav = name === "guide" ? "config" : ["library", "distill-tasks", "distillation", "config"].includes(name) ? name : "workbench";
  $$(".tab").forEach((btn) => {
    const active = btn.dataset.tab === nav;
    btn.classList.toggle("active", active);
    btn.setAttribute("aria-selected", String(active));
    btn.tabIndex = active ? 0 : -1;
  });
  $$(".tabpanel").forEach((panel) => { panel.hidden = panel.id !== "tab-" + name; });
  $("#settings-menu").hidden = name !== "config";
  $("#library-menu").hidden = name !== "library";
  $("#review-back").hidden = name === nav;
  $("#review-back").textContent = name === "guide" ? "← 返回设置" : "← 返回转写任务";
  updateReviewOptions();
  if (name === "workbench") renderReview();
  if (name === "config") showConfigSection("");
  if (name === "library") {
    showLibraryPage(false, collection);
    return syncAnalysisJob();
  }
  if (name === "distill-tasks") return showDistillTasks();
  if (name === "distillation") return showAnalysisResults();
}

$$(".tab").forEach((btn) => {
  btn.addEventListener("click", () => showTab(btn.dataset.tab));
  btn.addEventListener("keydown", (event) => {
    const tabs = Array.from($$(".tab"));
    const index = tabs.indexOf(btn);
    const next = ["ArrowRight", "ArrowDown"].includes(event.key) ? (index + 1) % tabs.length
      : ["ArrowLeft", "ArrowUp"].includes(event.key) ? (index + tabs.length - 1) % tabs.length
      : event.key === "Home" ? 0 : event.key === "End" ? tabs.length - 1 : -1;
    if (next < 0) return;
    event.preventDefault();
    showTab(tabs[next].dataset.tab);
    tabs[next].focus();
  });
});
let savedConfig = {};
const dirtyConfigSections = new Set();
const configServerErrors = new Map();
const configNames = { bilibili: "B站", douyin: "抖音", youtube: "YouTube", xiaoetong: "小鹅通",
  model: "转写模型", source: "取源与请求", quality: "文稿总结模型", distill: "蒸馏模型", output: "存储与输出" };
const modelRoles = ["model", "quality", "distill"];
const remoteRoles = { quality: "#btn-models", distill: "#btn-distill-models" };
const configChecks = {
  bilibili: [["login_check", "登录"], ["video_check", "视频信息"]],
  douyin: [["connection_check", "运行环境"]],
  youtube: [["connection_check", "公共连接"]],
  xiaoetong: [["connection_check", "浏览器连接"]],
  model: [["model_check", "短音频推理"]],
  quality: [["model_check", "简介与校验"]],
  distill: [["model_check", "蒸馏提炼"]],
};
const configTestFields = {
  bilibili: { sessdata: "#f-sessdata", bili_jct: "#f-bjct", buvid3: "#f-buvid", bilibili_proxy: "#f-bproxy", test_bvid: "#f-test-bvid" },
  douyin: { douyin_proxy: "#f-dproxy" },
  youtube: { youtube_proxy: "#f-yproxy" },
  xiaoetong: {},
  model: { asr_model: "#f-model", device: "#f-device", compute_type: "#f-ctype", language: "#f-lang",
    initial_prompt: "#f-prompt", model_dir: "#f-mdir", model_source: "#f-msource" },
};
for (const role of Object.keys(remoteRoles)) {
  configTestFields[role] = {
    [role + "_api_base"]: "#f-" + role + "-base", [role + "_model"]: "#f-" + role + "-model",
    [role + "_api_key"]: "#f-" + role + "-key",
  };
}
const checkStatus = { ok: "通过", failed: "失败", skipped: "跳过" };
const configTestResults = new Map();
const configRevisions = new Map();
const configRound = new Map();
let configSection = "", configCategory = "platforms", configReadVersion = 0, testingSection = "";
let configSaving = false;
const remoteModels = {};

function showConfigSection(name, category = configCategory) {
  const modelRole = modelRoles.includes(name);
  if (name) category = modelRole || ["source", "output"].includes(name) ? "shared" : "platforms";
  configCategory = category;
  configSection = name;
  $$("[data-config-section]").forEach((panel) => { panel.hidden = panel.dataset.configSection !== name; });
  $$("[data-config-target]").forEach((btn) => {
    const active = btn.dataset.configTarget === name;
    btn.classList.toggle("active", active);
    btn.setAttribute("aria-current", String(active));
  });
  $("#config-nav").hidden = !!name;
  for (const key of ["platforms", "shared"]) {
    $("#config-list-" + key).hidden = key !== category;
    if (key === category) $("#settings-" + key).setAttribute("aria-current", "page");
    else $("#settings-" + key).removeAttribute("aria-current");
  }
  $(".config-editor").hidden = !name;
  $("#config-model-roles").hidden = !modelRole;
  $("#config-back").hidden = !name;
  $("#config-heading").textContent = modelRole ? "模型配置" : configNames[name] || (category === "shared" ? "公用配置" : "转写平台");
  $("#meta-line").hidden = name !== "model";
  $("#btn-test").hidden = !configChecks[name];
  if (configChecks[name]) $("#btn-test").textContent = modelRole ? "测试" + configNames[name] : "测试 " + configNames[name] + " 配置";
  refreshConfigSections();
}
for (const category of ["platforms", "shared"]) {
  $("#settings-" + category).addEventListener("click", () => {
    showConfigSection("", category);
    $("#config-heading").focus();
  });
}

function openConfigSection(name) {
  showConfigSection(name);
  $("#config-section-" + name).focus();
}

$$("[data-config-target]").forEach((btn) => btn.addEventListener("click", () => {
  openConfigSection(btn.dataset.configTarget);
}));
$("#config-back").addEventListener("click", () => {
  const previous = configSection;
  showConfigSection("");
  $("#config-nav-" + (modelRoles.includes(previous) ? "model" : previous))?.focus();
});
$$("[data-open-config]").forEach((btn) => btn.addEventListener("click", () => {
  const section = btn.dataset.openConfig;
  showTab("config");
  openConfigSection(section);
}));
$("#config-xiaoetong-open").addEventListener("click", () => {
  showTab("xiaoetong");
  $("#xe-browser").focus();
});

function configuredSecret(name, id) {
  const cleared = Array.from($$("[data-clear]:checked"), (node) => node.dataset.clear);
  if (cleared.includes(name) || ($("#f-clear-credentials").checked && ["sessdata", "bili_jct", "buvid3"].includes(name))) return false;
  return !!($(id).value || savedConfig[name + "_set"]);
}

function renderConfigIndicator(entry, status, state, label) {
  if (status.textContent !== label) status.replaceChildren(el("span", "sr-only", label));
  status.title = label;
  entry.dataset.state = state;
  entry.title = label;
  entry.setAttribute("aria-describedby", status.id);
}

function refreshConfigSections() {
  $("#youtube-cookie-state").textContent = !configReady ? "正在读取旧 YouTube Cookie 状态…"
    : savedConfig.youtube_cookie_set && $('[data-clear="youtube_cookie"]').checked ? "旧 YouTube Cookie 将在保存后清除"
    : savedConfig.youtube_cookie_set ? "已保存旧 YouTube Cookie，请清除后再运行" : "未保存旧 YouTube Cookie";
  const states = {};
  for (const name of Object.keys(configNames)) {
    const section = $("#config-section-" + name);
    const invalid = (section.querySelectorAll?.(".invalid").length || 0) > 0 || configServerErrors.has(name)
      || (name === "youtube" && savedConfig.youtube_cookie_set && !$('[data-clear="youtube_cookie"]').checked);
    const dirty = dirtyConfigSections.has(name);
    const result = configTestResults.get(name);
    const state = invalid || result?.level === "err" ? "invalid"
      : testingSection === name ? "testing" : result?.level === "ok" ? "ok"
      : dirty ? "dirty" : configReady && !configChecks[name] ? "format" : "";
    const label = { invalid: "需检查", ok: result?.label || "验证通过", format: "格式已检查", dirty: "有修改未保存", testing: "正在测试" }[state] || "未验证";
    states[name] = state;
    const entry = name === "model" ? $("#config-role-model") : $("#config-nav-" + name);
    renderConfigIndicator(entry, $("#config-status-" + (name === "model" ? "role-model" : name)), state, label);
    if (name === configSection) {
      $("#config-detail-status").textContent = label + (dirty && state !== "dirty" ? " · 有修改未保存" : "");
      const feedback = $("#config-test-message");
      feedback.textContent = testingSection === name ? "正在测试当前分区…" : result?.detail || result?.text || "";
      feedback.className = "form-msg " + (result?.level || "");
    }
  }
  const modelStates = modelRoles.map(role => states[role]);
  const modelState = ["invalid", "testing", "dirty"].find(state => modelStates.includes(state))
    || (modelStates.every(state => state === "ok") ? "ok" : "");
  const modelLabel = { invalid: "需检查", testing: "正在测试", dirty: "有修改未保存", ok: "三类模型验证通过" }[modelState] || "待验证";
  renderConfigIndicator($("#config-nav-model"), $("#config-status-model"), modelState, modelLabel);
  $("#config-save-state").textContent = !configReady ? "正在读取配置…" : dirtyConfigSections.size ? `${dirtyConfigSections.size} 个分区待保存` : "";
  $("#config-footer").hidden = !configSection && !dirtyConfigSections.size && !$("#form-msg").textContent;
  renderConfigRound();
}

function revealConfigField(node) {
  if (!node) return;
  const name = node.closest?.("[data-config-section]")?.dataset.configSection;
  showTab("config");
  if (name) showConfigSection(name);
  const help = node.closest?.("details");
  if (help) help.open = true;
  node.focus();
}

function markConfigInvalid(node, message) {
  node.classList.add("invalid");
  node.setAttribute("aria-invalid", "true");
  const field = node.closest(".field") || node.parentElement;
  field.querySelector(".validation-message")?.remove();
  field.appendChild(el("p", "hint-err validation-message", message));
}

function showConfigErrors(detail, reveal = true) {
  let first = null;
  if (Array.isArray(detail)) {
    for (const error of detail) {
      const name = error.loc?.at(-1);
      const node = Array.from($$("#config-form [name]")).find((input) => input.name === name)
        || (name === "asr_model" ? $("#f-model") : /CPU|CUDA|compute_type/.test(error.msg || "") ? $("#f-ctype") : null);
      if (!node) continue;
      markConfigInvalid(node, error.msg || "请检查此项配置");
      const section = node.closest("[data-config-section]")?.dataset.configSection;
      if (section) configServerErrors.set(section, error.msg);
      first ||= node;
    }
  }
  refreshConfigSections();
  if (reveal) revealConfigField(first);
}

/* ================= 校验规则（与后端镜像） ================= */
const RULES = {
  "uint": (v) => v === "" || /^\d{1,16}$/.test(v.trim()) && Number.isSafeInteger(Number(v)),
  "uint-or-empty": (v) => v === "" || /^\d{1,16}$/.test(v.trim()) && Number.isSafeInteger(Number(v)),
  "context-tokens": (v) => RULES["uint-or-empty"](v) && (Number(v) === 0 || Number(v) > 128),
  "posint-or-empty": (v) => v === "" || /^\d{1,5}$/.test(v.trim()),
  "range": (v, node) => {
    if (v.trim() === "") return false;
    const n = Number(v);
    return !isNaN(n) && n >= Number(node.dataset.min) && n <= Number(node.dataset.max);
  },
  "lang": (v) => /^[a-zA-Z\-]{2,16}$/.test(v.trim()),
  "dirname": (v) => {
    const t = v.trim();
    return t !== "" && !/^[\\/]/.test(t) && !/[<>:"|?*\x00-\x1f]/.test(t) && !t.split(/[\\/]/).some((p) => p === "." || p === ".." || !p);
  },
  "nonempty-if-visible": (v, node) => node.hidden || v.trim() !== "",
};

function validateNode(node) {
  const rule = node.dataset.rule;
  if (!rule) return true;
  const ok = RULES[rule] ? RULES[rule](node.value, node) : true;
  node.classList.toggle("invalid", !ok);
  node.setAttribute("aria-invalid", String(!ok));
  return ok;
}

function validateForm() {
  let ok = true, firstBad = null;
  configServerErrors.clear();
  $$("#config-form .validation-message").forEach((node) => node.remove());
  $$("#config-form .invalid").forEach((node) => { node.classList.remove("invalid"); node.removeAttribute("aria-invalid"); });
  $$("#config-form [data-rule]").forEach((node) => {
    if (!validateNode(node)) {
      ok = false;
      firstBad = firstBad || node;
      markConfigInvalid(node, node.dataset.msg || "值不合法");
    }
  });
  // 模型联动
  const localInput = $("#f-model-local");
  if ($("#f-model").value === "__local__" && !localInput.value.trim()) {
    ok = false;
    markConfigInvalid(localInput, "本地模型目录不能为空");
    firstBad = firstBad || localInput;
  } else {
    localInput.classList.remove("invalid");
  }
  const device = $("#f-device").value, precision = $("#f-ctype").value;
  if ((device === "cpu" && ["float16", "float32"].includes(precision))
      || (device === "cuda" && ["int8", "int8_float16"].includes(precision))) {
    ok = false;
    firstBad ||= $("#f-ctype");
    markConfigInvalid($("#f-ctype"), device === "cpu" ? "CPU 请使用 int8 或 int8_float16" : "CUDA 请使用 float16 或 float32");
  }
  if ($("#f-quality-enabled").checked) {
    for (const [id, present, message] of [
      ["#f-quality-base", $("#f-quality-base").value.trim(), "启用云端校验时，请填写接口地址"],
      ["#f-quality-model", $("#f-quality-model").value.trim(), "启用云端校验时，请填写模型名称"],
      ["#f-quality-key", configuredSecret("quality_api_key", "#f-quality-key"), "启用云端校验时，请配置 API Key"],
    ]) {
      if (present) continue;
      ok = false;
      firstBad ||= $(id);
      markConfigInvalid($(id), message);
    }
  }
  for (const role of Object.keys(remoteRoles)) {
    const base = $("#f-" + role + "-base"), output = $("#f-" + role + "-output");
    let validBase = true;
    if (base.value.trim()) {
      try {
        const url = new URL(base.value.trim());
        validBase = url.protocol === "https:" && !url.username && !url.password && !url.search && !url.hash
          && (!url.port || url.port === "443") && url.hostname !== "localhost";
      } catch { validBase = false; }
    }
    if (!validBase) {
      ok = false;
      firstBad ||= base;
      markConfigInvalid(base, "接口须为公网 HTTPS 地址，不能含账号、查询参数或片段");
    }
    const context = Number($("#f-" + role + "-context").value);
    if (context && Number(output.value) >= context) {
      ok = false;
      firstBad ||= output;
      markConfigInvalid(output, "最大输出必须小于上下文窗口");
    }
  }
  refreshConfigSections();
  revealConfigField(firstBad);
  return ok;
}

function configEdited(event) {
  const node = event.target;
  node.closest?.(".field")?.querySelector(".validation-message")?.remove();
  if (node.dataset?.rule) {
    if (!validateNode(node)) markConfigInvalid(node, node.dataset.msg || "值不合法");
  }
  else { node.classList.remove("invalid"); node.removeAttribute("aria-invalid"); }
  const section = node.closest?.("[data-config-section]")?.dataset.configSection;
  if (!section) return;
  if (node.id !== "f-test-bvid") dirtyConfigSections.add(section);
  configServerErrors.delete(section);
  configRevisions.set(section, (configRevisions.get(section) || 0) + 1);
  configTestResults.delete(section);
  refreshConfigSections();
}
$("#config-form").addEventListener("input", configEdited);
$("#config-form").addEventListener("change", configEdited);
$("#f-msource").addEventListener("change", updateModelState);
$("#f-model").addEventListener("change", () => {
  $("#f-model-local").hidden = $("#f-model").value !== "__local__";
  if ($("#f-model-local").hidden) {
    $("#f-model-local").classList.remove("invalid");
    $("#f-model-local").removeAttribute("aria-invalid");
    $("#f-model-local").parentElement.querySelector(".validation-message")?.remove();
  }
  updateModelState();
});
$("#f-device").addEventListener("change", updateDeviceHint);

/* ================= 配置 ================= */

function formValues() {
  const fd = new FormData($("#config-form"));
  const data = Object.fromEntries(fd.entries());
  data.prefer_subtitle = $("#f-sub").checked;
  data.quality_enabled = $("#f-quality-enabled").checked;
  for (const role of Object.keys(remoteRoles)) {
    data[role + "_context_tokens"] = Number($("#f-" + role + "-context").value);
    data[role + "_max_output_tokens"] = Number($("#f-" + role + "-output").value);
  }
  data.clear_credentials = $("#f-clear-credentials").checked;
  data.clear_secrets = Array.from($$("[data-clear]:checked"), (node) => node.dataset.clear);
  data.asr_model = data.asr_model_select === "__local__"
    ? $("#f-model-local").value.trim() : data.asr_model_select;
  delete data.asr_model_select;
  return data;
}

async function loadConfig() {
  const res = await fetch("/api/config");
  const cfg = await res.json();
  if (!res.ok) throw new Error(cfg.detail || "读取配置失败");
  savedConfig = cfg;
  configReady = true;
  configReadVersion++;
  configTestResults.clear();
  $("#config-form").inert = false;
  if (loadErrors.has("配置")) setFormMsg("已重新读取保存的配置。", "ok");
  clearLoadError("配置");
  dirtyConfigSections.clear();
  configServerErrors.clear();
  $$("#config-form .validation-message").forEach((node) => node.remove());
  $$("#config-form .invalid").forEach((node) => { node.classList.remove("invalid"); node.removeAttribute("aria-invalid"); });
  $("#f-sessdata").value = "";
  $("#f-clear-credentials").checked = false;
  $("#f-mid").value = cfg.mid || "";
  $("#f-bjct").value = "";
  $$("[data-secret]").forEach((node) => {
    node.value = "";
    node.placeholder = cfg[node.name + "_set"] ? "已配置；留空保留" : "未配置";
  });
  $$("[data-clear]").forEach((node) => { node.checked = false; });
  $("#f-sub").checked = !!cfg.prefer_subtitle;
  $("#f-rsleep").value = cfg.request_sleep;
  $("#f-dsleep").value = cfg.download_sleep;
  const inList = ["tiny", "base", "small", "medium", "large-v3"].includes(cfg.asr_model);
  $("#f-model").value = inList ? cfg.asr_model : "__local__";
  $("#f-model-local").value = inList ? "" : cfg.asr_model;
  $("#f-model-local").hidden = inList;
  $("#f-device").value = cfg.device;
  $("#f-ctype").value = cfg.compute_type;
  $("#f-lang").value = cfg.language;
  $("#f-prompt").value = cfg.initial_prompt;
  $("#f-msource").value = cfg.model_source;
  $("#f-mdir").value = cfg.model_dir;
  $("#f-ddir").value = cfg.data_dir;
  $("#f-odir").value = cfg.out_dir;
  $("#f-quality-enabled").checked = !!cfg.quality_enabled;
  for (const role of Object.keys(remoteRoles)) {
    $("#f-" + role + "-base").value = cfg[role + "_api_base"] || "";
    $("#f-" + role + "-model").value = cfg[role + "_model"] || "";
    $("#f-" + role + "-context").value = cfg[role + "_context_tokens"] || "";
    $("#f-" + role + "-output").value = cfg[role + "_max_output_tokens"] || "";
    remoteModels[role] = [];
    $("#" + role + "-model-options").replaceChildren();
    $("#" + role + "-model-limits").textContent = "";
  }
  $("#sess-state").textContent = cfg.sessdata_set ? "" : "按 UP 主获取投稿需要登录凭据。";
  $("#sess-state").className = "hint";
  updateDeviceHint();
  updateModelState();
  refreshConfigSections();
  updateBrowserControls();
  updateAnalysisControls();
  return cfg;
}

function setFormMsg(text, cls) {
  const box = $("#form-msg");
  box.textContent = text;
  box.className = "form-msg " + (cls || "");
  $("#config-footer").hidden = !configSection && !dirtyConfigSections.size && !text;
}

async function saveConfig(e) {
  e.preventDefault();
  if (!configReady || !taskStateKnown || configSaving || taskBusy || startSubmitting || configTesting) return;
  if (!validateForm()) { setFormMsg("有字段不合法，已标红，修改后再保存", "err"); return; }
  const payload = formValues();
  payload.sessdata = $("#f-sessdata").value.trim();
  configSaving = true;
  $("#btn-save").disabled = true;
  setFormMsg("正在保存全部配置…", "");
  try {
    const res = await fetch("/api/config", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const d = await res.json();
    if (!res.ok) {
      showConfigErrors(d.detail);
      throw new Error(errorText(d.detail, "请检查配置"));
    }
    try { await loadConfig(); }
    catch (err) {
      configReady = false;
      updateAnalysisControls();
      $("#config-form").inert = true;
      const message = "配置已保存，重新读取失败。请重试连接。";
      setFormMsg(message, "warn");
      loadErrors.set("配置", message);
      renderConnection();
      return;
    }
    setFormMsg("全部配置已保存，上一版已备份到 config.backup.json。", "ok");
    await Promise.allSettled([refreshLibrary()]);
  } catch (err) {
    setFormMsg("保存失败：" + (err.message || "无法确认保存结果，请检查连接后重试"), "err");
  } finally {
    configSaving = false;
    updateBrowserControls();
  }
}
$("#btn-save").addEventListener("click", saveConfig);
$("#config-form").addEventListener("submit", saveConfig);

$("#sess-toggle").addEventListener("click", () => {
  const i = $("#f-sessdata");
  i.type = i.type === "password" ? "text" : "password";
  $("#sess-toggle").textContent = i.type === "password" ? "显示" : "隐藏";
});

function configTestInputs(name) {
  const fields = configTestFields[name];
  const data = Object.fromEntries(Object.entries(fields).map(([field, selector]) => {
    const value = $(selector).value || "";
    return [field, field === "initial_prompt" ? value : value.trim()];
  }));
  if (name === "model" && data.asr_model === "__local__") data.asr_model = $("#f-model-local").value.trim();
  const clears = Array.from($$("[data-clear]:checked"), node => node.dataset.clear).filter(field => Object.hasOwn(fields, field) || (name === "youtube" && field === "youtube_cookie"));
  if (clears.length) data.clear_secrets = clears;
  if (name === "bilibili") {
    data.clear_credentials = $("#f-clear-credentials").checked;
    if (!data.test_bvid) delete data.test_bvid;
  }
  return data;
}

function modelTestInputs(role) {
  return { ...configTestInputs(role), [role + "_context_tokens"]: Number($("#f-" + role + "-context").value),
    [role + "_max_output_tokens"]: Number($("#f-" + role + "-output").value) };
}

for (const [role, button] of Object.entries(remoteRoles)) {
  const base = $("#f-" + role + "-base"), name = $("#f-" + role + "-model");
  const context = $("#f-" + role + "-context"), output = $("#f-" + role + "-output");
  const options = $("#" + role + "-model-options"), message = $("#" + role + "-model-limits");
  function fillLimits(keepUnknown = false) {
    const model = remoteModels[role]?.find(row => row.id === name.value.trim());
    const limits = [model?.context_window || (keepUnknown && context.value) || "", model?.max_output_tokens || (keepUnknown && output.value) || ""];
    [context.value, output.value] = limits;
    message.textContent = "";
  }
  name.addEventListener("input", () => fillLimits());
  base.addEventListener("input", () => {
    remoteModels[role] = [];
    options.replaceChildren();
    fillLimits();
  });
  $(button).addEventListener("click", async () => {
    if (configTestsLocked()) return;
    const body = JSON.stringify(configTestInputs(role));
    const inputs = JSON.stringify(modelTestInputs(role));
    const version = configReadVersion, revision = configRevisions.get(role);
    configTesting = true;
    updateBrowserControls();
    message.textContent = "正在读取模型…";
    try {
      const url = "/api/config/models" + (role === "distill" ? "?target=distill" : "");
      const res = await fetch(url, { method: "POST", headers: { "Content-Type": "application/json" }, body });
      const data = await res.json();
      if (version !== configReadVersion || revision !== configRevisions.get(role) || inputs !== JSON.stringify(modelTestInputs(role))) {
        message.textContent = "读取期间配置已修改，请重新读取。";
        return;
      }
      if (!res.ok) throw new Error(errorText(data.detail, "读取模型列表失败"));
      remoteModels[role] = data.models;
      options.replaceChildren(...data.models.map((row) => {
        const option = el("option", "", row.name);
        option.value = row.id;
        return option;
      }));
      const previous = JSON.stringify(modelTestInputs(role));
      if (data.models.some(row => row.id === name.value.trim())) fillLimits(true);
      if (previous !== JSON.stringify(modelTestInputs(role))) configEdited({ target: context });
      message.textContent = data.models.length ? `已读取 ${data.models.length} 个模型` : "接口未返回模型列表";
    } catch (err) {
      message.textContent = err.message || "读取失败，可手动填写模型名称。";
    } finally {
      configTesting = false;
      updateBrowserControls();
    }
  });
}

function setConfigResultsOpen(open, moveFocus = false) {
  $("#config-results").hidden = !open;
  const toggle = $("#config-results-toggle");
  toggle.setAttribute("aria-expanded", String(open));
  toggle.textContent = open ? "收起测试结果" : "测试结果";
  if (moveFocus) (open ? $("#config-results-close") : toggle).focus();
}

function renderConfigRound() {
  let complete = 0;
  for (const [name, row] of configRound) {
    if (row.result) complete++;
    const stale = row.result && (row.stale || row.version !== configReadVersion || row.revision !== configRevisions.get(name));
    const label = stale ? row.result.status + " · 配置已更新" : row.result?.status || (name === testingSection ? "测试中" : "等待测试");
    row.status.textContent = label;
    row.status.className = "config-result-status " + (stale ? "warn" : row.result?.level || "");
    row.message.textContent = row.result?.text || "";
    row.message.hidden = !row.message.textContent;
  }
  const progress = $("#config-results-progress");
  const text = configRound.size ? `${complete} / ${configRound.size} 项完成` : "";
  if (progress.textContent !== text) progress.textContent = text;
}

function configTestsLocked() {
  return !configReady || !taskStateKnown || configTesting || taskBusy || configSaving || startSubmitting;
}

function selectedConfigTests() {
  return Array.from($$("[data-config-pick]")).filter(input => input.checked)
    .flatMap(input => input.dataset.configPick === "model" ? modelRoles : [input.dataset.configPick]);
}

function updateConfigTestButtons() {
  const count = selectedConfigTests().length;
  $("#config-prepare-asr").disabled = configTestsLocked();
  $("#config-test-selected").disabled = configTestsLocked() || !count;
  $("#config-test-selected").textContent = count ? `测试所选（${count}）` : "测试所选";
  $("#config-clear-selection").hidden = !count;
  $("#config-clear-selection").disabled = configTesting;
  $$("[data-config-pick]").forEach(input => { input.disabled = configTesting; });
}

async function testConfigTarget(name, body, current, prepare = false) {
  try {
    const res = await fetch("/api/config/test?target=" + (name === "quality" ? "summary" : name)
      + (prepare ? "&prepare_model=true" : ""), {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body,
    });
    const d = await res.json();
    if (!res.ok) {
      if (current() && Array.isArray(d.detail)) showConfigErrors(d.detail, false);
      throw new Error(errorText(d.detail, "检查未完成"));
    }
    const entries = configChecks[name].map(([field, label]) => ({ ...d[field], label }));
    if (entries.some(({ status }) => !Object.hasOwn(checkStatus, status))) throw new Error("服务未返回此分区的测试结果。");
    const level = entries.some(({ status }) => status === "failed") ? "err"
      : entries.some(({ status }) => status === "ok") ? "ok" : "warn";
    const lines = entries.flatMap(({ label, status, message, model, device, compute_type, checks = [] }) => [
      model ? `模型 ${model}${device ? " · " + device + " / " + compute_type : ""}` : "",
      modelRoles.includes(name) ? message : `${label} · ${checkStatus[status]}　${message}`,
      ...checks.map(({ label, reasoning_effort, output_budget_tokens, usage = {} }) => {
        if (!reasoning_effort) return "";
        const tokens = [usage.prompt_tokens, usage.completion_tokens, usage.total_tokens]
          .map(value => value ?? "—");
        return `${label} · 思考 ${reasoning_effort} · 输出预算 ${output_budget_tokens ?? "—"}\n服务端用量（输入 / 输出 / 总计）${tokens.join(" / ")}`;
      }),
    ]).filter(Boolean);
    const label = name === "douyin" ? "运行环境通过" : name === "xiaoetong" || name === "youtube" ? "连接通过"
      : name === "bilibili" && d.login_check.status === "skipped" && d.video_check.status === "ok" ? "视频信息通过"
      : name === "bilibili" && d.login_check.status === "ok" && d.video_check.status === "skipped" ? "登录验证通过" : "";
    return { level, label, status: { err: "失败", ok: "通过", warn: "跳过" }[level], text: lines.join("\n"),
      detail: modelRoles.includes(name) ? entries[0].message : "" };
  } catch (err) {
    return { level: "err", status: "失败", text: err.message || "检查失败，请稍后重试" };
  }
}

$("#config-prepare-asr").addEventListener("click", async () => {
  if (configTestsLocked()) return;
  const status = $("#config-prepare-asr-status");
  configTesting = true;
  updateConfigTestButtons();
  status.textContent = "正在准备模型。请保留此页面，下载可能持续几分钟。";
  try {
    const body = JSON.stringify(configTestInputs("model"));
    const result = await testConfigTarget("model", body, () => true, true);
    status.textContent = result.text;
    if (result.level === "ok") await loadMeta().catch(() => {});
  } finally {
    configTesting = false;
    updateConfigTestButtons();
  }
});

async function runConfigTests(targets) {
  const names = [...new Set(targets)].filter(name => Object.hasOwn(configChecks, name));
  if (configTestsLocked() || !names.length) return;
  const version = configReadVersion;
  const testInputs = name => JSON.stringify(Object.hasOwn(remoteRoles, name) ? modelTestInputs(name) : configTestInputs(name));
  const inputs = names.map(name => ({ name, version, revision: configRevisions.get(name), body: testInputs(name) }));
  configRound.clear();
  const list = $("#config-results-list");
  list.replaceChildren(...inputs.map(({ name, version, revision }) => {
    const item = el("li"), title = el("div", "config-result-title");
    item.dataset.configResult = name;
    const link = el("button", "", configNames[name]);
    link.type = "button";
    link.addEventListener("click", () => openConfigSection(name));
    const status = el("span", "config-result-status");
    title.append(link, status);
    const message = el("p", "config-result-message");
    item.append(title, message);
    configRound.set(name, { status, message, version, revision });
    return item;
  }));
  $("#config-results-toggle").hidden = false;
  setConfigResultsOpen(true, true);
  configTesting = true;
  updateBrowserControls();
  let syncBilibili = false;
  try {
    for (const { name, revision, body } of inputs) {
      const row = configRound.get(name);
      const current = () => version === configReadVersion && revision === configRevisions.get(name)
        && body === testInputs(name);
    if (!current()) {
        row.result = { level: "warn", status: "跳过", text: "等待期间配置已修改，请重新选中该条目测试。" };
        renderConfigRound();
        continue;
      }
      testingSection = name;
      configTestResults.delete(name);
      refreshConfigSections();
      syncBilibili ||= name === "bilibili";
      row.result = await testConfigTarget(name, body, current);
      if (current()) configTestResults.set(name, row.result);
      else {
        row.stale = true;
        if (version === configReadVersion) configTestResults.set(name, { level: "warn", text: "测试期间当前配置已修改，请重新测试。" });
      }
      testingSection = "";
      refreshConfigSections();
    }
    if (syncBilibili) await syncTask();
  } finally {
    configTesting = false;
    testingSection = "";
    updateBrowserControls();
    refreshConfigSections();
  }
}

$("#btn-test").addEventListener("click", () => runConfigTests([configSection]));
$("#config-test-selected").addEventListener("click", () => runConfigTests(selectedConfigTests()));
$("#config-clear-selection").addEventListener("click", () => {
  $$("[data-config-pick]").forEach(input => { input.checked = false; });
  updateConfigTestButtons();
});
$$("[data-config-pick]").forEach(input => input.addEventListener("change", updateConfigTestButtons));
$("#config-results-toggle").addEventListener("click", () => setConfigResultsOpen($("#config-results").hidden, true));
$("#config-results-close").addEventListener("click", () => setConfigResultsOpen(false, true));

/* ================= 元信息 ================= */

async function loadMeta() {
  const res = await fetch("/api/meta");
  const data = await res.json();
  if (!res.ok) throw new Error(data.detail || "读取项目状态失败");
  clearLoadError("本机信息");
  meta = data;
  $("#meta-line").innerHTML = "";
  const gpuTag = el("span", "", meta.gpu ? "有 N 卡" : "无独显（CPU）");
  $("#meta-line").appendChild(gpuTag);
  const mTag = el("span", "", "已入库 " + meta.completed + " 篇");
  $("#meta-line").appendChild(mTag);
  $("#lib-count").textContent = meta.completed;
  updateDeviceHint();
  updateModelState();
}

function updateDeviceHint() {
  const hint = $("#gpu-hint");
  if ($("#f-device").value === "cuda" && !meta.gpu) {
    hint.textContent = "本机未检测到 N 卡，选 cuda 会启动失败，建议保持 cpu";
    hint.className = "hint-err";
  } else if ($("#f-device").value === "cuda") {
    hint.textContent = "GPU 查询命令可用；实际能否推理仍需验证，默认保持 cpu + int8";
    hint.className = "hint-ok";
  } else {
    hint.textContent = "本机无独立显卡时保持 cpu + int8";
    hint.className = "hint";
  }
}

function updateModelState() {
  const hint = $("#model-state");
  const name = $("#f-model").value === "__local__" ? "本地目录" : $("#f-model").value;
  if ($("#f-model").value === "__local__") { hint.textContent = "使用本地模型目录，不做下载"; return; }
  const ok = meta.models?.[name];
  const modelScopeReady = ok && $("#f-msource").value !== "hf";
  hint.textContent = modelScopeReady ? "✓ 已找到 ModelScope 本地缓存"
    : "可先下载并验证，首次转写也会准备模型。";
  hint.className = modelScopeReady ? "hint-ok" : "hint";
}

/* ================= 运行任务 ================= */

const mediaKey = (a) => a.id || a.bvid || "";
const mediaPlatform = (a) => a.platform || (/^BV[0-9A-Za-z]{10}$/.test(mediaKey(a)) ? "bilibili" : "unknown");
const platformLabels = { bilibili: "B站", youtube: "YouTube", douyin: "抖音", xiaoetong: "小鹅通", grok: "Grok Bot" };
const platformName = (a) => Object.hasOwn(platformLabels, mediaPlatform(a)) ? platformLabels[mediaPlatform(a)] : "未知平台";
const sourceName = (a) => a.source === "grok-import" ? "附件导入" : /^subtitle(?::|$)/.test(a.source || "") ? "字幕" : /^asr(?::|$)/.test(a.source || "") ? "本地转写" : a.source === "mixed" ? "分 P 来源不同" : "处理方式未知";
const partScope = (a) => a.legacy_first_part ? "旧稿 · 首 P" : a.parts?.length > 1 ? `${a.parts.length} 个分 P` : "";
const articleTime = (a) => mediaPlatform(a) === "grok" ? `导入时间：${a.date || "未知"}` : `视频发布：${a.published_date || "未知（未获取）"}`;
const articleTimestamp = (a) => mediaPlatform(a) === "grok" ? (a.created || 0) : (a.published_at ?? a.created ?? 0);
const authorKey = (a) => a.library_author || `${mediaPlatform(a)}:${a.author_id || "unknown:" + (a.up || "未知作者")}`;

let taskRecords = [];
let selectedTaskRecord = null;
let recordBusy = false;
let recordAutoKey = "";
let recordRefreshRun = "";
let recordViewPinned = false;
let displayedBatchInput = "";
let runPlatform = "bilibili";
const recognitionDrafts = new Map();

function executionSummary() {
  const platform = platformName({platform: runPlatform});
  if (runPlatform !== "bilibili") {
    $("#execution-summary").textContent = `当前选择 ${platform}。此处仅显示 B站任务状态与日志，切回 B站可操作。`;
    return;
  }
  if (activeSeasonTotal) {
    $("#execution-summary").textContent = `B站 · 正在处理整个合集 · 共 ${activeSeasonTotal} 条视频`;
    return;
  }
  const lines = [$("#r-bvids").value, $("#r-urls").value].join("\n").split(/\r?\n/).filter(s => s.trim());
  const config = selectedTaskRecord ? "任务保存的配置" : "配置页当前设置";
  const uid = $("#r-mid").value || selectedTaskRecord?.config?.mid || savedConfig.mid;
  const target = lines.length ? `已填 ${lines.length} 条输入` : uid ? `扫描 UP 主 ${uid}` : "尚未填写目标";
  const range = filteredBrowserItems().length ? $("#batch-position").textContent : "";
  $("#execution-summary").textContent = ["B站", range, target, config].filter(Boolean).join(" · ");
}

function selectRunPlatform(platform) {
  if (["douyin", "youtube", "xiaoetong"].includes(platform)) {
    $("#r-platform").value = runPlatform;
    showTab(platform);
    return;
  }
  recognitionDrafts.set(runPlatform, $("#recognition-input").value);
  runPlatform = platform;
  $("#r-platform").value = platform;
  const executable = platform === "bilibili";
  $$("[data-platform-bilibili]").forEach(node => { node.hidden = !executable; });
  $$(".monitor-panel .actions, .monitor-panel .step-number").forEach(node => { node.hidden = !executable; });
  $("#monitor-heading").textContent = executable ? "B站任务 · 执行与监控" : "当前 B站任务 · 只读";
  $("#platform-unavailable").hidden = executable;
  $("#recognition-only").hidden = !["youtube", "douyin"].includes(platform);
  $("#recognition-input").value = recognitionDrafts.get(platform) || "";
  $("#recognition-result").previewRequest = null;
  $("#recognition-result").replaceChildren();
  $("#recognition-result").hidden = true;
  $("#platform-capability").textContent = executable ? "可执行 · 字幕或本地转写" : platform === "xiaoetong" ? "请打开小鹅通转写页" : "仅识别输入 · 无法执行转写";
  showRecordSummary();
  updateBrowserControls();
}
$("#r-platform").addEventListener("change", () => selectRunPlatform($("#r-platform").value));

$("#dy-urls").addEventListener("input", () => {
  const count = $("#dy-urls").value.split(/\r?\n/).filter(line => line.trim()).length;
  $("#dy-draft-status").textContent = count ? `已填写 ${count} 条草稿，尚未预览或启动。` : "尚未填写。切换页面会保留本页草稿。";
  $("#dy-preview-result").previewRequest = null;
  $("#dy-preview-result").hidden = true;
  dyPreviewInput = null;
  dyDraftVersion++;
  dyRecord = null;
  $("#dy-record-select").value = "";
  $("#dy-record-summary").textContent = "输入已修改，将保存为新任务。";
  updateDouyinControls();
});
$("#btn-view-running-task").addEventListener("click", () => {
  if (executingPlatform === "bilibili") selectRunPlatform("bilibili");
  showTab(["douyin", "youtube", "xiaoetong"].includes(executingPlatform) ? executingPlatform : "run");
  if (executingPlatform === "youtube") $("#yt-monitor-heading").scrollIntoView?.({ block: "start" });
  if (executingPlatform === "xiaoetong") $("#xe-monitor-heading").scrollIntoView?.({ block: "start" });
});

function recordMessage(text, error = false) {
  $("#task-record-msg").textContent = text;
  $("#task-record-msg").className = "form-msg" + (error ? " err" : "");
}

function runOptions() {
  return {
    artifact_dir: $("#r-artifact-dir")?.value.trim() || (selectedTaskRecord?.run_options?.artifact_dir ? "" : undefined),
    mid: $("#r-mid").value.trim() ? Number($("#r-mid").value) : null,
    language: $("#r-language").value.trim() || null,
    limit: $("#r-limit").value.trim() ? Number($("#r-limit").value) : null,
    model: $("#r-model").value || null,
    force: $("#r-force").checked, no_subtitle: $("#r-nosub").checked,
  };
}

function showRecordSummary() {
  updateReviewOptions();
  const record = selectedTaskRecord;
  $("#task-record-summary").textContent = record
    ? `B站任务号 ${record.id} · 已保存在本机 · ${record.scope === "charge" ? "充电专属" : "全部视频"}`
    : runPlatform === "bilibili" ? "新任务：获取的 BV 会自动保存；也可手动填写后保存任务。" : "载入已有 B站任务会恢复它的来源、清单与批次。";
  const cfg = record?.config;
  $("#run-config-summary").textContent = cfg
    ? `本任务配置：${cfg.asr_model} · ${cfg.device} / ${cfg.compute_type} · ${cfg.language} · 校验${cfg.quality_enabled ? "开启（" + cfg.quality_model + "）" : "关闭"} · 输出 ${cfg.out_dir}。使用当前保存的凭据。`
    : runPlatform === "bilibili" ? "新任务使用配置页中已保存的设置；运行覆盖仅作用于本任务。" : "";
  executionSummary();
  updateDouyinControls();
}

/* 抖音页面保留自己的输入和历史；执行互斥状态仍来自全局任务。 */
function douyinOptions() {
  const options = { platform: "douyin", urls: $("#dy-urls").value.split(/\r?\n/).filter(line => line.trim()) };
  if ($("#dy-model").value.trim()) options.model = $("#dy-model").value.trim();
  if ($("#dy-language").value.trim()) options.language = $("#dy-language").value.trim();
  options.force = !!$("#dy-force").checked;
  options.artifact_dir = $("#dy-single-artifact-dir")?.value.trim() || (dyRecord?.run_options?.artifact_dir ? "" : undefined);
  if (dyRecord) options.task_record_id = dyRecord.id;
  return options;
}

function douyinMessage(message, error = false) {
  $("#dy-message").textContent = message;
  $("#dy-message").className = "form-msg" + (error ? " err" : "");
}

function updateDouyinControls() {
  updateYouTubeControls();
  updateXiaoetongControls();
  const locked = dyBusy || taskBusy || !dyKnown || !taskStateKnown || !configReady;
  const policy = dySnapshot.request_policy || {};
  const queue = dySnapshot.douyin_queue;
  const activeFailures = queue?.active_failed_count ?? queue?.failed_count ?? dySnapshot.failed_count;
  const cooling = Number(policy.retry_at) * 1000 > Date.now();
  const ownRunning = taskBusy && executingPlatform === "douyin" && dySnapshot.running && dySnapshot.running_platform === "douyin";
  $("#dy-preview").disabled = locked || !!policy.paused || !$("#dy-urls").value.trim();
  $("#dy-start").disabled = locked || !!policy.paused || !!dySnapshot.resumable || !!dySnapshot.failed_count || dyPreviewInput !== $("#dy-urls").value;
  $("#dy-stop").disabled = dyBusy || !dyKnown || !taskStateKnown || !ownRunning || dySnapshot.status === "stopping";
  $("#dy-resume").disabled = locked || !!policy.paused || !dySnapshot.resumable || (!!queue && !!activeFailures);
  $("#dy-retry").disabled = locked || !!policy.paused || !activeFailures;
  $("#dy-recheck").disabled = locked || !policy.paused || cooling;
  $("#dy-cancel-cooldown").disabled = locked || !policy.paused || !cooling;
  for (const id of ["dy-record-select", "dy-load-record", "dy-save-record"]) $("#" + id).disabled = locked;
  $("#dy-save-record").disabled ||= !$("#dy-urls").value.trim();
  $("#dy-collect").disabled = locked || !!policy.paused || !$("#dy-collection-url").value.trim();
  $("#dy-collection-resume").disabled = locked || !!policy.paused || !dyCollection?.id || !!dyCollection.complete;
  $("#dy-collection-select").disabled = locked;
  const collectionTask = $("#dy-collection-task-select");
  if (collectionTask) {
    collectionTask.disabled = locked || $("#dy-collection-select").value !== dyCollection?.id;
    $("#dy-collection-task-delete").disabled = collectionTask.disabled || !collectionTask.value;
  }
  $("#dy-collection-load").disabled = locked || !$("#dy-collection-select").value;
  $("#dy-collection-start").disabled = locked || !!policy.paused || !!dySnapshot.resumable || !!dySnapshot.failed_count || !dyCollection?.complete || !dyCollection.items?.length;
  $("#dy-collection-fill").disabled = locked || !dyCollection?.items?.length;
  $("#dy-collection-url").disabled = dyBusy || !!ownRunning;
  // 可以在另一平台运行时写草稿；请求和历史操作仍等待全局视频任务空闲。
  for (const id of ["dy-urls", "dy-model", "dy-language", "dy-force"]) $("#" + id).disabled = dyBusy || !!ownRunning;
}

function appendDouyinLog(text) {
  const box = $("#dy-log");
  if (!box.dataset.fresh) { box.replaceChildren(); box.dataset.fresh = "1"; }
  box.appendChild(el("span", "", String(text).replace(/\r/g, "\n")));
  while (box.childElementCount > 1000) box.firstElementChild.remove();
  if ($("#dy-log-follow").checked) box.scrollTop = box.scrollHeight;
}
$("#dy-log-follow").addEventListener("change", () => {
  if ($("#dy-log-follow").checked) $("#dy-log").scrollTop = $("#dy-log").scrollHeight;
});

function showDouyinSnapshot(snap) {
  const previousRun = dySnapshot.run_id;
  dyKnown = true;
  dySnapshot = snap;
  loadErrors.delete("douyin");
  const own = snap.platform === "douyin" || snap.running_platform === "douyin";
  const policy = snap.request_policy || {};
  $("#dy-status").textContent = snap.running && !own ? `${platformName({ platform: snap.running_platform || snap.platform })}任务正在运行，抖音操作等待空闲`
    : policy.paused && !snap.running ? "抖音访问已暂停，等待手动复验" : own ? douyinStatusLabels[snap.status] || "状态待确认" : "抖音任务空闲";
  const counts = own ? snap.counts || {} : {};
  const stages = { douyin_collection: "采集视频清单", collection: "采集视频清单", source: "读取当前作品", download: "获取并验证音轨", transcribe: "本机识别", model: "加载识别模型", export: "保存稿件", quality: "校验内容", merge: "汇总", recheck: "复验原操作", wait: "等待下一视频" };
  $("#dy-progress").textContent = `本轮成功 ${counts.success || 0} / 失败 ${counts.failed || 0} / 跳过 ${counts.skipped || 0}`
    + (own && snap.stage ? ` · ${stages[snap.stage] || snap.stage}` : "") + (own && snap.current_video ? ` · ${snap.current_video.id || snap.current_video}` : "");
  const queue = snap.douyin_queue;
  const queueRecovery = queue?.repairing && queue.settling
    ? "缺失稿件已补齐，请继续收尾或重试原批失败项。"
    : queue?.repairing
    ? (queue.active_failed_count ? "补齐稿件时有失败，请先只重试失败项；补齐后再处理原批失败。" : "先继续补齐缺失稿件，补齐后再处理原批失败。")
    : "当前批有失败时，重试后继续后续批次。";
  $("#dy-queue-progress").hidden = !queue;
  $("#dy-queue-progress").textContent = queue ? `整份清单 ${queue.total || 0} 条 · 已处理 ${queue.processed || 0} 条 · 失败 ${queue.failed_count || 0} 条 · ${douyinStatusLabels[queue.status] || "等待继续"}。${queueRecovery}清单完整不代表全部转写成功。` : "";
  if (snap.douyin_collection && (snap.collection_collecting || !dyCollectionPinned || snap.douyin_collection.id === dyCollection?.id)) {
    dyCollection = snap.douyin_collection;
    renderDouyinCollection();
  }
  $("#dy-pending").hidden = !(snap.pending_count || snap.failed_count || snap.resumable);
  $("#dy-pending").textContent = `未处理 ${snap.pending_count || 0} 项，失败 ${snap.failed_count || 0} 项。继续与重试使用本批保存的范围、模型和语言，不自动启动。完成本批前不能用新输入替换待办。`;
  $("#dy-policy").hidden = !policy.paused;
  const cooling = Number(policy.retry_at) * 1000 > Date.now();
  $("#dy-policy-detail").textContent = (policy.reason || "抖音访问暂停") + (cooling
    ? `；最早可检查 ${new Date(policy.retry_at * 1000).toLocaleString()}。` : "；可手动检查原操作。") + "取消冷却不等于恢复，也不会自动续跑。";
  clearTimeout(dyPolicyTimer);
  if (policy.paused && cooling && !snap.running) dyPolicyTimer = setTimeout(() => showDouyinSnapshot(dySnapshot), Math.min(2147483647, policy.retry_at * 1000 - Date.now() + 50));
  const failures = own ? snap.failed_items || [] : [];
  $("#dy-failures").replaceChildren(...failures.map(item => el("li", "", `${item.id || item.bvid || "当前条目"} · ${item.reason || "处理未完成"}`)));
  $("#dy-failures").hidden = !failures.length;
  const log = $("#dy-log"), scroll = log.scrollTop;
  log.replaceChildren(); log.dataset.fresh = "1";
  if (own) (snap.logs || []).forEach(appendDouyinLog);
  if (previousRun === snap.run_id && !$("#dy-log-follow").checked) log.scrollTop = scroll;
  if (own && snap.message) douyinMessage(snap.message, snap.status === "error");
  if (own && snap.run_id && !snap.running && dyFinishedRun !== snap.run_id) {
    dyFinishedRun = snap.run_id;
    refreshDouyinRecords();
    refreshDouyinCollections();
  }
  updateDouyinControls();
  renderConnection();
}

function syncDouyin() {
  if (dySync) return dySync;
  dySync = (async () => {
    const res = await fetch("/api/tasks?platform=douyin");
    const data = await res.json();
    if (!res.ok) throw new Error(errorText(data.detail, "抖音状态读取失败"));
    showDouyinSnapshot(data);
  })().catch(err => {
    dyKnown = false;
    clearTimeout(dyPolicyTimer);
    dyPolicyTimer = null;
    $("#dy-status").textContent = "抖音状态未知，请刷新后操作";
    loadErrors.set("douyin", err.message || "抖音状态读取失败");
    updateDouyinControls(); renderConnection();
  }).finally(() => { dySync = null; });
  return dySync;
}

function renderDouyinCollection() {
  const record = dyCollection, items = record?.items || [];
  const collecting = dySnapshot.collection_collecting && dySnapshot.douyin_collection?.id === record?.id;
  $("#dy-collection-status").textContent = record
    ? `${collecting ? "正在采集" : record.complete ? "清单完整（已确认末页）" : "部分清单（尚未确认完整）"} · 已获取 ${items.length} 条 · 已核对 ${record.pages || 0} 页${record.message ? " · " + record.message : ""}`
    : "尚未获取视频清单。";
  $("#dy-collection-result").hidden = !record;
  $("#dy-collection-source").textContent = record ? `${douyinCollectionLabels[record.kind] || "视频清单"} · ${record.url} · 清单 ${record.id}` : "";
  const tasks = $("#dy-collection-task-select");
  if (tasks) {
    const selected = tasks.value, first = el("option", "", "选择转写任务");
    const records = record?.transcription_tasks || [];
    first.value = "";
    tasks.replaceChildren(first, ...records.map(task => {
      const date = new Date(task.created_at * 1000).toLocaleString("zh-CN", { hour12: false });
      const option = el("option", "", [date, task.id, task.artifact_dir || "默认输出目录"].join(" · "));
      option.value = task.id;
      return option;
    }));
    tasks.value = records.some(task => task.id === selected) ? selected : "";
  }
  const select = $("#dy-collection-page"), pages = Math.ceil(items.length / 100);
  const current = Math.min(Math.max(0, Number(select.value) || 0), Math.max(0, pages - 1));
  select.replaceChildren(...Array.from({ length: pages }, (_, index) => {
    const option = el("option", "", `第 ${index + 1} 页 · ${index * 100 + 1}–${Math.min((index + 1) * 100, items.length)} 条`);
    option.value = String(index); return option;
  }));
  select.value = String(current); select.disabled = !pages;
  $("#dy-collection-items").replaceChildren(...items.slice(current * 100, (current + 1) * 100).map((item, index) =>
    el("li", "", `${current * 100 + index + 1}. ${item.title || "未提供标题"} · ${item.video_id || item.id}`)));
  updateDouyinControls();
}

async function refreshDouyinCollections() {
  const ticket = ++dyCollectionsRequest;
  try {
    const res = await fetch("/api/douyin/collections");
    const data = await res.json();
    if (!res.ok) throw new Error(errorText(data.detail, "抖音清单历史读取失败"));
    if (ticket !== dyCollectionsRequest) return;
    const select = $("#dy-collection-select"), selection = select.value || dyCollection?.id;
    const first = el("option", "", "选择清单"); first.value = "";
    const records = data.records || [];
    dyCollections = records;
    select.replaceChildren(first, ...records.map(record => {
      const option = el("option", "", `${record.id.slice(0, 8)} · ${douyinCollectionLabels[record.kind] || "视频清单"} · ${record.item_count ?? record.items?.length ?? 0} 条 · ${record.complete ? "完整" : "部分"}`);
      option.value = record.id; return option;
    }));
    select.value = records.some(record => record.id === selection) ? selection : "";
    loadErrors.delete("douyin-collections");
  } catch (err) {
    loadErrors.set("douyin-collections", err.message || "抖音清单历史读取失败");
  }
  updateDouyinControls(); renderConnection();
}

async function loadDouyinCollection() {
  if ($("#dy-collection-load").disabled) return;
  const id = $("#dy-collection-select").value, ticket = ++dyCollectionRequest;
  dyBusy = true; updateDouyinControls();
  try {
    const res = await fetch("/api/douyin/collections/" + encodeURIComponent(id));
    const record = await res.json();
    if (!res.ok) throw new Error(errorText(record.detail, "载入视频清单失败"));
    if (ticket !== dyCollectionRequest || $("#dy-collection-select").value !== id) return;
    dyCollection = record; dyCollectionPinned = true;
    $("#dy-collection-url").value = record.url;
    $("#dy-collection-page").value = "0";
    renderDouyinCollection();
  } catch (err) { douyinMessage(err.message || "载入失败", true); }
  finally { dyBusy = false; updateDouyinControls(); }
}

async function douyinCollectionAction(action) {
  const button = action === "collect" ? "dy-collect" : "dy-collection-" + action;
  if ($("#" + button).disabled) return;
  let path = "/api/douyin/collections", body;
  if (action === "start") {
    path += "/" + encodeURIComponent(dyCollection.id) + "/start";
    body = douyinOptions();
    body.artifact_dir = $("#dy-artifact-dir")?.value.trim() || undefined;
    delete body.platform; delete body.urls; delete body.task_record_id;
  } else body = action === "resume" ? { record_id: dyCollection.id } : { url: $("#dy-collection-url").value.trim() };
  dyBusy = true; updateDouyinControls();
  let failure = "";
  try {
    const res = await fetch(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
    const data = await res.json();
    if (!res.ok) throw new Error(errorText(data.detail, "清单操作失败"));
    if (action !== "start") dyCollectionPinned = false;
    if (data.record) { dyCollection = data.record; renderDouyinCollection(); }
    douyinMessage(action === "start" ? "已提交整份清单转写，正在同步状态。" : "已提交清单采集，可在抖音任务区停止。");
  } catch (err) { failure = err instanceof TypeError ? "响应中断，正在确认状态，请勿重复提交。" : err.message || "清单操作失败"; }
  finally {
    if (taskSync) await taskSync;
    if (dySync) await dySync;
    await syncTask();
    await refreshDouyinCollections();
    dyBusy = false; updateDouyinControls();
    if (failure) douyinMessage(failure, true);
  }
}

$("#dy-collection-url").addEventListener("input", () => { ++dyCollectionRequest; updateDouyinControls(); });
$("#dy-collection-select").addEventListener("change", () => { ++dyCollectionRequest; updateDouyinControls(); });
$("#dy-collection-load").addEventListener("click", loadDouyinCollection);
$("#dy-collection-page").addEventListener("change", renderDouyinCollection);
for (const action of ["collect", "resume", "start"]) {
  $("#" + (action === "collect" ? "dy-collect" : "dy-collection-" + action)).addEventListener("click", () => douyinCollectionAction(action));
}
$("#dy-collection-fill").addEventListener("click", () => {
  if ($("#dy-collection-fill").disabled) return;
  const start = (Number($("#dy-collection-page").value) || 0) * 100;
  $("#dy-urls").value = dyCollection.items.slice(start, start + 100).map(item => item.source_url).join("\n");
  ++dyDraftVersion; dyPreviewInput = null; dyRecord = null;
  $("#dy-record-select").value = "";
  $("#dy-record-summary").textContent = "新任务：使用当前保存的配置。";
  $("#dy-preview-result").hidden = true;
  $("#dy-draft-status").textContent = `已填入清单第 ${start / 100 + 1} 页，请预览后开始转写。${dyCollection.complete ? "" : "这是部分清单，不代表全部作品。"}`;
  updateDouyinControls();
});

async function refreshDouyinRecords() {
  const ticket = ++dyHistoryRequest;
  try {
    const res = await fetch("/api/task-records?platform=douyin");
    const data = await res.json();
    if (!res.ok) throw new Error(errorText(data.detail, "抖音历史读取失败"));
    if (ticket !== dyHistoryRequest) return;
    dyRecords = data.records || [];
    const selection = $("#dy-record-select").value;
    const first = el("option", "", "新任务"); first.value = "";
    $("#dy-record-select").replaceChildren(first, ...dyRecords.map(record => {
      const option = el("option", "", `${record.id.slice(0, 8)} · ${record.source_label || "抖音"} · ${douyinStatusLabels[record.status] || "状态待确认"}`);
      option.value = record.id; return option;
    }));
    $("#dy-record-select").value = dyRecords.some(record => record.id === selection) ? selection : dyRecord?.id || "";
    loadErrors.delete("douyin-history"); renderConnection();
  } catch (err) {
    loadErrors.set("douyin-history", err.message || "抖音历史读取失败"); renderConnection();
  }
}

async function loadDouyinRecord() {
  if ($("#dy-load-record").disabled) return;
  const id = $("#dy-record-select").value;
  if (!id) { dyRecord = null; $("#dy-record-summary").textContent = "新任务，当前草稿保留。"; return; }
  dyBusy = true; updateDouyinControls();
  const version = dyDraftVersion;
  try {
    const res = await fetch("/api/task-records/" + encodeURIComponent(id) + "?platform=douyin");
    const record = await res.json();
    if (!res.ok) throw new Error(errorText(record.detail, "载入抖音任务失败"));
    if (version !== dyDraftVersion || $("#dy-record-select").value !== id) return;
    if (record.platform !== "douyin") throw new Error("历史任务平台不匹配");
    dyRecord = record;
    $("#dy-urls").value = record.inputs?.urls || "";
    $("#dy-model").value = record.run_options?.model || "";
    $("#dy-language").value = record.run_options?.language || "";
    $("#dy-force").checked = !!record.run_options?.force;
    if ($("#dy-single-artifact-dir")) $("#dy-single-artifact-dir").value = record.run_options?.artifact_dir || "";
    dyPreviewInput = null; $("#dy-preview-result").hidden = true;
    $("#dy-record-summary").textContent = `已载入 ${record.id}；使用该任务保存的配置，凭据读取当前配置。`;
    updateReviewOptions();
    $("#dy-draft-status").textContent = "已载入历史输入，请重新预览。";
    douyinMessage("历史已载入；保存按钮将另存为新任务，不覆盖原任务。");
  } catch (err) { douyinMessage(err.message || "载入失败", true); }
  finally { dyBusy = false; updateDouyinControls(); }
}

async function saveDouyinRecord() {
  const options = douyinOptions();
  delete options.task_record_id; delete options.urls;
  const res = await fetch("/api/task-records?platform=douyin", { method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ inputs: { urls: $("#dy-urls").value, bvids: "" }, run_options: options }) });
  const data = await res.json();
  if (!res.ok) throw new Error(errorText(data.detail, "保存抖音任务失败"));
  dyRecord = data.record;
  $("#dy-record-summary").textContent = `已保存任务 ${dyRecord.id}。`;
  await refreshDouyinRecords();
  $("#dy-record-select").value = dyRecord.id;
  return dyRecord;
}

async function previewDouyin() {
  if ($("#dy-preview").disabled) return;
  const input = $("#dy-urls").value, version = dyDraftVersion, box = $("#dy-preview-result");
  const request = {}; box.previewRequest = request;
  dyBusy = true; updateDouyinControls(); box.hidden = false; box.textContent = "正在核对抖音输入…";
  try {
    const res = await fetch("/api/tasks/preview", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(douyinOptions()) });
    const data = await res.json();
    if (box.previewRequest !== request || version !== dyDraftVersion) return;
    if (!res.ok) throw new Error(errorText(data.detail, "预览失败"));
    box.replaceChildren(el("p", "", `接受 ${data.accepted.length} · 重复 ${data.duplicates.length} · 拒绝 ${data.rejected.length}`));
    const list = el("ul");
    data.accepted.forEach(item => list.appendChild(el("li", "", `${item.entry_type === "jingxuan" ? "抖音精选" : "抖音"} · ${item.video_id || item.id}`)));
    data.rejected.forEach(item => list.appendChild(el("li", "hint-err", `${item.input} · ${item.reason}`)));
    box.appendChild(list);
    dyPreviewInput = data.accepted.length && !data.rejected.length && data.accepted.every(item => item.platform === "douyin") ? input : null;
    $("#dy-draft-status").textContent = dyPreviewInput === input ? "输入预览通过，可在右侧开始转写。" : "输入仍有未通过项，请修改后重新预览。";
  } catch (err) { if (box.previewRequest === request) box.textContent = err.message || "预览失败"; }
  finally { dyBusy = false; await syncDouyin(); updateDouyinControls(); }
}

async function douyinAction(action) {
  if ($("#dy-" + action).disabled) return;
  dyBusy = true; updateDouyinControls();
  let failure = "";
  try {
    if (action === "start" && !dyRecord) await saveDouyinRecord();
    const body = action === "start" ? douyinOptions() : undefined;
    const res = await fetch("/api/tasks/" + action + "?platform=douyin", { method: "POST", headers: { "Content-Type": "application/json" }, body: body ? JSON.stringify(body) : undefined });
    const data = await res.json();
    if (!res.ok) throw new Error(errorText(data.detail, "抖音任务操作失败"));
    douyinMessage(action === "cancel-cooldown" ? "冷却已取消，仍需手动复验，不会自动续跑。" : "操作已提交，正在同步状态。");
  } catch (err) { failure = err instanceof TypeError ? "响应中断，正在确认状态，请勿重复提交。" : err.message || "操作失败"; }
  finally {
    if (taskSync) await taskSync;
    if (dySync) await dySync;
    await syncTask();
    dyBusy = false; updateDouyinControls();
    if (failure) douyinMessage(failure, true);
  }
}
$("#dy-preview").addEventListener("click", previewDouyin);
$("#dy-load-record").addEventListener("click", loadDouyinRecord);
$("#dy-save-record").addEventListener("click", async () => {
  if ($("#dy-save-record").disabled) return;
  dyBusy = true; updateDouyinControls();
  try { await saveDouyinRecord(); douyinMessage("已另存为新任务。"); }
  catch (err) { douyinMessage(err.message || "保存失败", true); }
  finally { dyBusy = false; updateDouyinControls(); }
});
for (const action of ["start", "stop", "resume", "retry", "recheck", "cancel-cooldown"]) $("#dy-" + action).addEventListener("click", () => douyinAction(action));
$("#dy-refresh").addEventListener("click", () => Promise.all([syncTask(), refreshDouyinRecords(), refreshDouyinCollections()]));

async function refreshTaskRecords(restore = false) {
  try {
    const res = await fetch("/api/task-records");
    const data = await res.json();
    if (!res.ok) throw new Error(errorText(data.detail, "读取历史任务失败"));
    taskRecords = data.records || [];
    const select = $("#task-record-select");
    const previous = selectedTaskRecord?.id || select.value;
    const empty = el("option", "", "新任务（使用当前配置）");
    empty.value = "";
    select.replaceChildren(empty, ...taskRecords.map(record => {
      const source = record.source_label || (record.scope === "charge" ? "充电专属" : "视频任务");
      const batches = record.list_complete ? `${record.total_batches || 0} 批` : record.item_count ? `已知 ${record.total_batches || 0} 批` : "批次数待扫描";
      const option = el("option", "", `${platformName({platform: record.platform || "bilibili"})} · ${source} · ${new Date(record.updated_at * 1000).toLocaleDateString()} · ${record.item_count || 0} 条 / ${batches} · ${record.id.slice(-8)}`);
      option.value = record.id;
      return option;
    }));
    select.value = taskRecords.some(record => record.id === previous) ? previous : "";
    loadErrors.delete("history");
    if (restore && taskStateKnown && runPlatform === "bilibili" && !recordViewPinned && !selectedTaskRecord && taskRecords.length && !taskBusy
        && !$("#r-bvids").value.trim() && !$("#r-urls").value.trim() && !$("#r-mid").value.trim()) {
      await loadTaskRecord(taskRecords[0].id, true);
    }
  } catch (err) {
    const message = "历史任务读取失败 · " + (err.message || "请重试");
    recordMessage(message, true);
    loadErrors.set("history", message);
  }
  renderConnection();
  updateBrowserControls();
}

function fillRecordBatch() {
  const items = filteredBrowserItems();
  const batch = Number($("#r-browser-batch").value) || 0;
  $("#r-bvids").value = items.slice(batch * 100, (batch + 1) * 100).map(item => item.bvid).join("\n");
  $("#r-urls").value = "";
  $("#r-mid").value = "";
  $("#input-preview").hidden = true;
}

async function loadTaskRecord(id, automatic = false) {
  if (recordBusy || (taskBusy && !automatic)) return;
  if (!id) {
    recordViewPinned = true;
    selectedTaskRecord = null;
    browserList = null;
    $("#r-bvids").value = $("#r-urls").value = $("#r-mid").value = $("#r-browser-url").value = "";
    for (const id of ["#r-limit", "#r-model", "#r-language", "#r-artifact-dir"]) if ($(id)) $(id).value = "";
    $("#r-force").checked = $("#r-nosub").checked = false;
    $("#input-preview").hidden = true;
    $("#source-details").open = true;
    renderBrowserStatus();
    renderBrowserResults();
    showRecordSummary();
    return;
  }
  recordBusy = true;
  updateBrowserControls();
  try {
    const res = await fetch("/api/task-records/" + encodeURIComponent(id));
    const record = await res.json();
    if (!res.ok) throw new Error(errorText(record.detail, "恢复历史任务失败"));
    if (record.platform && record.platform !== "bilibili") throw new Error("此任务的来源为" + platformName(record) + "，当前无法恢复其处理流程。");
    if (automatic && (runPlatform !== "bilibili" || $("#r-bvids").value.trim() || $("#r-urls").value.trim() || $("#r-mid").value.trim())) return;
    selectRunPlatform("bilibili");
    recordViewPinned = true;
    selectedTaskRecord = record;
    browserList = record.browser_list;
    $("#task-record-select").value = record.id;
    $("#r-browser-url").value = browserList?.url || "";
    $("#r-browser-scope").value = record.scope;
    $("#r-browser-batch").value = String(record.batch_index || 0);
    const options = record.run_options || {};
    for (const [id, key] of [["r-mid", "mid"], ["r-limit", "limit"], ["r-model", "model"], ["r-language", "language"], ["r-artifact-dir", "artifact_dir"]]) {
      if ($("#" + id)) $("#" + id).value = options[key] ?? "";
    }
    $("#r-force").checked = !!options.force;
    $("#r-nosub").checked = !!options.no_subtitle;
    $("#r-bvids").value = record.inputs?.bvids || "";
    $("#r-urls").value = record.inputs?.urls || "";
    renderBrowserStatus();
    renderBrowserResults(record.batch_index || 0);
    if (!$("#r-bvids").value && !$("#r-urls").value && filteredBrowserItems().length) fillRecordBatch();
    $("#source-details").open = !filteredBrowserItems().length;
    $("#input-preview").hidden = true;
    showRecordSummary();
    recordMessage("已恢复任务与所选批次，可直接预览并执行；尚未启动转写。");
  } catch (err) { recordMessage(err.message || "恢复历史任务失败", true); }
  finally { recordBusy = false; updateBrowserControls(); }
}

async function saveTaskRecord() {
  if (runPlatform !== "bilibili" || !configReady || taskBusy || recordBusy || !taskStateKnown) return null;
  recordBusy = true;
  updateBrowserControls();
  try {
    const source = browserList;
    const payload = {
      id: selectedTaskRecord?.id || source?.record_id || undefined,
      scope: $("#r-browser-scope").value,
      batch_index: Number($("#r-browser-batch").value) || 0,
      inputs: { bvids: $("#r-bvids").value, urls: $("#r-urls").value },
      run_options: runOptions(),
    };
    if (source?.url) payload.browser_list = {
      url: source.url, items: source.items || [], pages: source.pages || 0,
      complete: !!source.complete, stopped: !!source.stopped,
    };
    const res = await fetch("/api/task-records", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(errorText(data.detail, "保存任务失败"));
    selectedTaskRecord = data.record;
    recordViewPinned = true;
    showRecordSummary();
    recordMessage("任务已保存，下次可通过任务号恢复本批或导入下一批。");
    await refreshTaskRecords();
    return selectedTaskRecord;
  } catch (err) { recordMessage(err.message || "保存任务失败", true); return null; }
  finally { recordBusy = false; updateBrowserControls(); }
}

$("#btn-save-record").addEventListener("click", saveTaskRecord);
$("#btn-load-record").addEventListener("click", () => loadTaskRecord($("#task-record-select").value));
$("#task-record-select").addEventListener("change", () => loadTaskRecord($("#task-record-select").value));
$("#btn-next-batch").addEventListener("click", async () => {
  if (taskBusy || recordBusy || !taskStateKnown || runPlatform !== "bilibili") return;
  const next = (Number($("#r-browser-batch").value) || 0) + 1;
  if (next >= Math.ceil(filteredBrowserItems().length / 100)) return;
  const input = $("#r-bvids").value.trim();
  const hasEdits = (input && input !== displayedBatchInput) || $("#r-urls").value.trim() || $("#r-mid").value.trim();
  if (hasEdits && !window.confirm("导入下一批会替换当前手填的 BV、链接或 UID。继续导入吗？")) return;
  $("#r-browser-batch").value = String(next);
  renderBrowserResults();
  fillRecordBatch();
  await saveTaskRecord();
});

function updateBrowserControls() {
  const unavailable = runPlatform !== "bilibili";
  const unsafe = !configReady || !taskStateKnown || startSubmitting;
  $("#r-platform").disabled = (taskBusy && !unavailable) || startSubmitting || browserSubmitting || recordBusy;
  $("#btn-save").disabled = unsafe || taskBusy || configTesting || configSaving;
  $("#btn-test").disabled = unsafe || taskBusy || configTesting || configSaving;
  updateConfigTestButtons();
  for (const button of Object.values(remoteRoles)) $(button).disabled = unsafe || taskBusy || configTesting || configSaving;
  $("#r-browser-url").disabled = taskBusy || browserSubmitting || startSubmitting;
  $("#btn-browser-list").disabled = unavailable || unsafe || taskBusy || browserSubmitting || recordBusy || configTesting || importing || !!requestPolicy.paused;
  $("#btn-browser-stop").disabled = !browserCollecting || $("#btn-stop").disabled;
  $("#btn-browser-apply").disabled = unavailable || unsafe || taskBusy || browserSubmitting || recordBusy || !filteredBrowserItems().length;
  const locked = !taskStateKnown || taskBusy || startSubmitting || browserSubmitting || recordBusy;
  for (const id of ["#btn-save-record", "#btn-load-record", "#task-record-select", "#r-browser-scope", "#r-browser-batch"]) $(id).disabled = locked;
  $("#r-browser-batch").disabled ||= !filteredBrowserItems().length;
  $("#btn-save-record").disabled ||= unavailable || !configReady;
  $("#btn-next-batch").disabled = unavailable || unsafe || locked || (Number($("#r-browser-batch").value) || 0) + 1 >= Math.ceil(filteredBrowserItems().length / 100);
  const season = seasonNumber();
  const whole = $("#btn-whole-season");
  whole.hidden = !season;
  whole.disabled = unavailable || unsafe || locked || !!requestPolicy.paused || !wholeSeasonRecord();
  const help = $("#whole-season-help");
  help.hidden = !season;
  help.textContent = browserList?.complete && !browserCollecting
    ? `按清单顺序处理全部 ${browserList.items?.length || 0} 条视频及各自全部分 P，使用该清单保存的配置和当前运行覆盖项。手填输入会保留。`
    : "确认完整清单后可直接转写整个合集。";
  $("#btn-start").disabled = unavailable || !configReady || locked || !!requestPolicy.paused;
  for (const id of ["#r-bvids", "#r-urls", "#r-mid", "#r-limit", "#r-model", "#r-language", "#r-force", "#r-nosub"]) $(id).disabled = taskBusy || recordBusy || startSubmitting;
  executionSummary();
  updateDouyinControls();
}

const seasonNumber = () => browserList?.url?.match(/\/lists\/(\d+)\?type=season$/)?.[1];

function wholeSeasonRecord() {
  if (!seasonNumber() || !browserList.complete || !browserList.items?.length || browserCollecting) return null;
  return browserList.record_id || (selectedTaskRecord?.browser_list?.url === browserList.url ? selectedTaskRecord.id : null);
}

function filteredBrowserItems() {
  const items = browserList?.items || [];
  return $("#r-browser-scope").value === "charge" ? items.filter(item => item.charge_only === true) : items;
}

function renderBrowserStatus() {
  const field = $("#browser-list-status");
  if (!browserList) {
    field.textContent = requestPolicy.paused ? "B站请求已暂停，请先检查是否恢复；已有输入保留。" : "尚未获取。现有 BV、链接和待办会保留。";
    field.className = "hint";
    return "";
  }
  const phase = browserList.phase || (browserList.complete ? "done" : browserList.stopped ? "stopped" : "incomplete");
  const status = { opening: "正在打开独立浏览器…", waiting: "等待页面加载或登录…", collecting: "正在读取视频清单…",
    paging: "正在翻页并确认新视频…", done: "BV 获取结束", incomplete: "采集未完成，尚未确认末页",
    error: "页面获取失败", stopped: "页面获取已停止", paused: "页面获取已暂停" }[phase] || "正在获取页面…";
  field.textContent = status + (browserList.message ? " · " + browserList.message : "");
  field.className = ["error", "paused", "incomplete"].includes(phase) ? "hint-err" : "hint";
  return status;
}

function renderBrowserResults(requestedBatch = null) {
  const items = filteredBrowserItems();
  const count = Math.ceil(items.length / 100);
  const select = $("#r-browser-batch");
  const batch = Math.min(Number.isInteger(requestedBatch) ? requestedBatch : Number(select.value) || 0, Math.max(0, count - 1));
  select.replaceChildren(...Array.from({ length: count }, (_, i) => {
    const done = selectedTaskRecord?.batches?.[$("#r-browser-scope").value + ":" + i]?.status === "done";
    const option = el("option", "", `第 ${i + 1} / ${count} 批 · ${i * 100 + 1}–${Math.min((i + 1) * 100, items.length)} 条${done ? " · 已完成" : ""}`);
    option.value = String(i);
    return option;
  }));
  select.value = String(batch);
  select.disabled = !count;
  $("#browser-list-result").hidden = !browserList?.items?.length;
  const complete = browserList?.complete === true && !browserCollecting;
  $("#batch-position").textContent = count ? (complete ? "" : "已获取范围 · ") + `第 ${batch + 1} / ${count} 批 · ${items.length} 条` : "尚无可导入批次";
  const season = seasonNumber();
  const source = season ? `合集 ${season} · ` : "";
  $("#source-summary").textContent = source + (count ? $("#batch-position").textContent : "获取清单或导入已保存批次");
  $("#browser-list-summary").textContent = source + `已确认 ${browserList?.pages || 0} 页，已获取 ${browserList?.items?.length || 0} 条；`
    + (complete ? "已到最后一页。" : "尚未确认完整清单。")
    + ` ${complete ? "当前范围" : "目前已获取"} ${items.length} 条，${complete ? "共" : "已知"} ${count} 批，每批最多 100 条。`
    + (!items.length && browserList?.items?.length ? "没有页面明确标记为充电专属的视频，未按标题猜测。" : "")
    + (browserList?.stopped ? "已停止，保留停止前的结果。" : "");
  $("#browser-list-items").replaceChildren(...items.slice(batch * 100, (batch + 1) * 100).map(item =>
    el("li", "", `${item.bvid} · ${item.title || "未提供标题"}${item.charge_only === true ? " · 充电专属" : ""}`)));
  displayedBatchInput = items.slice(batch * 100, (batch + 1) * 100).map(item => item.bvid).join("\n");
  updateBrowserControls();
}

$("#r-browser-scope").addEventListener("change", async () => {
  const replace = displayedBatchInput && $("#r-bvids").value.trim() === displayedBatchInput && !$("#r-urls").value.trim();
  $("#r-browser-batch").value = "0";
  renderBrowserResults();
  if (replace) fillRecordBatch();
  if (selectedTaskRecord && !taskBusy) await saveTaskRecord();
});
$("#r-browser-batch").addEventListener("change", async () => {
  const replace = displayedBatchInput && $("#r-bvids").value.trim() === displayedBatchInput && !$("#r-urls").value.trim();
  renderBrowserResults();
  if (replace) fillRecordBatch();
  if (selectedTaskRecord && !taskBusy) await saveTaskRecord();
});

$("#btn-browser-list").addEventListener("click", async () => {
  if (!taskStateKnown || taskBusy || browserSubmitting || configTesting || importing || requestPolicy.paused) return;
  const url = $("#r-browser-url").value.trim();
  const message = $("#browser-list-msg");
  if (!url) {
    message.textContent = "请先粘贴 UP 主主页、投稿首页或指定合集的详情链接。";
    message.className = "form-msg err";
    return;
  }
  browserSubmitting = true;
  message.textContent = "正在发起页面获取…";
  message.className = "form-msg";
  setTaskStatus("running", "正在发起页面获取…");
  $("#btn-stop").disabled = true;
  updateBrowserControls();
  let failure = "";
  try {
    const res = await fetch("/api/tasks/browser-list", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ url, scope: $("#r-browser-scope").value }),
    });
    const data = await res.json();
    if (!res.ok) failure = errorText(data.detail, "无法获取页面，请检查链接后重试");
    else { selectedTaskRecord = null; recordViewPinned = false; recordAutoKey = ""; showRecordSummary(); }
  } catch (err) {
    failure = "未能确认获取是否启动，正在同步状态；请勿重复点击。";
  } finally {
    browserSubmitting = false;
    if (taskSync) await taskSync;
    await syncTask();
    updateBrowserControls();
    message.textContent = failure;
    message.className = "form-msg" + (failure ? " warn" : "");
  }
});

$("#btn-browser-apply").addEventListener("click", async () => {
  if (taskBusy || browserSubmitting || !filteredBrowserItems().length) return;
  const message = $("#browser-list-msg");
  message.className = "form-msg err";
  if ($("#r-mid").value.trim()) {
    message.textContent = "请先清空“UP主 UID（覆盖）”，再填入 BV；现有输入未更改。";
    return;
  }
  const previous = $("#r-bvids").value.split(/\r?\n/).map(s => s.trim()).filter(Boolean);
  const batch = Number($("#r-browser-batch").value) || 0;
  const selected = filteredBrowserItems().slice(batch * 100, (batch + 1) * 100);
  const merged = [...new Set([...previous, ...selected.map(item => item.bvid)])];
  const urls = $("#r-urls").value.split(/\r?\n/).filter(s => s.trim());
  if (merged.length + urls.length > 100) {
    message.textContent = "合并后 BV 与链接超过 100 条。请先处理当前批次，再清空或减少现有输入后填入所选批次；现有输入和全部采集结果均保留。";
    return;
  }
  $("#r-bvids").value = merged.join("\n");
  $("#input-preview").hidden = true;
  message.textContent = `已填入第 ${batch + 1} 批并去重，BV 列表共 ${merged.length} 条；原链接保留。请预览视频列表后启动任务，尚未开始转写。`;
  message.className = "form-msg ok";
  await saveTaskRecord();
  $("#source-details").open = false;
  $("#r-bvids").focus?.();
});

async function previewInputs(lines, mid, box, button, platform) {
  const request = {};
  box.previewRequest = request;
  box.hidden = false;
  box.textContent = "正在检查列表…";
  button.disabled = true;
  try {
    const res = await fetch("/api/tasks/preview", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ urls: lines.filter(s => s.trim()), mid }),
    });
    const data = await res.json();
    if (box.previewRequest !== request || platform !== runPlatform) return;
    if (!res.ok) throw new Error(errorText(data.detail, "输入检查失败"));
    box.replaceChildren(el("p", "", `接受 ${data.accepted.length} · 重复 ${data.duplicates.length} · 拒绝 ${data.rejected.length}`));
    const list = el("ul");
    data.accepted.forEach(a => list.appendChild(el("li", "", `${platformName(a)} · ${a.id}${a.platform !== platform ? "（非当前来源平台）" : a.scope === "all_parts" ? "（全部分 P）" : a.platform === "bilibili" ? "" : "（仅识别）"}`)));
    data.duplicates.forEach((a) => list.appendChild(el("li", "hint", `重复 · ${a.id}`)));
    data.rejected.forEach((a) => list.appendChild(el("li", "hint-err", `${a.input} · ${a.reason}`)));
    box.appendChild(list);
  } catch (err) { if (box.previewRequest === request && platform === runPlatform) box.textContent = err.message || "检查失败，请重试"; }
  finally { button.disabled = button.id === "btn-preview" && taskBusy; }
}
$("#btn-preview").addEventListener("click", () => previewInputs([$("#r-bvids").value, $("#r-urls").value].join("\n").split(/\r?\n/), $("#r-mid").value.trim() || null, $("#input-preview"), $("#btn-preview"), "bilibili"));
$("#btn-recognize").addEventListener("click", () => previewInputs($("#recognition-input").value.split(/\r?\n/), null, $("#recognition-result"), $("#btn-recognize"), runPlatform));
$("#recognition-input").addEventListener("input", () => {
  $("#recognition-result").previewRequest = null;
  $("#recognition-result").replaceChildren();
});
[$("#r-bvids"), $("#r-urls"), $("#r-mid")].forEach((node) => node.addEventListener("input", () => {
  $("#input-preview").previewRequest = null;
  $("#input-preview").hidden = true;
  executionSummary();
}));
$("#r-bvids").addEventListener("input", () => {
  $("#r-bvids").classList.remove("invalid");
  $("#r-bvids").removeAttribute("aria-invalid");
  $("#bvid-error").hidden = true;
});

function setTaskStatus(status, text) {
  const busy = status === "running" || status === "stopping";
  taskBusy = busy;
  const map = { idle: "", running: "running", stopping: "running", done: "done", done_with_failures: "error", error: "error", stopped: "", paused: "paused", incomplete: "paused", pending: "paused" };
  const dot = $("#task-dot");
  dot.className = "dot " + (map[status] || "");
  $("#status-text").textContent = text || ({
    idle: "空闲", running: "运行中…", stopping: "停止中，等待当前步骤结束…", done: "已完成", done_with_failures: "完成但有失败", error: "出错", stopped: "已停止", paused: "已暂停，等待手动检查", incomplete: "本轮扫描结束，清单未取完", pending: "本轮结束，仍有未处理项",
  }[status] || status);
  $("#btn-stop").disabled = status !== "running";
  $("#btn-preview").disabled = busy;
  updateImportControls();
}

function appendLog(text) {
  const box = $("#log-box");
  if (box.dataset.fresh === undefined) { box.textContent = ""; box.dataset.fresh = "1"; }
  text = String(text).replace(/\r/g, "\n");
  const span = el("span", "", text);
  if (/\[错误\]|失败|Error|!/.test(text.replace(/失败\s+0\b/g, ""))) span.className = "err";
  else if (/完成|命中字幕|汇总/.test(text)) span.className = "ok";
  else if (/提示|警告|停止|warn/i.test(text)) span.className = "warn";
  box.appendChild(span);
  while (box.childElementCount > 1000) box.firstElementChild.remove();
  if ($("#log-follow").checked) box.scrollTop = box.scrollHeight;
}

$("#log-follow").addEventListener("change", () => {
  if ($("#log-follow").checked) $("#log-box").scrollTop = $("#log-box").scrollHeight;
});

async function startTask(wholeSeason = false) {
  if (runPlatform !== "bilibili" || startSubmitting || !configReady || taskBusy || recordBusy || !taskStateKnown || requestPolicy.paused) return;
  let body;
  if (wholeSeason) {
    const task_record_id = wholeSeasonRecord();
    if (!task_record_id) return;
    const { language, model, force, no_subtitle, artifact_dir } = runOptions();
    body = { task_record_id, whole_season: true, language, model, force, no_subtitle, artifact_dir };
  } else {
    let bad = false;
    $$("#tab-run [data-rule]").forEach((n) => { if (!validateNode(n)) bad = true; });
    const bvids = $("#r-bvids").value.split(/\r?\n/).map((s) => s.trim()).filter(Boolean);
    if (bvids.some(bv => !/^BV[0-9A-Za-z]{10}$/.test(bv))) {
      $("#run-msg").textContent = "✗ 输入不是合法 BV 号（形如 BV1xxxxxxxxx）";
      $("#run-msg").className = "form-msg err";
      $("#bvid-error").textContent = $("#run-msg").textContent;
      $("#bvid-error").hidden = false;
      $("#r-bvids").classList.add("invalid");
      $("#r-bvids").setAttribute("aria-invalid", "true");
      const bvidInput = $("#r-bvids");
      const details = bvidInput.closest?.("details");
      if (details) details.open = true;
      bvidInput.focus();
      return;
    }
    if (bad) { $("#run-msg").textContent = "✗ 运行参数不合法，已标红"; $("#run-msg").className = "form-msg err"; return; }
    body = { ...runOptions(), bvids, urls: $("#r-urls").value.split(/\r?\n/).map((s) => s.trim()).filter(Boolean) };
  }
  startSubmitting = true;
  updateBrowserControls();
  let failure = "";
  try {
    if (!wholeSeason) {
      const record = await saveTaskRecord();
      if (!record) throw new Error("任务尚未保存，请先修正任务记录的错误后启动。");
      body.task_record_id = record.id;
      body.batch_index = Number($("#r-browser-batch").value) || 0;
      body.scope = $("#r-browser-scope").value;
    }
    $("#run-msg").textContent = wholeSeason ? "正在提交整合集任务…" : "正在提交任务…";
    const res = await fetch("/api/tasks/start", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    if (!res.ok) throw new Error(errorText((await res.json()).detail, "启动失败"));
  } catch (err) {
    failure = err instanceof TypeError ? "启动响应中断，请查看同步后的任务状态。" : err.message || "未能确认启动结果";
  } finally {
    if (taskSync) await taskSync;
    await syncTask();
    startSubmitting = false;
    updateBrowserControls();
    if (failure) { $("#run-msg").textContent = failure; $("#run-msg").className = "form-msg err"; }
  }
}
$("#btn-start").addEventListener("click", () => startTask());
$("#btn-whole-season").addEventListener("click", () => startTask(true));

async function stopTask() {
  if (!taskStateKnown || !taskBusy || executingPlatform !== "bilibili") return;
  $("#btn-stop").disabled = $("#btn-browser-stop").disabled = true;
  let failure = "";
  try {
    const res = await fetch("/api/tasks/stop", { method: "POST" });
    if (!res.ok) failure = errorText((await res.json()).detail, "停止失败，请重试");
  } catch (err) { failure = "未能确认停止结果，请检查当前状态。"; }
  if (taskSync) await taskSync;
  await syncTask();
  if (failure) {
    $("#run-msg").textContent = failure;
    $("#run-msg").className = "form-msg warn";
  }
}
$("#btn-stop").addEventListener("click", stopTask);
$("#btn-browser-stop").addEventListener("click", stopTask);

$("#btn-retry").addEventListener("click", async () => {
  if (runPlatform !== "bilibili" || !taskStateKnown || $("#btn-retry").disabled) return;
  $("#btn-retry").disabled = true;
  let failure = "";
  try {
    const res = await fetch("/api/tasks/retry", { method: "POST" });
    if (!res.ok) failure = errorText((await res.json()).detail, "重试失败");
  } catch { failure = "未能确认重试结果，请检查任务状态。"; }
  await syncTask();
  if (failure) { $("#run-msg").textContent = failure; $("#run-msg").className = "form-msg err"; }
});

$("#btn-resume").addEventListener("click", async () => {
  if (runPlatform !== "bilibili" || !taskStateKnown || $("#btn-resume").disabled) return;
  $("#btn-resume").disabled = true;
  try {
    const res = await fetch("/api/tasks/resume", { method: "POST" });
    const data = await res.json();
    if (!res.ok) throw new Error(errorText(data.detail, "无法继续本批"));
    await syncTask();
  } catch (err) {
    $("#run-msg").textContent = err.message || "无法继续本批";
    $("#run-msg").className = "form-msg err";
    $("#btn-resume").disabled = false;
  }
});

$("#btn-recheck").addEventListener("click", async () => {
  if (recheckSubmitting) return;
  recheckSubmitting = true;
  $("#btn-recheck").disabled = true;
  $("#btn-recheck").textContent = "正在发起检查…";
  let failure = "";
  try {
    const res = await fetch("/api/tasks/recheck", { method: "POST" });
    const data = await res.json();
    if (!res.ok) failure = errorText(data.detail, "无法检查，请重试");
  } catch (err) {
    failure = "未能确认检查结果，正在同步状态；请勿重复点击。";
  } finally {
    recheckSubmitting = false;
    await syncTask();
    if (failure) {
      $("#run-msg").textContent = failure;
      $("#run-msg").className = "form-msg warn";
    }
  }
});

$("#btn-cancel-cooldown").addEventListener("click", async () => {
  if (cooldownCancelling || taskBusy || !requestPolicy.paused) return;
  cooldownCancelling = true;
  $("#btn-cancel-cooldown").disabled = true;
  let message = "", failed = false;
  try {
    const res = await fetch("/api/tasks/cancel-cooldown", { method: "POST" });
    const data = await res.json();
    if (!res.ok) throw new Error(errorText(data.detail, "取消冷却失败"));
    message = "本地冷却已取消。请点击“检查是否恢复”；尚未请求平台或自动续跑。";
  } catch (err) {
    failed = true;
    message = err.message || "未能确认取消结果，请检查当前状态。";
  } finally {
    cooldownCancelling = false;
    if (taskSync) await taskSync;
    await syncTask();
    $("#run-msg").textContent = message;
    $("#run-msg").className = "form-msg " + (failed ? "warn" : "ok");
  }
});

function showSnapshot(snap, restoreLogs = false) {
  reviewBilibili = snap;
  ++ytStateVersion;
  ++xeStateVersion;
  const foreign = ["douyin", "youtube", "xiaoetong"].includes(snap.platform);
  if (foreign) snap = { ...snap, counts: {}, failed_items: [], stage: "", current_video: "", logs: [], message: "", browser_list: null, browser_collecting: false };
  clearTimeout(taskRetryTimer);
  taskRetryTimer = null;
  taskStateKnown = true;
  loadErrors.delete("task");
  renderConnection();
  browserCollecting = !!snap.browser_collecting;
  if (!foreign && (browserCollecting || (!recordViewPinned && !selectedTaskRecord) || snap.browser_list?.record_id === selectedTaskRecord?.id && !!selectedTaskRecord)) {
    browserList = snap.browser_list || selectedTaskRecord?.browser_list || null;
  }
  const newRun = taskRunId !== snap.run_id;
  taskRunId = snap.run_id || "";
  taskCursor = snap.last_event_id || 0;
  activeSeasonTotal = snap.running ? snap.whole_season_total || 0 : 0;
  setTaskStatus(snap.status);
  executingPlatform = snap.running ? snap.running_platform || snap.platform || "bilibili" : null;
  $("#global-task").hidden = !executingPlatform;
  $("#btn-view-running-task").disabled = false;
  $("#global-task-summary").textContent = executingPlatform
    ? `${platformName({ platform: executingPlatform })}任务 · ${snap.status === "stopping" ? "停止中，等待当前步骤结束" : "运行中"} · 切页不影响执行`
    : "";
  const waiting = snap.stage === "wait" || snap.stage === "list_wait";
  $("#btn-stop").textContent = waiting && snap.running && !snap.checking ? "停止等待" : "停止";
  if (waiting && snap.running) {
    $("#status-text").textContent = snap.status === "stopping" ? "正在停止等待…" : snap.stage === "list_wait" ? "清单请求间隔等待中…" : "任务间隔等待中…";
  }
  if (snap.checking) {
    $("#status-text").textContent = "正在检查是否恢复…";
    $("#btn-stop").disabled = !browserCollecting || snap.status === "stopping";
  }
  const counts = snap.counts || {};
  const stages = { metadata: "读取视频信息", part: "处理分 P", subtitle: "获取字幕", download: "下载音频", transcribe: "本地转写", quality: "生成简介并校验内容", export: "保存稿件", repair: "修复缺失稿件", list: "收集本次范围的清单", list_wait: "随机等待下一次清单请求", wait: "随机等待下一视频", merge: "汇总", model: "加载模型", recheck: "检查原失败操作" };
  $("#task-progress").textContent = (snap.whole_season_total ? `整合集 ${snap.whole_season_total} 条 · ` : "")
    + `本轮成功 ${counts.success || 0} / 失败 ${counts.failed || 0} / 跳过 ${counts.skipped || 0}`
    + (snap.stage ? ` · ${stages[snap.stage] || snap.stage}` : "")
    + (snap.current_video ? ` · ${typeof snap.current_video === "string" ? snap.current_video : snap.current_video.id || snap.current_video.bvid || ""}` : "")
    + (snap.current_part ? ` · 分 P ${snap.current_part} / ${snap.part_total}${snap.part_title ? " · " + snap.part_title : ""}` : "");
  if (waiting && snap.wait_until) {
    $("#task-progress").textContent += ` · 本次等待 ${Math.ceil(snap.wait_seconds)} 秒，预计 ${new Date(snap.wait_until * 1000).toLocaleTimeString()} 开始${snap.checking ? "" : "（可立即停止）"}`;
  }
  const failures = snap.failed_items || [];
  const list = $("#task-failures");
  list.replaceChildren(...failures.map(f => {
    const part = f.current_part && !/^P\d+\/\d+：/.test(f.reason) ? ` · P${f.current_part}` : "";
    const item = el("li", "", `${f.id || f.bvid || "当前条目"}${part} · ${stages[f.stage] || f.stage || "处理"}：${f.reason} `);
    const target = /-101/.test(f.reason) ? "credentials" : /412|429|-352|-799|限流/.test(f.reason) ? "limits" : /-403|凭据|SESSDATA/.test(f.reason) ? "credentials"
      : f.stage === "download" ? "download" : f.stage === "quality" ? "quality" : "errors";
    item.appendChild(guideLink(target));
    return item;
  }));
  list.hidden = failures.length === 0;
  requestPolicy = snap.request_policy || snap.pause || {};
  if (requestPolicy.paused && !snap.running) setTaskStatus("paused");
  const cooling = requestPolicy.paused && Number(requestPolicy.retry_at) * 1000 > Date.now();
  $("#btn-retry").disabled = snap.running || cooling || failures.length === 0 && !snap.failed_count;
  $("#btn-resume").disabled = snap.running || cooling || !snap.resumable;
  $("#btn-recheck").disabled = snap.running || cooling || recheckSubmitting || !requestPolicy.paused;
  $("#btn-recheck").textContent = snap.checking || recheckSubmitting ? "正在检查…" : "检查是否恢复";
  $("#btn-cancel-cooldown").disabled = snap.running || configTesting || cooldownCancelling || !cooling;
  $("#btn-cancel-cooldown").textContent = cooldownCancelling ? "正在取消…" : "取消本地冷却";
  const status = renderBrowserStatus();
  if (browserList) {
    if (!$("#r-browser-url").value.trim()) $("#r-browser-url").value = browserList.url || "";
    if (browserCollecting || snap.stage === "browser_list") {
      $("#status-text").textContent = snap.status === "stopping" ? "正在停止页面获取…" : status;
      $("#task-progress").textContent = `已确认 ${browserList.pages || 0} 页，已获取 ${browserList.items.length} 条 BV；未启动转写，原待办保留。`;
      $("#btn-stop").textContent = "停止获取";
    }
  }
  renderBrowserResults();
  if (!snap.running && browserList?.record_id && !recordViewPinned && !selectedTaskRecord && recordAutoKey !== browserList.record_id) {
    recordAutoKey = browserList.record_id;
    refreshTaskRecords(true);
  }
  const pending = $("#task-pending");
  pending.hidden = !(snap.pending_count || snap.failed_count || snap.list_incomplete || snap.resumable);
  pending.replaceChildren(el("p", "", `已知未处理 ${snap.pending_count || 0} 项；本批仍有 ${snap.failed_count || 0} 个失败项，单独重试。`));
  if (snap.mid) pending.appendChild(el("p", "", `本批 UP 主 UID：${snap.mid}`));
  if (snap.list_incomplete) pending.appendChild(el("p", "", "UP 主清单尚未取完，未发现部分数量未知。"));
  if (snap.scope_exhausted) pending.appendChild(el("p", "", "已到本批扫描上限；继续不会扩大范围。需要更多视频时，请明确扩大上限后发起新扫描。"));
  if (snap.resumable) pending.appendChild(el("p", "", "继续将恢复本批原范围、模型和语言，使用当前保存的凭据与请求间隔。"));
  $("#request-policy").hidden = !requestPolicy.paused;
  const policy = $("#request-policy-detail");
  policy.replaceChildren();
  clearTimeout(policyTimer);
  policyTimer = null;
  if (requestPolicy.paused) {
    policy.appendChild(el("p", "", requestPolicy.reason || "B站请求已暂停"));
    policy.appendChild(guideLink("limits"));
    if (requestPolicy.operation_label) policy.appendChild(el("p", "", `失败位置：${requestPolicy.operation_label}`));
    const date = new Date(Number(requestPolicy.retry_at) * 1000);
    policy.appendChild(el("p", "", snap.running ? snap.checking
      ? "正在检查原失败操作；只检查这一步，不会自动续跑旧批次。"
      : "正在检查原失败操作；通过后继续本批，失败则保持暂停。"
      : cooling ? `最早可检查：${date.toLocaleString()}。等待期间不会发起平台请求。`
      : "等待已结束，可以手动检查，但不代表平台已恢复。点击下方“检查是否恢复”，通过后可启动新任务或继续本批；不会自动恢复。"));
    if (!snap.running) policy.appendChild(el("p", "", "未指定等待时间时默认冷却 5 分钟。可取消本地倒计时后手动检查；取消不代表平台已恢复，过早检查仍可能再次被拦截。已有稿件和待办保留。"));
    if (cooling && !snap.running) policyTimer = setTimeout(() => showSnapshot(snap), Math.min(2147483647, date.getTime() - Date.now() + 50));
  }
  $("#run-msg").textContent = snap.message || "";
  $("#run-msg").className = "form-msg" + (snap.message ? requestPolicy.paused ? " warn" : snap.check_succeeded ? " ok" : " err" : "");
  if (snap.stage === "browser_list" && snap.message) {
    $("#run-msg").className = "form-msg" + (browserList?.phase === "done" ? " ok" : ["paused", "stopped", "incomplete"].includes(browserList?.phase) ? " warn" : browserList?.phase === "error" ? " err" : "");
  }
  if (restoreLogs || newRun) {
    const previousScroll = $("#log-box").scrollTop;
    $("#log-box").replaceChildren();
    $("#log-box").dataset.fresh = "1";
    (snap.logs || []).forEach(appendLog);
    if (!newRun && !$("#log-follow").checked) $("#log-box").scrollTop = previousScroll;
  }
  if (snap.run_id && !snap.running && lastLibraryRun !== snap.run_id) {
    lastLibraryRun = snap.run_id;
    Promise.all([loadMeta(), refreshLibrary()]).catch((err) => {
      lastLibraryRun = "";
      $("#library-msg").textContent = err.message || "稿件库刷新失败";
    });
  }
  if (snap.run_id && !snap.running && recordRefreshRun !== snap.run_id) {
    recordRefreshRun = snap.run_id;
    refreshTaskRecords().then(async () => {
      if (!selectedTaskRecord || recordBusy) return;
      try {
        const res = await fetch("/api/task-records/" + encodeURIComponent(selectedTaskRecord.id));
        if (res.ok) {
          selectedTaskRecord = await res.json();
          showRecordSummary();
          renderBrowserResults();
        }
      } catch (err) { recordMessage("未能刷新批次进度，可重新打开历史任务查看。", true); }
    });
  }
  if (foreign) {
    $("#status-text").textContent = snap.running ? `${platformName({ platform: snap.running_platform || snap.platform })}任务正在运行；B站操作等待空闲` : "B站任务空闲";
    $("#btn-stop").disabled = true;
  }
  updateDouyinControls();
  syncDouyin();
  syncYouTube();
  syncXiaoetong();
}

function guideLink(target) {
  const link = el("a", "", "查看处理方法");
  link.href = "#guide-" + target;
  link.addEventListener("click", () => { showTab("guide"); $(link.hash).focus(); });
  return link;
}

function taskStateUnavailable(message) {
  ++ytStateVersion;
  ++xeStateVersion;
  clearTimeout(policyTimer);
  policyTimer = null;
  clearTimeout(dyPolicyTimer);
  dyPolicyTimer = null;
  taskStateKnown = false;
  dyKnown = false;
  ytKnown = false;
  xeKnown = false;
  $("#xe-status").textContent = "任务状态未知，请刷新后操作";
  updateXiaoetongControls();
  $("#yt-status").textContent = "任务状态未知，请刷新后操作";
  if (executingPlatform) $("#global-task-summary").textContent = "运行任务状态暂时无法确认，请等待重新连接。";
  $("#btn-view-running-task").disabled = true;
  loadErrors.set("task", message);
  $("#status-text").textContent = "任务状态未知";
  $("#task-dot").className = "dot paused";
  for (const id of ["#btn-retry", "#btn-resume", "#btn-recheck", "#btn-cancel-cooldown", "#btn-stop"]) $(id).disabled = true;
  updateImportControls();
  renderConnection();
}

function syncTask() {
  if (taskSync) return taskSync;
  clearTimeout(taskRetryTimer);
  taskRetryTimer = null;
  es?.close();
  es = null;
  taskSync = (async () => {
    const res = await fetch("/api/tasks");
    const snap = await res.json();
    if (!res.ok) {
      const error = new Error(snap.detail || "读取任务状态失败");
      error.localState = res.status === 400 || res.status === 409;
      throw error;
    }
    $("#run-msg").textContent = "";
    showSnapshot(snap, true);
    await Promise.all([syncDouyin(), syncYouTube(), syncXiaoetong()]);
    openSSE();
  })().catch((err) => {
    taskStateUnavailable(err.localState ? err.message : "任务状态读取失败，正在重连…");
    if (err.localState) {
      $("#run-msg").textContent = err.message;
      $("#run-msg").className = "form-msg err";
      setTaskStatus("error", "本地记录需要检查");
      ["#btn-start", "#btn-whole-season", "#btn-retry", "#btn-resume", "#btn-test", "#btn-recheck", "#btn-cancel-cooldown", "#btn-browser-list", "#btn-browser-apply"].forEach((id) => { $(id).disabled = true; });
      return;
    }
    $("#run-msg").textContent = "暂时无法同步任务状态，正在重连…";
    $("#run-msg").className = "form-msg warn";
    openSSE();
    taskRetryTimer = setTimeout(syncTask, 3000);
  }).finally(() => { taskSync = null; });
  return taskSync;
}

function openSSE() {
  es?.close();
  const params = new URLSearchParams({ after: String(taskCursor), run_id: taskRunId });
  const stream = new EventSource("/api/tasks/events?" + params);
  es = stream;
  let disconnected = false;
  stream.onerror = () => {
    if (es !== stream) return;
    taskStateUnavailable("实时连接中断，正在重新确认任务状态。");
    disconnected = true;
    $("#run-msg").textContent = "实时连接中断，正在重连；当前显示可能滞后。";
    $("#run-msg").className = "form-msg warn";
  };
  stream.onopen = () => {
    if (es === stream && disconnected) syncTask();
  };
  stream.onmessage = async (e) => {
    if (es !== stream) return;
    let d;
    try { d = JSON.parse(e.data); } catch { return; }
    if (d.type === "snapshot") {
      showSnapshot(d.snapshot, true);
      if (d.truncated) appendLog("\n[提示] 更早日志已截断，已恢复保留的历史与当前状态。\n");
      return;
    }
    if (d.run_id !== taskRunId) { await syncTask(); return; }
    if (d.id <= taskCursor) return;
    taskCursor = d.id;
    if (d.type === "log" && d.platform === "douyin") {
      if (dySnapshot.run_id === d.run_id) appendDouyinLog(d.text);
      else await syncDouyin();
    }
    else if (d.type === "log" && d.platform === "youtube") {
      if (ytSnapshot.run_id === d.run_id) appendYouTubeLog(d.text);
      else await syncYouTube();
    }
    else if (d.type === "log" && d.platform === "xiaoetong") {
      if (xeSnapshot.run_id === d.run_id) appendXiaoetongLog(d.text);
      else await syncXiaoetong();
    }
    else if (d.type === "log") appendLog(d.text);
    else {
      await syncTask();
    }
  };
}

/* ================= 稿件库 ================= */

function updateImportControls() {
  $("#import-files").disabled = !taskStateKnown || taskBusy || importing;
  $("#btn-import").disabled = !taskStateKnown || taskBusy || importing || !$("#import-files").files?.length;
  updateBrowserControls();
}

$("#import-files").addEventListener("change", () => {
  $("#import-msg").textContent = "";
  $("#import-errors").replaceChildren();
  $("#import-errors").hidden = true;
  updateImportControls();
});

$("#btn-import").addEventListener("click", async () => {
  if (taskBusy || importing) return;
  const files = Array.from($("#import-files").files || []);
  const message = $("#import-msg"), errors = $("#import-errors");
  errors.replaceChildren();
  errors.hidden = true;
  message.className = "form-msg";
  importing = true;
  updateImportControls();
  let submitted = false, resultKnown = false;
  try {
    if (!files.length || files.length > 100) throw new Error("请选择 1–100 个文字稿附件。");
    if (files.reduce((total, file) => total + file.size, 0) > 10 * 1024 * 1024) throw new Error("所选附件合计超过 10 MiB，请分批导入。");
    const payload = [];
    for (const file of files) {
      if (!/\.(txt|md|markdown)$/i.test(file.name)) throw new Error(file.name + "：仅支持 TXT / Markdown 文件。");
      if (!file.size || file.size > 2 * 1024 * 1024) throw new Error(file.name + "：文件为空或超过 2 MiB。");
      message.textContent = "正在读取：" + file.name;
      let text;
      try { text = new TextDecoder("utf-8", { fatal: true }).decode(await file.arrayBuffer()); }
      catch { throw new Error(file.name + "：读取失败，请确认文件可用且编码为 UTF-8。"); }
      payload.push({ name: file.name, text });
    }
    message.textContent = "正在导入 " + files.length + " 个附件…";
    submitted = true;
    const res = await fetch("/api/library/import", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ files: payload }),
    });
    const data = await res.json();
    resultKnown = true;
    if (!res.ok) throw new Error(errorText(data.detail, "导入请求失败，请稍后重试。"));
    message.textContent = `导入 ${data.counts.imported} · 重复跳过 ${data.counts.skipped} · 失败 ${data.counts.failed}`;
    message.className = "form-msg " + (data.counts.failed ? "warn" : "ok");
    data.items.filter((item) => item.status === "failed").forEach((item) => errors.appendChild(el("li", "", item.name + "：" + item.reason)));
    errors.hidden = !errors.childElementCount;
    $("#import-files").value = "";
  } catch (err) {
    message.textContent = submitted && !resultKnown
      ? "未能确认导入结果，请重试；已入库的相同正文会自动跳过。"
      : err.message || "导入失败，请稍后重试。";
    message.className = "form-msg err";
  } finally {
    if (submitted) {
      const refreshed = await Promise.allSettled([refreshLibrary(), loadMeta()]);
      if (refreshed.some((result) => result.status === "rejected")) message.textContent += "。列表刷新未完成，请点击刷新。";
    }
    importing = false;
    updateImportControls();
  }
});

async function refreshLibrary() {
  const message = $("#library-msg");
  try {
    const res = await fetch("/api/library");
    const data = await res.json();
    if (!res.ok) throw new Error(errorText(data.detail, "读取稿件库失败"));
    articles = data.articles || [];
    renderLibrary();
    clearLoadError("稿件库");
    if (message.dataset.readError) {
      message.textContent = "";
      message.className = "form-msg";
      delete message.dataset.readError;
    }
  } catch (err) {
    message.textContent = "稿件库读取失败：" + (err.message || "连接中断") + "。已显示的稿件保留，请点击刷新重试。";
    message.className = "form-msg err";
    message.dataset.readError = "1";
    loadErrors.set("稿件库", "稿件库读取失败 · " + (err.message || "请重试"));
    renderConnection();
    throw err;
  }
}

function renderLibrary() {
  if (researchPage && researchData) renderResearch();
  const q = $("#lib-search").value.trim().toLowerCase();
  const platform = $("#lib-platform").value || "all";
  const platformArticles = articles.filter((a) => (!reviewLibraryKeys || reviewLibraryKeys.has(mediaKey(a))) &&
    (platform === "all" || (platform === "unknown" ? platformName(a) === "未知平台" : mediaPlatform(a) === platform)));
  let list = platformArticles.filter((a) =>
    !q || (a.title || "").toLowerCase().includes(q) || mediaKey(a).toLowerCase().includes(q) ||
    (a.up || "").toLowerCase().includes(q));
  if (activeUp) list = list.filter((a) => authorKey(a) === activeUp);
  const showingArticles = !!(activeUp || reviewLibraryKeys);
  updateAnalysisSources(showingArticles ? list : []);

  const dir = libAsc ? 1 : -1;
  list = [...list].sort((a, b) => {
    if (libSort === "time") return (articleTimestamp(a) - articleTimestamp(b)) * dir;
    if (libSort === "title") return collator.compare(a.title || "", b.title || "") * dir;
    return collator.compare(a.up || "", b.up || "") * dir || (articleTimestamp(a) - articleTimestamp(b)) * -1;
  });

  const groups = new Map();
  platformArticles.forEach((a) => {
    const key = authorKey(a);
    const group = groups.get(key) || { count: 0, name: a.up || "未知作者", platform: platformName(a), id: a.author_id };
    group.count++;
    group.id ||= a.author_id;
    groups.set(key, group);
  });
  const heading = $("#lib-heading");
  heading.textContent = groups.get(activeUp)?.name || "全部稿件";
  $("#lib-back").hidden = !activeUp;
  $("#lib-platform-field").hidden = showingArticles;
  $("#lib-sort-field").hidden = !showingArticles;
  const analysisPanel = $("#library-analysis");
  analysisPanel.hidden = !analysisPanelVisible();
  const groupList = $("#up-groups");
  groupList.hidden = showingArticles;
  groupList.replaceChildren();
  const matchedGroups = [...new Set(list.map(authorKey))].sort((left, right) => collator.compare(groups.get(left).name, groups.get(right).name));
  const sameNames = new Map();
  for (const group of groups.values()) {
    const identity = JSON.stringify([group.name, group.platform]);
    sameNames.set(identity, (sameNames.get(identity) || 0) + 1);
  }
  if (!showingArticles) for (const key of matchedGroups) {
    const group = groups.get(key);
    const groupButton = el("button", "collection-card");
    groupButton.type = "button";
    groupButton.dataset.author = key;
    const account = sameNames.get(JSON.stringify([group.name, group.platform])) > 1
      ? group.id ? "账号 " + group.id : "账号未确认" : "";
    groupButton.append(el("strong", "", group.name), el("span", "muted", [group.platform, account, group.count + " 篇"].filter(Boolean).join(" · ")));
    groupButton.onclick = () => {
      activeUp = key;
      $("#lib-search").value = "";
      renderLibrary();
      $("#lib-back").focus?.({ preventScroll: true });
    };
    groupList.appendChild(groupButton);
  }

  const cards = $("#cards");
  cards.replaceChildren();
  $("#lib-total").textContent = showingArticles ? `共 ${list.length} 篇` : `${matchedGroups.length} 个来源 · ${list.length} 篇`;
  if (!list.length) {
    cards.appendChild(el("div", "empty", articles.length
      ? "没有匹配的稿件，请调整搜索词、平台或作者筛选。"
      : "还没有稿件。可展开「导入文字附件」，或去转写页处理视频。"));
  }
  if (!showingArticles) return;
  list.forEach((a) => {
    const card = el("div", "card");
    if (a.analysis_eligible) addAnalysisCheckbox(card, a);
    const heading = el("h4");
    heading.appendChild(el("button", "card-title", a.title || "未命名稿件"));
    card.appendChild(heading);
    const m = el("div", "cmeta");
    m.appendChild(el("span", "", articleTime(a)));
    if (a.duration) m.appendChild(el("span", "", "时长 " + fmtDuration(a.duration)));
    if (partScope(a)) m.appendChild(el("span", a.legacy_first_part ? "hint" : "", partScope(a)));
    if (!activeUp && mediaPlatform(a) !== "grok") m.appendChild(el("span", "", platformName(a)));
    if (a.missing_files?.length) m.appendChild(el("span", "hint-err", "缺少 " + a.missing_files.join(" / ")));
    if (a.pending_export) m.appendChild(el("span", "hint-err", a.platform === "grok" ? "导入待恢复，请重新导入该附件" : "导出待恢复，请重新运行该视频"));
    else if (a.status === "pending") m.appendChild(el("span", "hint-err", a.quality?.status === "mismatch" ? "内容不匹配 · 已回未处理队列" : "待校验 · 候选稿已保留"));
    else if (a.status === "failed" || a.rerun_failed) m.appendChild(el("span", "hint-err", "上次处理失败，保留已有稿件"));
    const delBtn = el("button", "mini del", "删除");
    delBtn.title = "从稿件库删除（音频缓存会保留）";
    delBtn.onclick = (e) => {
      e.stopPropagation();
      if (delBtn.dataset.arm) {
        delBtn.textContent = "删除中…";
        doDelete(a, delBtn);
      } else {
        delBtn.dataset.arm = "1";
        delBtn.textContent = "再点确认";
        setTimeout(() => {
          if (delBtn.isConnected) { delete delBtn.dataset.arm; delBtn.textContent = "删除"; }
        }, 3000);
      }
    };
    m.appendChild(delBtn);
    card.appendChild(m);
    card.onclick = () => openReader(a);
    cards.appendChild(card);
  });
}

$("#lib-back").addEventListener("click", () => {
  const previous = activeUp;
  activeUp = null;
  $("#lib-search").value = "";
  $("#library-analysis").open = false;
  renderLibrary();
  const card = Array.from($("#up-groups").children).find(button => button.dataset.author === previous);
  (card || $("#lib-search")).focus?.();
});
$("#lib-sort").addEventListener("change", (e) => { libSort = e.target.value; renderLibrary(); });

async function doDelete(art, btn) {
  btn.disabled = true;
  try {
    const res = await fetch("/api/library/" + encodeURIComponent(mediaKey(art)), { method: "DELETE" });
    if (res.ok) {
      const message = (await res.json()).message || "已删除稿件";
      if (currentArticle && mediaKey(currentArticle) === mediaKey(art)) $("#reader").close();
      const refreshed = await Promise.allSettled([refreshLibrary(), loadMeta()]);
      const failed = refreshed.some((result) => result.status === "rejected");
      $("#library-msg").textContent = message + (failed ? "；列表或本机信息刷新未完成，请点击刷新。" : "");
      $("#library-msg").className = "form-msg " + (failed ? "warn" : "ok");
    } else {
      $("#library-msg").textContent = (await res.json()).detail || "删除失败";
      btn.textContent = "删除失败";
      setTimeout(() => {
        if (btn.isConnected) { delete btn.dataset.arm; btn.textContent = "删除"; }
      }, 2500);
    }
  } catch {
    $("#library-msg").textContent = "未能确认删除结果，请刷新列表核对后再试。";
    $("#library-msg").className = "form-msg err";
    btn.textContent = "删除失败";
    setTimeout(() => {
      if (btn.isConnected) { delete btn.dataset.arm; btn.textContent = "删除"; }
    }, 2500);
  } finally { btn.disabled = false; }
}
$("#lib-order").addEventListener("click", () => {
  libAsc = !libAsc;
  $("#lib-order").textContent = libAsc ? "升序 ↑" : "降序 ↓";
  renderLibrary();
});
$("#lib-search").addEventListener("input", renderLibrary);
$("#lib-platform").addEventListener("change", () => { activeUp = null; renderLibrary(); });
$("#lib-refresh").addEventListener("click", async () => {
  $("#lib-refresh").disabled = true;
  try {
    const results = await Promise.allSettled([loadMeta(), refreshLibrary()]);
    if (results[0].status === "rejected" && results[1].status === "fulfilled") {
      $("#library-msg").textContent = "稿件库已更新，本机信息未能刷新，请稍后重试。";
      $("#library-msg").className = "form-msg warn";
    }
  } finally { $("#lib-refresh").disabled = false; }
});

/* ================= 阅读器 ================= */

let currentArticle = null;
let currentView = "md";

function partSourceLink(bvid, page, label, seconds = null) {
  const link = el("a", "", label);
  link.href = `https://www.bilibili.com/video/${bvid}?p=${encodeURIComponent(page)}` + (seconds === null ? "" : `&t=${seconds}`);
  link.target = "_blank";
  link.rel = "noopener noreferrer";
  return link;
}

async function openReader(art, feedback = "#library-msg") {
  try {
    const res = await fetch("/api/library/" + encodeURIComponent(mediaKey(art)));
    const data = await res.json();
    if (!res.ok) throw new Error(errorText(data.detail, "读取稿件失败"));
    currentArticle = { ...art, content: data };
    if (!data[currentView]) currentView = ["md", "srt", "txt"].find((kind) => data[kind]) || "md";
    $("#reader-title").textContent = art.title || "未命名稿件";
    const metadata = [art.up || "未知作者", articleTime({ ...art, ...data }), sourceName(art), Number.isFinite(art.chars) ? `约 ${art.chars.toLocaleString()} 字` : "字数未知"];
    if (mediaPlatform(art) !== "grok") metadata.splice(1, 0, platformName(art));
    if (mediaPlatform(art) !== "grok") metadata.push(mediaKey(art));
    if (partScope(data)) metadata.push(partScope(data));
    $("#reader-meta").textContent = metadata.join(" · ");
    $("#reader-details").open = false;
    const source = /^https?:\/\//i.test(data.source_url || "") ? data.source_url : "";
    $("#reader-source").hidden = !source;
    $("#reader-source").href = source;
    const parts = $("#reader-parts");
    const entries = /^BV[0-9A-Za-z]{10}$/.test(mediaKey(art)) && data.parts?.length > 1 ? data.parts : [];
    parts.replaceChildren(...entries.map(part => {
      const item = el("li");
      item.appendChild(partSourceLink(mediaKey(art), part.page, `P${part.page} · ${part.title}`));
      return item;
    }));
    parts.hidden = !entries.length;
    renderView();
    if (!$("#reader").open) $("#reader").showModal();
    $("#reader-body").scrollTop = 0;
  } catch (err) {
    $(feedback).textContent = "稿件打开失败：" + (err.message || "连接中断") + "。请重新打开该稿件。";
    $(feedback).className = "form-msg err";
  }
}

function renderMarkdown(body, text) {
  const prose = el("div", "reader-markdown");
  let paragraph = [], code = null;
  const flush = () => {
    if (paragraph.length) prose.appendChild(el("p", "", paragraph.join("\n")));
    paragraph = [];
  };
  // 只生成文本节点；不解析内联 HTML、链接或图片。
  text.split(/\r?\n/).forEach((line) => {
    if (/^```/.test(line)) {
      flush();
      if (code === null) code = [];
      else { prose.appendChild(el("pre", "", code.join("\n"))); code = null; }
      return;
    }
    if (code !== null) { code.push(line); return; }
    const heading = line.match(/^(#{1,6})[ \t]+(.+?)(?:[ \t]+#+)?[ \t]*$/);
    const stamp = line.match(/^\*\*\[(\d{2}(?::\d{2}){1,2})\]\*\*$/);
    if (heading || stamp || !line.trim()) {
      flush();
      if (heading) prose.appendChild(el("h" + heading[1].length, "", heading[2]));
      if (stamp) prose.appendChild(el("div", "stamp", stamp[1] + "  —"));
    } else paragraph.push(line);
  });
  flush();
  if (code !== null) prose.appendChild(el("pre", "", code.join("\n")));
  body.appendChild(prose);
}

function renderSrt(body, text, parts, bvid) {
  const multiPart = parts?.length > 1 && /^BV[0-9A-Za-z]{10}$/.test(bvid);
  if (multiPart) body.appendChild(el("p", "hint", "字幕按全稿累计时间排列。点击每段的起始时间可打开原分 P 的对应位置。"));
  const pre = el("pre");
  body.appendChild(pre);
  if (!multiPart) {
    pre.textContent = text;
    return;
  }
  let cursor = 0, partIndex = 0;
  for (const match of text.matchAll(/(?:^|\r?\n\r?\n)\d+\r?\n((\d{2,}):(\d{2}):(\d{2}),(\d{3}))(?= --> )/g)) {
    const [stamp, hours, minutes, seconds, milliseconds] = match.slice(1);
    const time = Number(hours) * 3600 + Number(minutes) * 60 + Number(seconds) + Number(milliseconds) / 1000;
    while (partIndex + 1 < parts.length && parts[partIndex + 1].offset <= time) partIndex++;
    const part = parts[partIndex];
    const local = Math.max(0, Math.floor(time - part.offset + 0.000001));
    const end = match.index + match[0].length;
    pre.appendChild(el("span", "", text.slice(cursor, end - stamp.length)));
    const link = partSourceLink(bvid, part.page, stamp, local);
    link.title = `打开原视频 P${part.page} · ${fmtDuration(local) || "00:00"}`;
    pre.appendChild(link);
    cursor = end;
  }
  pre.appendChild(el("span", "", text.slice(cursor)));
}

function renderView() {
  const body = $("#reader-body");
  body.replaceChildren();
  const content = currentArticle.content || {};
  if (mediaPlatform(currentArticle) !== "grok") {
    const review = el("section", "article-review");
    const status = content.quality?.status;
    const labels = { match: "标题与简介基本一致", mismatch: "内容不匹配，已回未处理队列", uncertain: "无法确定，待重新校验", error: "校验服务未完成，待重试" };
    const details = el("details");
    details.appendChild(el("summary", status === "match" ? "hint-ok" : status ? "hint-err" : "hint", "简介与内容校验 · " + (labels[status] || "未进行内容校验")));
    if (content.summary) details.appendChild(el("p", "", content.summary));
    if (content.quality?.reason) details.appendChild(el("p", "hint", content.quality.reason));
    if (content.publication_path) details.appendChild(el("p", "hint", "成品目录内路径：" + content.publication_path));
    if (content.summary || content.quality?.reason || content.publication_path) review.appendChild(details);
    else review.appendChild(el("p", status === "match" ? "hint-ok" : status ? "hint-err" : "hint", "简介与内容校验 · " + (labels[status] || "未进行内容校验")));
    if (content.rerun_failed) review.appendChild(el("p", "hint-err", "最近一次重跑未完成，当前显示保留稿件。请在对应转写页查看本次原因。"));
    body.appendChild(review);
  }
  $$(".view-switch .mini").forEach((b) => {
    b.classList.toggle("active", b.dataset.view === currentView);
    b.hidden = b.dataset.view === "srt" && !content.srt;
  });
  if (currentView === "srt") {
    renderSrt(body, content.srt || "（无 SRT 文件）", content.parts, mediaKey(currentArticle));
    return;
  }
  if (currentView === "txt") {
    body.appendChild(el("pre", "", content.txt || "（无纯文本文件）"));
    return;
  }
  renderMarkdown(body, content.md || "（无文稿文件）");
}

$$(".view-switch .mini").forEach((b) => b.addEventListener("click", () => {
  currentView = b.dataset.view;
  renderView();
}));

$("#reader-close").addEventListener("click", () => { $("#reader").close(); });
$("#reader").addEventListener("click", (e) => {
  if (e.target === $("#reader")) $("#reader").close();
});

/* ================= 启动 ================= */
async function loadWorkbench(first = false) {
  if (loadingWorkbench) return;
  loadingWorkbench = true;
  renderConnection();
  const reads = [["配置", loadConfig], ["本机信息", loadMeta], ["稿件库", refreshLibrary]];
  const pending = reads.filter(([key]) => first || loadErrors.has(key)).map(async ([key, read]) => {
    try { await read(); loadErrors.delete(key); }
    catch (err) { loadErrors.set(key, key + "读取失败 · " + (err.message || "请重试")); }
  });
  pending.push((async () => {
    if (!taskStateKnown) await syncTask();
    if (first || loadErrors.has("history")) await refreshTaskRecords();
    if (first || loadErrors.has("xiaoetong-history")) await refreshXiaoetongRecords();
    if (first || loadErrors.has("xiaoetong-collections")) await refreshXiaoetongCollections();
    if (first || loadErrors.has("xiaoetong-queues")) await refreshXiaoetongQueues();
    if (first || loadErrors.has("xiaoetong-browsers")) await refreshXiaoetongBrowsers();
    if (first || loadErrors.has("youtube-history")) await refreshYouTubeRecords();
    if (first || loadErrors.has("youtube-collections")) await refreshYouTubeCollections();
    if (first || loadErrors.has("youtube-queues")) await refreshYouTubeQueues();
    if (first || loadErrors.has("douyin-history")) await refreshDouyinRecords();
    if (first || loadErrors.has("douyin-collections")) await refreshDouyinCollections();
  })());
  try { await Promise.all(pending); }
  finally {
    loadingWorkbench = false;
    showRecordSummary();
    updateBrowserControls();
    renderConnection();
  }
}
$("#btn-reload-state").addEventListener("click", () => loadWorkbench());
initYouTube();
initXiaoetong();
initAnalysis();
initResearch();
initReview();
$("#config-form").inert = true;
selectRunPlatform("bilibili");
loadWorkbench(true);
