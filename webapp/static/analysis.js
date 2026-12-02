/* 稿件库中的文稿分析。由 app.js 初始化，沿用稿件库与阅读器的文本渲染。 */
"use strict";

const analysisModes = ["cleanup", "methodology", "knowledge"];
const analysisKinds = { cleanup: "整理稿", methodology: "方法论", knowledge: "知识体系", summary: "历史视频总结" };
const analysisSelection = new Set();
let visibleAnalysisKeys = [], analysisKind = "", analysisJob = null;
let analysisKnown = false, analysisPolling = false, analysisStarting = false, analysisTimer = null;
let resumableJobs = [];
let classificationFocusSupported = false;
let checkpointSupported = false, cleanupSupported = false, cleanReviewSupported = false;
let enhancing = false, previousPrompt = "";
let analysisResults = [], selectedResult = null, resultRequest = 0;
let analysisListRequest = 0, skillFiles = null;
const distillationKinds = ["methodology", "knowledge"];
const distillStages = {
  topic_reconcile_repair: "补判尚无唯一归属的分类",
  topic_classification: "逐篇整稿分类", topic_classify_whole: "逐篇整稿分类", topic_reconcile: "跨稿归并主题",
  topic_distill: "按主题提炼方法", topic_distillation: "按主题提炼方法", topic_synthesize_evidence: "分批归纳主题依据",
  topic_verify_method: "核对方法与出处", topic_outputs: "整理并保存成果",
  method_graph: "构建方法论星空图", method_graph_domains: "识别主题领域",
  method_graph_domain_merge: "归并主题领域", method_graph_methods: "识别共享方法",
  method_graph_method_pairs: "核对跨主题候选方法",
};
const analysisStatuses = { running: "运行中", done: "已完成", failed: "失败", partial: "部分完成", interrupted: "已中断" };
let distillTaskKind = "methodology", distillTasks = [], distillBefore = null;
let distillTaskRequest = 0, distillLoading = false, distillLoaded = false, distillView = "";
let distillDetailRequest = 0, distillDetail = null, distillDetailId = "";

async function analysisRequest(path, payload) {
  const options = payload === undefined ? {} : {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload),
  };
  const response = await fetch("/api/analysis/" + path, options);
  if (response.status === 404 && /^results\/[^/]+\/topics$/.test(path)) return null;
  if (path === "job" && response.status === 404) {
    throw new Error("当前工作台服务没有文稿分析接口。请重启本项目的工作台，再刷新页面。");
  }
  const data = await response.json();
  if (!response.ok) throw new Error(errorText(data.detail, "文稿分析请求失败"));
  return data;
}

function analysisMessage(selector, text, level = "") {
  const node = $(selector);
  node.textContent = text;
  node.className = ("form-msg " + level).trim();
}

function updateAnalysisSources(list) {
  const eligible = articles.filter(a => a.analysis_eligible);
  const keys = new Set(eligible.map(mediaKey));
  for (const key of analysisSelection) if (!keys.has(key)) analysisSelection.delete(key);
  visibleAnalysisKeys = list.filter(a => a.analysis_eligible).map(mediaKey);

  const groups = new Map();
  for (const a of eligible) {
    if (!a.analysis_author) continue;
    const group = groups.get(a.analysis_author) || { name: (a.up || "未知作者") + " · " + platformName(a), count: 0 };
    if (a.author_id) group.id = a.author_id;
    group.count++;
    groups.set(a.analysis_author, group);
  }
  const select = $("#analysis-author"), previous = select.value;
  const options = [el("option", "", groups.size ? "请选择博主" : "没有可用的博主")];
  options[0].value = "";
  for (const [key, group] of [...groups].sort((a, b) => collator.compare(a[1].name, b[1].name))) {
    const option = el("option", "", [group.name, group.id && "账号 " + group.id, group.count + " 篇"].filter(Boolean).join(" · "));
    option.value = key;
    options.push(option);
  }
  select.replaceChildren(...options);
  select.value = groups.has(previous) ? previous : "";
  updateAnalysisControls();
}

function addAnalysisCheckbox(card, article) {
  const key = mediaKey(article), label = el("label", "card-select");
  const input = el("input");
  input.type = "checkbox";
  input.checked = analysisSelection.has(key);
  input.setAttribute("aria-label", "选择文稿：" + (article.title || key));
  label.title = "选择此稿进行分析";
  label.appendChild(input);
  label.onclick = e => e.stopPropagation();
  input.onchange = () => {
    if (input.checked) analysisSelection.add(key);
    else analysisSelection.delete(key);
    card.classList.toggle("selected", input.checked);
    updateAnalysisControls();
  };
  card.classList.add("analysis-card");
  card.classList.toggle("selected", input.checked);
  card.appendChild(label);
}

function byAnalysisAuthor() {
  return analysisKind !== "cleanup" && $("#analysis-scope").value === "author";
}

function byAnalysisResearch() {
  return distillationKinds.includes(analysisKind) && $("#analysis-scope").value === "research";
}

function optionalMethodTopic() {
  return classificationFocusSupported && analysisKind === "methodology"
    && ["author", "selected"].includes($("#analysis-scope").value);
}

function analysisPanelVisible() {
  if (researchPage) return !!researchCard && byAnalysisResearch();
  return activeUp || reviewLibraryKeys || hasCleanupWork();
}

function analysisModel(kind) {
  const role = kind === "cleanup" ? "quality" : "distill";
  const label = configNames[role];
  const missing = [["api_base", "API 基础地址"], ["model", "模型名称"], ["api_key_set", "API Key"]]
    .filter(([key]) => !savedConfig[role + "_" + key]).map(([, name]) => name);
  return { ready: configReady && !missing.length, hint: !configReady ? "正在读取模型配置。"
    : missing.length ? `请在「设置 → 公用配置 → 模型配置 → ${label}」补全并保存${missing.join("、")}。`
    : `使用${label}「${savedConfig[role + "_model"]}」。本次所需的内容会发送到该接口。` };
}

function hasCleanupWork() {
  return (analysisJob?.kind === "cleanup" && analysisJob.status === "running") || resumableJobs.some(job => job.kind === "cleanup");
}

function updateAnalysisControls() {
  if ($("#analysis-artifact-dir-field")) $("#analysis-artifact-dir-field").hidden = !distillationKinds.includes(analysisKind);
  const cleanup = analysisKind === "cleanup", knowledge = analysisKind === "knowledge", research = byAnalysisResearch();
  const scope = researchScope();
  const model = analysisModel(analysisKind), applyModel = analysisModel("methodology");
  const resume = resumableJobs.find(item => item.id === $("#analysis-resume-job").value);
  const running = analysisJob?.status === "running";
  $("#analysis-resume").disabled = !resume || !analysisModel(resume.kind).ready || running || analysisStarting || analysisPolling || !analysisKnown || !cleanupSupported;
  const versionHint = $("#analysis-version-hint");
  versionHint.hidden = !analysisKnown || (cleanupSupported && cleanReviewSupported);
  versionHint.textContent = cleanupSupported
    ? "当前后台的蒸馏仍按原稿逐字核对。重启工作台并刷新页面后，才会按整理稿段落核对含义。"
    : "当前后台尚不支持文稿整理。重启工作台并刷新页面后，即可整理文稿或使用整理稿蒸馏。";
  const canStop = checkpointSupported && running && analysisJob.kind === "cleanup" && !analysisJob.settling;
  $("#analysis-stop").hidden = !canStop;
  $("#analysis-stop").disabled = !canStop || analysisJob?.stopping || analysisStarting;
  for (const [id, current] of [["#analysis-model-hint", model], ["#analysis-apply-model-hint", applyModel]]) {
    const hint = $(id);
    if (hint.textContent !== current.hint) hint.textContent = current.hint;
    hint.classList.toggle("hint-err", configReady && !current.ready);
  }
  const question = $("#analysis-question");
  $("#analysis-ask").disabled = !applyModel.ready || question.readOnly || !question.value.trim();
  const elsewhere = analysisSelection.size - visibleAnalysisKeys.filter(key => analysisSelection.has(key)).length;
  $("#analysis-count").textContent = "已选 " + analysisSelection.size + " 篇" + (elsewhere ? "（其中 " + elsewhere + " 篇在当前筛选外）" : "");
  $("#analysis-select-visible").disabled = visibleAnalysisKeys.every(key => analysisSelection.has(key));
  $("#analysis-clear").disabled = !analysisSelection.size;
  $("#analysis-form").hidden = !analysisKind;
  for (const kind of analysisModes) {
    const button = $("#analysis-" + kind);
    button.setAttribute("aria-expanded", String(analysisKind === kind));
    button.classList.toggle("active", analysisKind === kind);
  }
  $("#analysis-cleanup-fields").hidden = !cleanup;
  $("#analysis-scope-field").hidden = cleanup || researchPage;
  $("#analysis-modes").hidden = researchPage;
  $("#analysis-small-field").hidden = !knowledge;
  $("#analysis-author-field").hidden = !byAnalysisAuthor();
  const optionalTopic = optionalMethodTopic();
  $("#analysis-cleanup-focus-field").hidden = !cleanup || !classificationFocusSupported;
  $("#analysis-method-focus-field").hidden = !optionalTopic;
  $("#analysis-method-topic-field").hidden = !optionalTopic;
  $("#analysis-topic-field").hidden = cleanup || optionalTopic;
  $("#analysis-selection").hidden = research;
  $("#analysis-topic-label").textContent = knowledge ? "知识主题" : "分析领域";
  $("#analysis-instructions").textContent = cleanup ? "勾选文稿后，逐篇去掉口播噪声、合并机械重复、按完整意思分段。每篇整理稿单独保存，并标出对应的原稿位置。有主题整理总览时，可在蒸馏成果中下载逐篇时间线整理字幕和主题关联文稿。"
    : research ? "研究范围：" + ([researchData?.people.find(row => row.id === scope.person_id)?.name,
      researchData?.domains.find(row => row.id === scope.domain_id)?.name].filter(Boolean).join(" × ") || "请在稿件库选择人物或领域。")
    : (knowledge ? "从所选范围提取概念卡，按主题合并为知识地图。" : "从同一博主的文稿提取分析步骤、判断依据和适用边界。")
      + (cleanReviewSupported ? "缺少时会自动整理，并按整理稿段落的含义核对结论。依据不足的条目会标明原因。" : "");
  const prompt = $("#analysis-prompt").value.trim();
  const selectedAuthors = new Set(analysisKind === "methodology" && !byAnalysisAuthor()
    ? articles.filter(a => analysisSelection.has(mediaKey(a))).map(a => a.analysis_author || "") : []);
  const validMethodSelection = selectedAuthors.size === 1 && !selectedAuthors.has("");
  const scopeReady = research ? !!researchData && !!(scope.person_id || scope.domain_id) : byAnalysisAuthor() ? !!$("#analysis-author").value
    : !!analysisSelection.size && (analysisKind !== "methodology" || validMethodSelection);
  if (analysisKind === "methodology" && !research && !byAnalysisAuthor() && analysisSelection.size && !validMethodSelection) {
    $("#analysis-instructions").textContent += " 所选稿件须来自同一个可识别的博主。";
  }
  $("#analysis-run").disabled = !model.ready || !analysisKnown || !cleanupSupported || analysisStarting || analysisPolling || running || enhancing
    || !scopeReady || (!cleanup && !optionalTopic && !$("#analysis-topic").value.trim());
  $("#analysis-run").textContent = analysisStarting ? "正在提交…" : cleanup ? "逐篇整理文稿" : "开始蒸馏";
  $("#analysis-enhance").disabled = !analysisModel("cleanup").ready || !analysisKnown || !cleanupSupported || enhancing || !prompt;
  $("#analysis-enhance").textContent = enhancing ? "正在增强…" : "增强提示词";
  $("#analysis-restore").hidden = !previousPrompt;
  $("#analysis-restore").disabled = enhancing;
  if (!$("#tab-distill-tasks").hidden) renderDistillTasks();
}

function selectAnalysisMode(kind) {
  analysisKind = analysisKind === kind ? "" : kind;
  if (analysisKind && activeUp) {
    const article = articles.find(a => a.analysis_eligible && a.analysis_author && authorKey(a) === activeUp);
    if (article) $("#analysis-author").value = article.analysis_author;
  }
  analysisMessage("#analysis-feedback", "");
  updateAnalysisControls();
  if (analysisKind && !analysisKnown) syncAnalysisJob();
}

async function enhanceAnalysisPrompt() {
  const field = $("#analysis-prompt"), original = field.value;
  if ($("#analysis-enhance").disabled) return;
  enhancing = field.readOnly = true;
  updateAnalysisControls();
  try {
    const { prompt } = await analysisRequest("enhance", { prompt: original.trim() });
    previousPrompt = original;
    field.value = prompt;
    analysisMessage("#analysis-feedback", "整理要求已增强，可编辑后再整理文稿。", "ok");
  } catch (err) { analysisMessage("#analysis-feedback", err.message, "err"); }
  finally { enhancing = field.readOnly = false; updateAnalysisControls(); }
}

function renderAnalysisJob(job) {
  const previous = analysisJob;
  const newResults = job?.result_ids?.join(",") && job.result_ids.join(",") !== previous?.result_ids?.join(",");
  analysisJob = job;
  if (distillDetail && distillDetail.id === job?.id && $("#distill-detail-dialog").open) {
    distillDetail = { ...distillDetail, ...job, result_id: job.result_ids ? job.result_ids[0] : distillDetail.result_id };
    renderDistillDetail();
  }
  if (previous?.status === "running" && job?.status !== "running" && previous.kind === distillTaskKind && !$("#tab-distill-tasks").hidden) {
    loadDistillTasks();
  }
  job = job?.kind === "cleanup" ? job : null;
  const progress = job && Number.isInteger(job.segments) ? `已处理 ${job.segments} 段，复用 ${job.reused || 0} 个检查点` : "";
  const message = job ? [analysisKinds[job.kind], job.settling ? "正在收尾" : analysisStatuses[job.status], job.completed + " / " + job.total + " 篇",
    job.status === "running" && distillStages[job.stage], progress, job.focus && "关注重点 " + job.focus,
    job.stopping ? "将在当前模型步骤结束后暂停" : job.message].filter(Boolean).join(" · ") : "";
  analysisMessage("#analysis-job", message, job?.needs_review ? "warn" : { failed: "err", partial: "warn", interrupted: "warn", done: "ok" }[job?.status]);
  const errors = job?.errors || [];
  $("#analysis-errors").hidden = !errors.length;
  $("#analysis-errors").replaceChildren(...errors.map(error => el("li", "", [error.key, error.message].filter(Boolean).join(" · "))));
  $("#library-analysis").hidden = !analysisPanelVisible();
  updateAnalysisControls();
  if (newResults && !$("#tab-distillation").hidden) showAnalysisResults();
}

async function syncAnalysisJob() {
  if (analysisPolling || analysisStarting) return;
  clearTimeout(analysisTimer);
  analysisPolling = true;
  updateAnalysisControls();
  try {
    const data = await analysisRequest("job");
    checkpointSupported = Array.isArray(data.resumable);
    cleanupSupported = data.supports_cleanup === true;
    classificationFocusSupported = data.supports_classification_focus === true;
    cleanReviewSupported = data.evidence_protocol === "clean-paragraphs-v1";
    const { job, resumable = [] } = data;
    resumableJobs = resumable;
    const select = $("#analysis-resume-job"), previous = select.value;
    const cleanups = resumable.filter(item => item.kind === "cleanup");
    select.replaceChildren(...cleanups.map(item => {
      const option = el("option", "", [analysisKinds[item.kind], item.title, item.completed + "/" + item.total + " 篇", item.id.slice(0, 8)].join(" · "));
      option.value = item.id;
      return option;
    }));
    select.value = cleanups.some(item => item.id === previous) ? previous : cleanups[0]?.id || "";
    $("#analysis-resume-block").hidden = !cleanups.length;
    analysisKnown = true;
    renderAnalysisJob(job);
  } catch (err) {
    analysisKnown = false;
    analysisMessage("#analysis-job", "分析状态读取失败 · " + err.message + " ", "warn");
    const retry = el("button", "mini", "重试读取");
    retry.onclick = syncAnalysisJob;
    $("#analysis-job").appendChild(retry);
    if (!$("#tab-distill-tasks").hidden) analysisMessage("#distill-job-message", "任务状态读取失败 · " + err.message, "err");
  } finally {
    analysisPolling = false;
    updateAnalysisControls();
    if (analysisJob?.status === "running") analysisTimer = setTimeout(syncAnalysisJob, 2000);
  }
}

async function startAnalysis(event) {
  event.preventDefault();
  if ($("#analysis-run").disabled) return;
  const payload = { kind: analysisKind };
  if (distillationKinds.includes(analysisKind)) payload.artifact_dir = $("#analysis-artifact-dir")?.value.trim() || undefined;
  if (byAnalysisResearch()) payload.research = researchScope();
  else if (byAnalysisAuthor()) payload.author = $("#analysis-author").value;
  else payload.keys = [...analysisSelection];
  if (analysisKind === "cleanup") {
    payload.prompt = $("#analysis-prompt").value.trim();
    if (classificationFocusSupported) payload.focus = $("#analysis-cleanup-focus").value.trim() || undefined;
  } else if (optionalMethodTopic()) {
    payload.topic = $("#analysis-method-topic").value.trim() || undefined;
    payload.focus = $("#analysis-method-focus").value.trim() || undefined;
  } else payload.topic = $("#analysis-topic").value.trim();
  if (analysisKind === "knowledge") payload.small_batches = $("#analysis-small").checked;
  const job = await submitAnalysisRequest("jobs", payload, true);
  if (job && distillationKinds.includes(payload.kind) && !$("#tab-library").hidden) {
    distillTaskKind = payload.kind;
    $("#tab-button-distill-tasks").focus();
    await showTab("distill-tasks");
  }
}

async function submitAnalysisRequest(path, payload, startsJob, feedback = "#analysis-feedback") {
  analysisStarting = true;
  updateAnalysisControls();
  analysisMessage(feedback, "");
  try {
    const result = await analysisRequest(path, payload);
    if (startsJob) renderAnalysisJob(result);
    return result;
  } catch (err) {
    analysisMessage(feedback, "提交结果请以任务状态为准 · " + err.message, "err");
  } finally {
    analysisStarting = false;
    await syncAnalysisJob();
  }
}

function showDistillTasks() {
  analysisMessage("#distill-job-message", "");
  return Promise.all([syncAnalysisJob(), loadDistillTasks()]);
}

async function loadDistillTasks(before = null) {
  const request = ++distillTaskRequest;
  distillLoading = true;
  analysisMessage("#distill-jobs-message", before ? "正在读取更多任务…" : "正在读取任务…");
  renderDistillTasks();
  try {
    const suffix = before === null ? "" : "&before=" + before;
    const page = await analysisRequest("jobs?kind=" + distillTaskKind + suffix);
    if (request !== distillTaskRequest) return;
    distillTasks = before === null ? page.jobs : [...distillTasks, ...page.jobs];
    distillBefore = page.next_before;
    distillLoaded = true;
    analysisMessage("#distill-jobs-message", "");
  } catch (err) {
    if (request === distillTaskRequest) analysisMessage("#distill-jobs-message", "任务读取失败 · " + err.message, "err");
  } finally {
    if (request === distillTaskRequest) {
      distillLoading = false;
      renderDistillTasks();
    }
  }
}

function selectDistillTasks(kind) {
  if (kind !== distillTaskKind) {
    distillTaskKind = kind;
    distillTasks = [];
    distillBefore = null;
    distillLoaded = false;
  }
  analysisMessage("#distill-job-message", "");
  return loadDistillTasks();
}

function distillStatus(task) {
  return task.settling ? "正在收尾" : task.stopping ? "正在暂停" : analysisStatuses[task.status] || "未知";
}

function openDistillResult(id) {
  $("#tab-button-distillation").focus();
  showTab("distillation");
  return loadAnalysisResult(id);
}

function renderDistillDetail() {
  const job = distillDetail;
  const deleteButton = $("#distill-delete"), download = $("#distill-artifact");
  if (deleteButton) deleteButton.hidden = job.status === "running";
  if (download) {
    download.hidden = !job.artifact_url;
    if (job.artifact_url) download.href = job.artifact_url;
  }
  $("#distill-detail-research").textContent = researchScopeText(job.research);
  const progress = $("#distill-detail-progress");
  const stats = [analysisKinds[job.kind] + "蒸馏", distillStatus(job), job.completed + " / " + job.total + " 篇"];
  if (job.status === "running" && distillStages[job.stage]) stats.push(distillStages[job.stage]);
  if (job.focus) stats.push("关注重点 " + job.focus);
  if (job.segments) stats.push("已处理 " + job.segments + " 段");
  if (job.reused) stats.push("复用 " + job.reused + " 个检查点");
  const errors = job.errors || [];
  const message = errors.some(error => error.message === job.message) ? "" : job.message || "";
  const overview = $("#distill-detail-overview"), note = $("#distill-detail-note");
  if (overview.textContent !== stats.join(" · ")) overview.textContent = stats.join(" · ");
  if (note.textContent !== message) note.textContent = message;
  progress.max = job.total || 1;
  if (job.status === "running" && job.completed >= job.total && distillStages[job.stage]) {
    progress.removeAttribute("value");
  } else progress.value = job.completed;
  $("#distill-detail-result").hidden = !job.result_id;
  $("#distill-detail-errors").hidden = !errors.length;
  $("#distill-detail-error-list").replaceChildren(...errors.map(error => {
    const source = job.sources.find(item => item.id === error.key);
    return el("li", "", [source?.title || error.key, error.message].filter(Boolean).join(" · "));
  }));
}

async function openDistillDetail(task) {
  const request = ++distillDetailRequest, dialog = $("#distill-detail-dialog");
  distillDetail = null;
  if ($("#distill-delete")) $("#distill-delete").hidden = true;
  if ($("#distill-artifact")) $("#distill-artifact").hidden = true;
  distillDetailId = task.id;
  $("#distill-detail-title").textContent = task.title;
  $("#distill-detail-content").hidden = true;
  $("#distill-detail-retry").hidden = true;
  $("#distill-detail-retry").onclick = () => openDistillDetail(task);
  analysisMessage("#distill-detail-feedback", "正在读取任务详情…");
  if (!dialog.open) dialog.showModal();
  try {
    const job = await analysisRequest("jobs/" + encodeURIComponent(task.id));
    if (request !== distillDetailRequest || !dialog.open) return;
    if (job.id !== task.id) throw new Error("服务返回了另一项任务");
    distillDetail = job;
    $("#distill-detail-title").textContent = job.title;
    $("#distill-detail-scope").textContent = (job.scope === "author" ? "同一博主的全部已转写稿件" : "提交时选中的稿件")
      + " · " + job.sources.length + " 篇";
    $("#distill-detail-sources").replaceChildren(...job.sources.map(source =>
      el("li", "", [source.title || source.id, source.up].filter(Boolean).join(" · "))));
    renderDistillDetail();
    $("#distill-detail-content").hidden = false;
    analysisMessage("#distill-detail-feedback", "");
  } catch (err) {
    if (request === distillDetailRequest && dialog.open) {
      analysisMessage("#distill-detail-feedback", "任务详情读取失败 · " + err.message, "err");
      $("#distill-detail-retry").hidden = false;
    }
  }
}

function renderDistillTasks() {
  for (const kind of distillationKinds) {
    $("#distill-jobs-" + kind).setAttribute("aria-pressed", String(kind === distillTaskKind));
    $("#distill-running-" + kind).hidden = analysisJob?.kind !== kind || analysisJob.status !== "running";
  }
  const latest = analysisJob?.kind === distillTaskKind ? analysisJob : null;
  const rows = distillTasks.filter(task => task.kind === distillTaskKind);
  if (latest) {
    const index = rows.findIndex(task => task.id === latest.id);
    const task = { ...rows[index], ...latest, result_id: latest.result_ids ? latest.result_ids[0] : rows[index]?.result_id };
    if (index >= 0) rows.splice(index, 1);
    rows.splice(index < 0 || task.status === "running" ? 0 : index, 0, task);
  }
  const running = analysisJob?.status === "running";
  const locked = !analysisKnown || analysisStarting || analysisPolling;
  const model = analysisModel(distillTaskKind);
  const controls = rows.map(task => ({
    pause: checkpointSupported && task.id === latest?.id && task.status === "running",
    resume: resumableJobs.some(job => job.id === task.id),
  }));
  $("#distill-jobs-table").hidden = !rows.length;
  const empty = $("#distill-jobs-empty");
  empty.hidden = !!rows.length || !distillLoaded || distillLoading;
  empty.textContent = "暂无" + analysisKinds[distillTaskKind] + "蒸馏任务";
  $("#distill-jobs-more").hidden = !distillBefore;
  $("#distill-jobs-more").disabled = distillLoading;
  const view = JSON.stringify([rows, controls, locked, running, model.ready]);
  if (view === distillView) return;
  distillView = view;
  const previousFocus = document.activeElement?.dataset?.distillAction;
  let nextFocus;
  $("#distill-jobs-rows").replaceChildren(...rows.map((task, index) => {
    const tr = el("tr", "distill-job-row"), title = el("th");
    title.scope = "row";
    tr.dataset.jobId = task.id;
    const open = el("button", "distill-job-title", task.title);
    open.type = "button";
    open.setAttribute("aria-haspopup", "dialog");
    open.dataset.distillAction = task.id + ":detail";
    if (open.dataset.distillAction === previousFocus) nextFocus = open;
    open.onclick = () => openDistillDetail(task);
    tr.onclick = event => {
      if (!event.target.closest("button")) return openDistillDetail(task);
    };
    title.appendChild(open);
    if (task.message && task.status !== "done") title.appendChild(el("span", "distill-job-note", task.message));
    const timestamp = task.updated_at ? new Date(task.updated_at * 1000).toLocaleString("zh-CN", { hour12: false }) : "—";
    const status = distillStatus(task);
    const progress = el("td", "review-progress", `${task.completed} / ${task.total} 篇`);
    const bar = el("progress");
    bar.max = task.total || 1;
    bar.value = task.completed;
    bar.setAttribute("aria-label", task.title + "的文稿进度");
    progress.appendChild(bar);
    const actions = el("div", "distill-job-actions");
    function action(key, label, handler, disabled = false) {
      const button = el("button", "mini review-open", label);
      button.type = "button";
      button.onclick = handler;
      button.disabled = disabled;
      button.dataset.distillAction = task.id + ":" + key;
      if (button.dataset.distillAction === previousFocus && !disabled) nextFocus = button;
      actions.appendChild(button);
      return button;
    }
    if (controls[index].pause) {
      action("stop", task.stopping ? "暂停中" : "暂停", () => submitAnalysisRequest(
        "jobs/" + encodeURIComponent(task.id) + "/stop", {}, false, "#distill-job-message"),
      locked || task.stopping || task.settling);
    }
    if (controls[index].resume) {
      const button = action("resume", "继续", () => submitAnalysisRequest(
        "jobs/" + encodeURIComponent(task.id) + "/resume", {}, true, "#distill-job-message"),
      locked || running || !model.ready);
      if (!model.ready) button.title = model.hint;
    }
    if (task.result_id) action("result", "查看成果", () => openDistillResult(task.result_id));
    const actionCell = el("td");
    actionCell.appendChild(actions);
    tr.append(title, el("td", "muted", timestamp), el("td", task.status === "failed" ? "review-alert" : "", status),
      progress, actionCell);
    return tr;
  }));
  if (previousFocus) (nextFocus || $("#distill-jobs-" + distillTaskKind)).focus();
}

function resultLabel(result) {
  const date = new Date(result.created_at * 1000).toLocaleString("zh-CN", { hour12: false });
  const context = new Set([result.sources?.[0]?.up, result.topic]);
  const title = " · " + result.title + " · ";
  const extra = [...context].filter(value => value && !title.includes(" · " + value + " · "));
  return [analysisKinds[result.kind], result.title, ...extra, date].filter(Boolean).join(" · ");
}

async function showAnalysisResults() {
  const request = ++analysisListRequest;
  analysisMessage("#distill-list-msg", "正在读取结果…");
  try {
    const { results } = await analysisRequest("results");
    if (request !== analysisListRequest) return;
    analysisResults = results;
    filterAnalysisResults();
  } catch (err) {
    if (request === analysisListRequest) analysisMessage("#distill-list-msg", "读取结果失败 · " + err.message, "err");
  }
}

function filterAnalysisResults() {
  const filter = $("#analysis-result-kind").value;
  const hasCleanupTopics = analysisResults.some(item => item.kind === "cleanup" && item.topic_view);
  const kinds = filter ? [filter] : [...distillationKinds, ...(hasCleanupTopics ? ["cleanup"] : [])];
  const topicSelect = $("#analysis-result-topic"), current = topicSelect.value;
  const existing = analysisResults.filter(item =>
    kinds.includes(item.kind) && (filter || item.kind !== "cleanup" || item.topic_view));
  const topics = [...new Set(existing.map(item => item.topic).filter(Boolean))].sort(collator.compare);
  topicSelect.replaceChildren(...["", ...topics].map(topic => {
    const option = el("option", "", topic || "全部主题");
    option.value = topic;
    return option;
  }));
  topicSelect.value = topics.includes(current) ? current : "";
  topicSelect.hidden = !topics.length;
  analysisMessage("#distill-list-msg", "");
  const sections = $("#distill-sections");
  sections.replaceChildren();
  for (const kind of kinds) {
    const items = existing.filter(item => item.kind === kind && (!topicSelect.value || item.topic === topicSelect.value));
    const section = el("section", "distill-group");
    section.append(el("h2", "", analysisKinds[kind]));
    const cards = el("div", "collection-grid");
    for (const item of items) {
      const button = el("button", "collection-card");
      button.type = "button";
      const authors = [...new Set((item.sources || []).map(source => source.up).filter(Boolean))];
      const date = item.created_at ? new Date(item.created_at * 1000).toLocaleDateString("zh-CN") : "";
      const context = [item.topic && item.topic !== item.title && item.topic, authors.slice(0, 2).join("、"), (item.sources?.length || 0) + " 篇来源", date];
      button.append(el("strong", "", item.title), el("span", "muted", context.filter(Boolean).join(" · ")));
      button.setAttribute("aria-label", resultLabel(item));
      button.onclick = () => loadAnalysisResult(item.id);
      cards.append(button);
    }
    section.append(items.length ? cards : el("p", "empty", "暂无相关成果"));
    sections.append(section);
  }
}

function cleanupText(result) {
  const numbers = new Map((result.groups || []).map((group, i) => [`正文字符 [${group.start},${group.end})`, i + 1]));
  return result.content.replace(/^### (正文字符 \[\d+,\d+\))/gm, (heading, range) =>
    numbers.has(range) ? `### 整理稿第 ${numbers.get(range)} 段 · ${range}` : heading);
}

function cleanupDisclosure(id) {
  const details = el("details"), label = el("summary", "", "查看本次整理稿");
  const body = el("div");
  body.setAttribute("aria-live", "polite");
  details.append(label, body);
  details.ontoggle = async function load() {
    if (!details.open) return;
    details.ontoggle = null;
    body.textContent = "正在读取整理稿…";
    try {
      const result = await analysisRequest("results/" + encodeURIComponent(id));
      body.replaceChildren();
      renderMarkdown(body, cleanupText(result));
    } catch (err) {
      body.textContent = "整理稿读取失败 · " + err.message + "。收起后可重新展开重试。";
      details.ontoggle = load;
    }
  };
  return details;
}

function showSkillExport(result, available, materialOnly = false) {
  $("#analysis-skill").hidden = !available;
  if (!available) return;
  const link = $("#skill-download");
  link.textContent = result.kind === "methodology" ? "导出人物 Skill（ZIP）" : "导出知识体系 Skill（ZIP）";
  link.href = "/api/analysis/results/" + encodeURIComponent(result.id) + "/skill.zip";
  $("#skill-scope").textContent = materialOnly
    ? "本包按主题提供分析步骤和原文引证。使用时须标明材料中的观点和判断条件，博主本人反复使用的方法仍待核实。"
    : "";
}

async function loadAnalysisResult(id) {
  const request = ++resultRequest;
  if (!$("#analysis-dialog").open) $("#analysis-dialog").showModal();
  selectedResult = null;
  skillFiles = null;
  $("#analysis-skill").hidden = $("#skill-preview").hidden = true;
  $("#analysis-detail-title").textContent = "成果详情";
  $("#analysis-meta").textContent = "";
  $("#skill-build").disabled = false;
  $("#skill-build").setAttribute("aria-expanded", "false");
  $("#skill-download").removeAttribute("href");
  analysisMessage("#skill-status", "");
  $("#analysis-detail").hidden = true;
  $("#analysis-content").replaceChildren();
  $("#analysis-content").classList.add("reader-markdown");
  $("#analysis-question").value = "";
  $("#analysis-answer").replaceChildren();
  analysisMessage("#analysis-answer-msg", "");
  analysisMessage("#analysis-result-msg", id ? "正在读取…" : "当前类型还没有已保存的分析结果。");
  if (!id) return;
  try {
    const path = "results/" + encodeURIComponent(id);
    const listed = analysisResults.find(result => result.id === id);
    const topicIndex = await analysisRequest(path + "/topics");
    if (request !== resultRequest) return;
    if (topicIndex) {
      const result = { ...listed, ...topicIndex, id };
      selectedResult = result;
      $("#analysis-detail-title").textContent = result.title;
      $("#analysis-meta").textContent = [analysisKinds[result.kind], result.topic, result.focus && "关注重点 " + result.focus,
        (result.timelines || result.sources)?.length
          ? (result.timelines || result.sources).length + " 篇来源" : ""].filter(Boolean).join(" · ");
      $("#analysis-provenance").hidden = true;
      $("#analysis-research").hidden = true;
      $("#analysis-coverage").textContent = "";
      const materialOnly = result.kind === "methodology" && result.topic_view && result.applicable === false;
      showSkillExport(result, distillationKinds.includes(result.kind) && (result.applicable !== false || materialOnly), materialOnly);
      $("#analysis-apply").hidden = result.kind !== "methodology" || result.applicable === false;
      $("#analysis-question").readOnly = false;
      $("#analysis-ask").disabled = true;
      const content = $("#analysis-content");
      content.classList.remove("reader-markdown");
      if (topicIndex.view === "legacy_sections") {
        const articlesByKey = new Map(articles.map(article => [mediaKey(article), article]));
        renderLegacyResult(content, topicIndex, path, analysisRequest, {
          markdown: renderMarkdown,
          cleanup: cleanupDisclosure,
          original(source) {
            const article = articlesByKey.get(source.key);
            if (!article) return null;
            const read = el("button", "mini", "查看原稿");
            read.onclick = () => openReader(article, "#analysis-result-msg");
            return read;
          },
        });
      } else renderTopicResults(content, { ...topicIndex, kind: result.kind }, path, analysisRequest);
      $("#analysis-detail").hidden = false;
      analysisMessage("#analysis-result-msg", "");
      return;
    }
    const result = await analysisRequest(path);
    if (request !== resultRequest) return;
    $("#analysis-provenance").hidden = false;
    selectedResult = result;
    renderResearchLinks(result.links || result.research?.links);
    showSkillExport(result, distillationKinds.includes(result.kind) && result.coverage?.applicable !== false);
    $("#analysis-detail-title").textContent = result.title;
    $("#analysis-meta").textContent = [analysisKinds[result.kind], result.topic, result.focus && "关注重点 " + result.focus, (result.sources?.length || 0) + " 篇来源"].filter(Boolean).join(" · ");
    const coverage = result.coverage;
    let coverageText = "";
    if (Number.isInteger(coverage?.segments)) {
      const reviewed = Number.isInteger(coverage.rejected);
      coverageText = `已处理 ${coverage.segments} 段，其中 ${coverage.no_evidence_segments} 段未提取到证据。`
        + `共 ${coverage.evidence} 条${reviewed ? "整理稿段落依据" : "原文证据"}，正文引用 ${coverage.cited} 条，反例与限制 ${coverage.boundaries} 条。`
        + (reviewed ? `依据不足 ${coverage.rejected} 条。未引用依据 ${coverage.unreferenced} 条。`
          : `仍需核对 ${coverage.unreferenced} 条未引用证据和 ${coverage.unlinked_blocks} 个未标注来源的内容块。`);
    }
    $("#analysis-coverage").textContent = coverageText;
    const sources = $("#analysis-sources");
    sources.replaceChildren();
    if (result.prompt) sources.appendChild(el("p", "hint", "提示词：" + result.prompt));
    const notes = new Map((result.notes || []).map(note => [note.key, note]));
    const articlesByKey = new Map(articles.map(article => [mediaKey(article), article]));
    for (const source of result.sources || []) {
      const line = el("div", "analysis-source");
      line.appendChild(el("span", "", [source.up, source.title, source.key].filter(Boolean).join(" · ")));
      const article = articlesByKey.get(source.key);
      if (article) {
        const read = el("button", "mini", "查看原稿");
        read.onclick = () => openReader(article, "#analysis-result-msg");
        line.appendChild(read);
      }
      sources.appendChild(line);
      const savedNote = notes.get(source.key);
      if (savedNote) {
        const note = el("details");
        note.appendChild(el("summary", "", result.kind === "knowledge" ? "单视频概念卡" : "单视频分析笔记"));
        note.ontoggle = () => {
          if (!note.open) return;
          renderMarkdown(note, savedNote.content);
          note.ontoggle = null;
        };
        sources.appendChild(note);
        if (savedNote.cleanup_id) sources.appendChild(cleanupDisclosure(savedNote.cleanup_id));
      }
    }
    $("#analysis-provenance").open = false;
    $("#analysis-content").replaceChildren();
    renderMarkdown($("#analysis-content"), result.kind === "cleanup" ? cleanupText(result) : result.content);
    $("#analysis-apply").hidden = result.kind !== "methodology" || coverage?.applicable === false;
    if (coverage?.applicable === false) $("#analysis-coverage").textContent += " 尚无已核实的博主规则可用于问答。";
    $("#analysis-question").readOnly = false;
    $("#analysis-ask").disabled = true;
    $("#analysis-detail").hidden = false;
    analysisMessage("#analysis-result-msg", "");
  } catch (err) {
    if (request === resultRequest) analysisMessage("#analysis-result-msg", "读取结果失败 · " + err.message, "err");
  }
}

async function makeAnalysisSkill() {
  if (!selectedResult || $("#skill-build").disabled) return;
  const preview = $("#skill-preview");
  if (skillFiles) {
    preview.hidden = !preview.hidden;
    $("#skill-build").setAttribute("aria-expanded", String(!preview.hidden));
    if (!preview.hidden) $("#skill-file").focus();
    return;
  }
  const request = resultRequest, id = encodeURIComponent(selectedResult.id);
  $("#skill-build").disabled = true;
  analysisMessage("#skill-status", "正在制作…");
  try {
    const { files } = await analysisRequest("results/" + id + "/skill");
    if (request !== resultRequest) return;
    skillFiles = files;
    const select = $("#skill-file");
    select.replaceChildren(...Object.keys(files).map(path => {
      const option = el("option", "", path);
      option.value = path;
      return option;
    }));
    select.value = "SKILL.md";
    $("#skill-text").textContent = files[select.value];
    preview.hidden = false;
    $("#skill-build").setAttribute("aria-expanded", "true");
    analysisMessage("#skill-status", "");
    select.focus();
  } catch (err) {
    if (request === resultRequest) analysisMessage("#skill-status", err.message, "err");
  } finally {
    if (request === resultRequest) $("#skill-build").disabled = false;
  }
}

async function applyAnalysis(event) {
  event.preventDefault();
  if (!selectedResult || $("#analysis-ask").disabled) return;
  const request = resultRequest, question = $("#analysis-question");
  $("#analysis-ask").disabled = question.readOnly = true;
  $("#analysis-answer").replaceChildren();
  analysisMessage("#analysis-answer-msg", "正在应用方法论…");
  try {
    const { answer } = await analysisRequest("results/" + encodeURIComponent(selectedResult.id) + "/apply", { question: question.value.trim() });
    if (request !== resultRequest) return;
    renderMarkdown($("#analysis-answer"), answer);
    analysisMessage("#analysis-answer-msg", "分析完成", "ok");
  } catch (err) {
    if (request === resultRequest) analysisMessage("#analysis-answer-msg", err.message, "err");
  } finally {
    if (request === resultRequest) { question.readOnly = false; updateAnalysisControls(); }
  }
}

function initAnalysis() {
  for (const kind of analysisModes) $("#analysis-" + kind).onclick = () => selectAnalysisMode(kind);
  $("#analysis-select-visible").onclick = () => { visibleAnalysisKeys.forEach(key => analysisSelection.add(key)); renderLibrary(); };
  $("#analysis-clear").onclick = () => { analysisSelection.clear(); renderLibrary(); };
  for (const id of ["author", "scope"]) $("#analysis-" + id).onchange = updateAnalysisControls;
  for (const id of ["prompt", "topic"]) $("#analysis-" + id).oninput = updateAnalysisControls;
  $("#analysis-enhance").onclick = enhanceAnalysisPrompt;
  $("#analysis-restore").onclick = () => {
    $("#analysis-prompt").value = previousPrompt;
    previousPrompt = "";
    analysisMessage("#analysis-feedback", "已还原上版提示词。");
    updateAnalysisControls();
  };
  $("#analysis-form").onsubmit = startAnalysis;
  $("#analysis-resume-job").onchange = updateAnalysisControls;
  $("#analysis-resume").onclick = () => {
    if (!$("#analysis-resume").disabled) return submitAnalysisRequest("jobs/" + encodeURIComponent($("#analysis-resume-job").value) + "/resume", {}, true);
  };
  $("#analysis-stop").onclick = () => {
    if (!$("#analysis-stop").disabled) return submitAnalysisRequest("jobs/" + encodeURIComponent(analysisJob.id) + "/stop", {}, false);
  };
  $("#analysis-results").onclick = () => {
    $("#tab-button-distillation").focus();
    return showTab("distillation");
  };
  for (const kind of distillationKinds) $("#distill-jobs-" + kind).onclick = () => selectDistillTasks(kind);
  $("#distill-jobs-refresh").onclick = showDistillTasks;
  $("#distill-jobs-more").onclick = () => loadDistillTasks(distillBefore);
  $("#distill-jobs-library").onclick = () => {
    $("#tab-button-library").focus();
    showTab("library");
  };
  $("#distill-detail-close").onclick = () => $("#distill-detail-dialog").close();
  $("#distill-detail-dialog").addEventListener("close", () => {
    if ($("#distill-detail-dialog").open) return;
    distillDetailRequest++;
    distillDetail = null;
    const row = [...$("#distill-jobs-rows").children].find(node => node.dataset.jobId === distillDetailId);
    if (!$("#tab-distill-tasks").hidden) (row?.firstElementChild?.firstElementChild || $("#distill-jobs-" + distillTaskKind)).focus();
    distillDetailId = "";
  });
  $("#distill-detail-result").onclick = () => {
    const id = distillDetail?.result_id;
    if (id) {
      $("#distill-detail-dialog").close();
      return openDistillResult(id);
    }
  };
  $("#distill-refresh").onclick = showAnalysisResults;
  $("#analysis-close").onclick = () => $("#analysis-dialog").close();
  $("#analysis-result-kind").onchange = filterAnalysisResults;
  $("#analysis-result-topic").onchange = filterAnalysisResults;
  $("#analysis-dialog").addEventListener("close", () => { resultRequest++; selectedResult = null; skillFiles = null; });
  $("#skill-build").onclick = makeAnalysisSkill;
  $("#skill-file").onchange = () => { $("#skill-text").textContent = skillFiles?.[$("#skill-file").value] || ""; };
  $("#analysis-question").oninput = updateAnalysisControls;
  $("#analysis-apply").onsubmit = applyAnalysis;
  updateAnalysisControls();
}
