/* 小鹅通页面；单课草稿、目录、历史与访问验证分别维护。 */
"use strict";

let xeSnapshot = {}, xeKnown = false, xeBusy = false, xeSync = null, xeStateVersion = 0;
let xeTarget = null, xePreviewInput = null, xeInputVersion = 0, xePreviewRequest = 0;
let xeBrowsers = [], xeBrowsersKnown = false, xeBrowsersRequest = 0;
let xeRecord = null, xeRecords = [], xeRecordsKnown = false, xeHistoryRequest = 0, xeRecordsRequest = 0, xeFinishedRun = "";
let xeCollection = null, xeCollections = [], xeCollectionsKnown = false, xeCollectionRequest = 0, xeCollectionsRequest = 0;
let xeSelected = new Set(), xeSelectionRevision = "";
let xeQueue = null, xeQueues = [], xeQueuesKnown = false, xeQueueRequest = 0, xeQueuesRequest = 0, xeQueueRevision = "";
let xeAccess = { state: "unverified", message: "请选择浏览器并验证当前课时。" }, xeAccessContext = null;
const xiaoetongStatusLabels = { idle: "空闲", saved: "已保存", running: "运行中", stopping: "停止中，等待当前步骤结束", done: "已完成", partial: "部分目录", pending: "等待手动继续", incomplete: "成品缺件，等待恢复", abandoned: "已结束并保留记录", stopped: "已停止", interrupted: "已中断，等待手动恢复", error: "任务出错", failed: "处理失败" };
const xiaoetongAccessLabels = { unverified: "待验证", checking: "正在验证", login_required: "未登录，需要正常登录", verification_required: "需要人工验证", accessible: "该课可访问", expired: "访问验证已失效", unavailable: "当前不可访问" };

function xiaoetongMessage(text, error = false) {
  $("#xe-message").textContent = text;
  $("#xe-message").className = "form-msg" + (error ? " err" : "");
}

function showXiaoetongAccess() {
  $("#xe-access-state").textContent = (xiaoetongAccessLabels[xeAccess.state] || "待验证") + (xeAccess.message ? " · " + xeAccess.message : "");
  if (xeAccess.state !== "accessible") {
    const preview = $("#xe-preview-result"), target = xeTarget && xePreviewInput === $("#xe-url").value ? xeTarget : null;
    preview.replaceChildren(...(target ? [el("p", "", "小鹅通 · " + target.video_id), el("p", "hint", target.source_url),
      el("p", "hint", "已识别课时身份；完整观看权限尚待验证，开始时会再次核实。")] : []));
    preview.hidden = !target;
  }
}

function invalidateXiaoetongAccess() {
  ++xeInputVersion;
  xeAccessContext = null;
  xeAccess = { state: xeAccess.state === "unverified" ? "unverified" : "expired", message: "课时或浏览器已改变，请重新验证当前选择。" };
  showXiaoetongAccess();
}

function xiaoetongBrowserSelected() {
  return xeBrowsersKnown && xeBrowsers.some(row => row.id === $("#xe-browser").value && row.connected === true);
}

function updateXiaoetongControls() {
  const known = taskStateKnown && xeKnown;
  const ownRunning = !!xeSnapshot.running && xeSnapshot.running_platform === "xiaoetong" || taskBusy && executingPlatform === "xiaoetong";
  const locked = xeBusy || taskBusy || xeSnapshot.running || !known || !configReady;
  const identified = !!xeTarget && xePreviewInput === $("#xe-url").value;
  const browser = xiaoetongBrowserSelected();
  $("#xe-preview").disabled = xeBusy || ownRunning || !$("#xe-url").value.trim();
  for (const id of ["xe-start", "xe-check", "xe-login"]) $("#" + id).disabled = !!locked || !identified || !browser;
  $("#xe-start").disabled ||= !xeRecordsKnown;
  $("#xe-stop").disabled = xeBusy || !known || !ownRunning || xeSnapshot.status === "stopping";
  $("#xe-record-select").disabled = xeBusy;
  $("#xe-load-record").disabled = xeBusy || !$("#xe-record-select").value;
  const selected = xeRecord && xeRecord.id === $("#xe-record-select").value;
  $("#xe-resume").disabled = !!locked || !xeRecordsKnown || !browser || !selected || !xeRecord.resumable;
  $("#xe-retry").disabled = !!locked || !xeRecordsKnown || !browser || !selected || !xeRecord.resumable || !["failed", "error"].includes(xeRecord.status);
  $("#xe-refresh").disabled = xeBusy;
  $("#xe-browsers-refresh").disabled = xeBusy || ownRunning;
  for (const id of ["xe-url", "xe-browser", "xe-model", "xe-language", "xe-force"]) $("#" + id).disabled = xeBusy || ownRunning;
  $("#xe-collection-url").disabled = xeBusy || ownRunning;
  $("#xe-collection-start").disabled = !!locked || !xeCollectionsKnown || !browser || !$("#xe-collection-url").value.trim();
  $("#xe-collection-select").disabled = xeBusy;
  $("#xe-collection-load").disabled = xeBusy || !known || !$("#xe-collection-select").value;
  $("#xe-collection-resume").disabled = !!locked || !xeCollectionsKnown || !browser || !xeCollection || xeCollection.id !== $("#xe-collection-select").value;
  for (const row of $("#xe-collection-items").children) {
    const checkbox = row.firstElementChild?.firstElementChild;
    if (checkbox?.tagName === "INPUT") checkbox.disabled = xeBusy || ownRunning || !known;
    const button = row.children[row.children.length - 1];
    if (button?.tagName === "BUTTON") button.disabled = xeBusy || ownRunning || !known;
  }
  const unfinished = xeQueues.some(queue => queue.has_unfinished);
  const otherUnfinished = xeQueues.some(queue => queue.has_unfinished && queue.id !== xeQueue?.id);
  const queueSelected = xeQueue && xeQueue.id === $("#xe-queue-select").value;
  const candidates = xiaoetongQueueCandidates();
  $("#xe-queue-start").disabled = !!locked || !xeQueuesKnown || unfinished || !xeCollectionsKnown || !browser || !xeSelected.size || !xeCollection || xeCollection.id !== $("#xe-collection-select").value;
  $("#xe-queue-manual").disabled = !!locked || !xeQueuesKnown || unfinished || !browser || !$("#xe-queue-urls").value.trim();
  $("#xe-queue-urls").disabled = xeBusy || ownRunning;
  $("#xe-select-all").disabled = xeBusy || ownRunning || !known || !candidates.length;
  $("#xe-select-none").disabled = xeBusy || ownRunning || !known || !xeSelected.size;
  $("#xe-queue-select").disabled = xeBusy;
  $("#xe-queue-load").disabled = xeBusy || !$("#xe-queue-select").value;
  $("#xe-queue-resume").disabled = !!locked || !xeQueuesKnown || otherUnfinished || !browser || !queueSelected || !xeQueue.resumable || !!xeQueue.failed_count;
  $("#xe-queue-retry").disabled = !!locked || !xeQueuesKnown || otherUnfinished || !browser || !queueSelected || !xeQueue.retryable;
  $("#xe-queue-abandon").disabled = !!locked || !xeQueuesKnown || !queueSelected || !xeQueue.abandonable;
  const settings = [$("#xe-model").value.trim() || savedConfig.asr_model || "已保存模型", $("#xe-language").value.trim() || savedConfig.language || "已保存语言", $("#xe-force").checked ? "强制重新转写" : "复用有效成品"].join(" · ");
  $("#xe-queue-start-summary").textContent = "已选 " + xeSelected.size + " 条 / 本轮回放候选 " + candidates.length + " 条，按目录顺序处理。"
    + "\n新队列设置：" + settings + "。\n仅处理明确选中的范围，逐课重新验证权限，不代表整套课程可处理。"
    + (unfinished ? "已有未结束队列，请先继续、重试或结束并保留记录。" : "");
}

function xiaoetongQueueCandidates() {
  const items = new Map((xeCollection?.items || []).map(item => [item.id, item]));
  return (xeCollection?.order || []).filter(id => items.get(id)?.classification === "ended_replay_candidate" && items.get(id).source_url);
}

function xiaoetongCollectionProgress(record) {
  return "已采 " + (record.pages || 0) + " 页 · 本轮 " + (record.observed_count ?? record.order?.length ?? 0) + " 条"
    + (record.total != null ? " / 页面标示 " + record.total + " 条" : "")
    + " · 累计保留 " + (record.item_count ?? record.items?.length ?? 0) + " 条 · "
    + (record.listing_complete ? "本轮列举完整（已确认自然末页）" : "部分目录，本轮列举尚未完整");
}

function showXiaoetongCollection() {
  const record = xeCollection, list = $("#xe-collection-items");
  const revision = record ? record.id + ":" + record.updated_at : "";
  if (revision !== xeSelectionRevision) { xeSelected.clear(); xeSelectionRevision = revision; }
  list.replaceChildren();
  $("#xe-collection-resume").textContent = record?.listing_complete ? "重新核对目录" : "继续核对目录";
  if (!record) {
    $("#xe-collection-summary").textContent = "尚未载入目录。停止、刷新或服务重启后，可载入已保存目录手动继续。";
    $("#xe-collection-items-label").textContent = "查看目录条目";
    updateXiaoetongControls(); return;
  }
  const diff = record.differences || {};
  $("#xe-collection-summary").textContent = (record.title || "专栏目录") + " · " + (xiaoetongStatusLabels[record.status] || record.status)
    + "\n" + (record.source?.url || "") + "\n" + xiaoetongCollectionProgress(record)
    + "\n与上轮比较：新增 " + (diff.added_ids?.length || 0) + " · 变化 " + (diff.changed_ids?.length || 0)
    + (record.listing_complete ? " · 本轮未列出 " + (diff.missing_ids?.length || 0) : " · 旧项尚未重见 " + (diff.unseen_ids?.length || 0))
    + (diff.reordered ? " · 已观察到顺序变化" : "")
    + "\n逐课完整观看权限尚未验证。" + (record.message ? "\n" + record.message : "");
  const items = new Map((record.items || []).map(item => [item.id, item])), order = record.order || [], seen = new Set(order);
  const ids = [...order, ...Array.from(items.keys()).filter(id => !seen.has(id))];
  $("#xe-collection-items-label").textContent = "查看目录条目（" + ids.length + " 条）";
  if (!ids.length) list.appendChild(el("li", "hint", "尚未保存课时条目；空目录不会自动视为列举完整。"));
  ids.forEach(id => {
    const item = items.get(id);
    if (!item) return;
    const row = el("li"), labels = [];
    if (diff.added_ids?.includes(id)) labels.push("新增");
    if (diff.changed_ids?.includes(id)) labels.push("信息变化");
    if (!seen.has(id)) labels.push(record.listing_complete ? "本轮未列出，保留历史" : "本轮尚未重见，保留历史");
    labels.push(({ ended_replay_candidate: "已结束回放候选", unsupported: "当前不支持的课型", unknown: "课型待确认" })[item.classification] || "课型待确认");
    labels.push("完整观看权限未验证");
    if (seen.has(id) && item.classification === "ended_replay_candidate" && item.source_url) {
      const label = el("label", "check"), check = el("input"); check.type = "checkbox"; check.checked = xeSelected.has(id);
      check.addEventListener("change", () => {
        if (check.disabled || xeCollection !== record) return;
        if (check.checked) xeSelected.add(id); else xeSelected.delete(id);
        updateXiaoetongControls();
      });
      label.append(check, el("span", "", item.title || id)); row.appendChild(label);
    } else row.appendChild(el("span", "", item.title || id));
    row.appendChild(el("span", "hint", labels.join(" · ")));
    if (item.classification === "ended_replay_candidate" && item.source_url) {
      const button = el("button", "mini", "填入单课"); button.type = "button";
      button.addEventListener("click", () => {
        if (button.disabled || xeCollection !== record) return;
        $("#xe-url").value = item.source_url;
        resetXiaoetongDraftAccess();
        xiaoetongMessage("已填入目录课时；请先预览身份，再验证完整观看权限。");
        $("#xe-input-heading").scrollIntoView?.({ block: "start" });
      });
      row.appendChild(button);
    }
    list.appendChild(row);
  });
  updateXiaoetongControls();
}

async function refreshXiaoetongCollections() {
  const request = ++xeCollectionsRequest;
  try {
    const res = await fetch("/api/xiaoetong/collections"), data = await res.json();
    if (request !== xeCollectionsRequest) return;
    if (!res.ok) throw new Error(errorText(data.detail, "目录历史读取失败"));
    if (!Array.isArray(data.records)) throw new Error("目录历史响应不完整。");
    xeCollections = data.records; xeCollectionsKnown = true;
    queueReviewRender();
    const select = $("#xe-collection-select"), selected = select.value;
    select.replaceChildren(el("option", "", "选择专栏目录")); select.firstElementChild.value = "";
    for (const record of xeCollections) {
      const option = el("option", "", (xiaoetongStatusLabels[record.status] || record.status) + " · " + (record.title || record.source?.column_id || "专栏目录") + " · " + record.id.slice(-8));
      option.value = record.id; select.appendChild(option);
    }
    select.value = xeCollections.some(row => row.id === selected) ? selected : "";
    if (xeCollection && !select.value) { ++xeCollectionRequest; xeCollection = null; showXiaoetongCollection(); }
    clearLoadError("xiaoetong-collections");
  } catch (err) {
    if (request !== xeCollectionsRequest) return;
    xeCollectionsKnown = false;
    loadErrors.set("xiaoetong-collections", err.message || "目录历史读取失败"); renderConnection();
  }
  updateXiaoetongControls();
}

async function loadXiaoetongCollection(quiet = false) {
  const id = $("#xe-collection-select").value;
  if (!id || (!quiet && $("#xe-collection-load").disabled)) return;
  const request = ++xeCollectionRequest;
  if (!quiet) { xeCollection = null; showXiaoetongCollection(); $("#xe-collection-summary").textContent = "正在读取目录…"; }
  try {
    const res = await fetch("/api/xiaoetong/collections/" + encodeURIComponent(id)), data = await res.json();
    if (request !== xeCollectionRequest || $("#xe-collection-select").value !== id) return;
    if (!res.ok) throw new Error(errorText(data.detail, "目录载入失败"));
    if (!data.record || data.record.id !== id || data.record.source?.kind !== "column" || !Array.isArray(data.record.items) || !Array.isArray(data.record.order)) throw new Error("目录身份或条目响应不完整。");
    if (xeCollection?.id === id && data.record.updated_at < xeCollection.updated_at) return;
    xeCollection = data.record; showXiaoetongCollection();
  } catch (err) {
    if (request !== xeCollectionRequest || $("#xe-collection-select").value !== id) return;
    xeCollection = null; showXiaoetongCollection(); $("#xe-collection-summary").textContent = err.message || "目录载入失败，请重试。";
  }
}

async function runXiaoetongCollection(resume = false) {
  if ($(resume ? "#xe-collection-resume" : "#xe-collection-start").disabled) return;
  const url = "/api/xiaoetong/collections" + (resume ? "/" + encodeURIComponent(xeCollection.id) + "/resume" : "");
  const payload = { browser: $("#xe-browser").value };
  if (!resume) payload.url = $("#xe-collection-url").value.trim();
  xeBusy = true; ++xeCollectionRequest; ++xeCollectionsRequest; invalidateXiaoetongAccess(); updateXiaoetongControls();
  $("#xe-collection-message").textContent = "正在提交目录采集…";
  let message = "", failed = false, known = false;
  try {
    const res = await fetch(url, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload) }), data = await res.json();
    known = true;
    if (!res.ok) throw new Error(errorText(data.detail, "目录采集未启动"));
    await refreshXiaoetongCollections();
    if (data.record) { $("#xe-collection-select").value = data.record.id; xeCollection = data.record; showXiaoetongCollection(); }
    message = "目录采集已提交，请查看执行与监控。课时权限需逐课验证。";
  } catch (err) {
    failed = true;
    message = known ? err.message || "目录采集未启动" : "请求结果未确认，请刷新状态与目录历史后再操作。";
  } finally {
    if (taskSync) await taskSync;
    await syncTask(); await refreshXiaoetongCollections();
    if (xeCollection) await loadXiaoetongCollection(true);
    xeBusy = false; updateXiaoetongControls();
    $("#xe-collection-message").textContent = message;
    $("#xe-collection-message").className = "form-msg" + (failed ? " err" : "");
    if (!failed && !$("#tab-xiaoetong").hidden) $("#xe-monitor-heading").scrollIntoView?.({ block: "start" });
  }
}

function xiaoetongQueueProgress(queue) {
  return `选定 ${queue.total || 0} 条 · 已完成 ${queue.processed || 0} · 成功 ${queue.success_count || 0} / 跳过 ${queue.skipped_count || 0} / 失败 ${queue.failed_count || 0} / 待处理 ${queue.pending_count || 0}`
    + (queue.repair_count ? ` · 缺件待修 ${queue.repair_count}` : "")
    + (queue.batch_total ? ` · 第 ${queue.batch_index || 1}/${queue.batch_total} 批（每批最多 100 条，自动串行衔接）` : "");
}

function showXiaoetongQueue() {
  const queue = xeQueue, items = $("#xe-queue-items"); items.replaceChildren();
  if (!queue) $("#xe-queue-summary").textContent = "载入队列查看冻结目标、设置与逐课进度。重启后等待手动继续，失败时只重试失败项。";
  else {
    const cfg = queue.config || {}, options = queue.run_options || {};
    $("#xe-queue-summary").textContent = `${queue.title || "回放队列"} · ${xiaoetongStatusLabels[queue.status] || queue.status} · 队列尾号 ${queue.id.slice(-8)}\n`
      + xiaoetongQueueProgress(queue)
      + `\n冻结范围：${queue.scope === "manual" ? "手动链接" : "目录显式选取"} · 来源 ${queue.source_total || 0} 条，未选或排除 ${queue.excluded_count || 0} 条，不计作成功。`
      + (queue.scope === "selection" ? "\n来源目录" + (queue.listing_complete ? "本轮列举完整" : "仅部分列举") + "；队列完成仅指选定范围，逐课权限另行验证。" : "")
      + `\n原设置：${cfg.asr_model || options.model || "已保存模型"} · ${cfg.language || options.language || "已保存语言"}${options.force ? " · 强制转写" : ""} · 浏览器 ${options.browser || "未记录"}`
      + (queue.failed_count ? "\n请先仅重试失败项；重试成功后再手动继续未处理课时。" : "")
      + (queue.message ? "\n" + queue.message : "");
    for (const row of queue.items || []) items.appendChild(el("li", "", (row.title || row.video_id) + " · "
      + ({ pending: "待处理", success: "成功", skipped: "有效成品跳过", failed: "失败" }[row.status] || row.status)
      + (row.repair ? " · 待修复成品" : "") + (row.reason ? " · " + row.reason : "")));
    for (const row of queue.excluded_items || []) items.appendChild(el("li", "hint", (row.title || row.id) + " · 未入队 · "
      + ({ not_observed: "本轮未见的历史条目", not_selected: "未选择", unsupported: "当前不支持的课型", unknown: "课型待确认" }[row.reason] || "未选择")));
  }
  updateXiaoetongControls();
}

async function refreshXiaoetongQueues() {
  const request = ++xeQueuesRequest;
  try {
    const res = await fetch("/api/xiaoetong/queues"), data = await res.json();
    if (request !== xeQueuesRequest) return;
    if (!res.ok) throw new Error(errorText(data.detail, "队列历史读取失败"));
    if (!Array.isArray(data.records)) throw new Error("队列历史响应不完整。");
    xeQueues = data.records; xeQueuesKnown = true;
    queueReviewRender();
    const select = $("#xe-queue-select"), selected = select.value;
    select.replaceChildren(el("option", "", "选择批量队列")); select.firstElementChild.value = "";
    for (const queue of xeQueues) {
      const option = el("option", "", `${xiaoetongStatusLabels[queue.status] || queue.status} · ${queue.title || "回放队列"} · ${queue.total || 0} 条 · ${queue.id.slice(-8)}`);
      option.value = queue.id; select.appendChild(option);
    }
    select.value = xeQueues.some(queue => queue.id === selected) ? selected : "";
    if (xeQueue && !select.value) { ++xeQueueRequest; xeQueue = null; showXiaoetongQueue(); }
    clearLoadError("xiaoetong-queues");
  } catch (err) {
    if (request !== xeQueuesRequest) return;
    xeQueuesKnown = false; loadErrors.set("xiaoetong-queues", err.message || "队列历史读取失败"); renderConnection();
  }
  updateXiaoetongControls();
}

async function loadXiaoetongQueue(quiet = false) {
  const id = $("#xe-queue-select").value;
  if (!id || (!quiet && xeBusy)) return;
  const request = ++xeQueueRequest;
  if (!quiet) { xeQueue = null; showXiaoetongQueue(); $("#xe-queue-summary").textContent = "正在读取队列…"; }
  try {
    const res = await fetch("/api/xiaoetong/queues/" + encodeURIComponent(id)), data = await res.json();
    if (request !== xeQueueRequest || $("#xe-queue-select").value !== id) return;
    if (!res.ok) throw new Error(errorText(data.detail, "队列读取失败"));
    if (!data.record || data.record.id !== id || !Array.isArray(data.record.items) || !["selection", "manual"].includes(data.record.scope)) throw new Error("队列身份或目标响应不完整。");
    if (xeQueue?.id === id && data.record.updated_at < xeQueue.updated_at) return;
    xeQueue = data.record; showXiaoetongQueue();
  } catch (err) {
    if (request !== xeQueueRequest || $("#xe-queue-select").value !== id) return;
    xeQueue = null; showXiaoetongQueue(); $("#xe-queue-summary").textContent = err.message || "队列读取失败，请重试。";
  }
}

async function runXiaoetongQueue(action) {
  if ($("#xe-queue-" + action).disabled) return;
  let url = "/api/xiaoetong/queues", payload = {};
  if (["start", "manual"].includes(action)) {
    payload = { browser: $("#xe-browser").value, artifact_dir: $("#xe-queue-artifact-dir")?.value.trim() || undefined, force: !!$("#xe-force").checked };
    if (action === "start") Object.assign(payload, { collection_id: xeCollection.id, selected_ids: xiaoetongQueueCandidates().filter(id => xeSelected.has(id)) });
    else payload.urls = $("#xe-queue-urls").value.split(/\r?\n/).map(line => line.trim()).filter(Boolean);
    if ($("#xe-model").value.trim()) payload.model = $("#xe-model").value.trim();
    if ($("#xe-language").value.trim()) payload.language = $("#xe-language").value.trim();
  } else {
    url += "/" + encodeURIComponent(xeQueue.id) + "/" + action;
    if (action !== "abandon") payload.browser = $("#xe-browser").value;
  }
  xeBusy = true; ++xeQueueRequest; ++xeQueuesRequest; invalidateXiaoetongAccess(); updateXiaoetongControls();
  $("#xe-queue-message").textContent = "正在提交队列操作…";
  let message = "", failed = false, known = false;
  try {
    const res = await fetch(url, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload) }), data = await res.json(); known = true;
    if (!res.ok) throw new Error(errorText(data.detail, "队列操作失败"));
    await refreshXiaoetongQueues();
    if (data.record) { $("#xe-queue-select").value = data.record.id; xeQueue = data.record; showXiaoetongQueue(); }
    message = action === "abandon" ? "已结束并保留队列、音频和稿件，未完成项不会记为成功。"
      : action === "retry" ? "仅重试失败项；成功后请手动继续其余课时。" : "队列已提交，服务端保留冻结目标与设置。进度及停止按钮见执行与监控。";
  } catch (err) {
    failed = true; message = known ? err.message || "队列操作失败" : "请求结果未确认，请刷新状态与队列历史后再操作。";
  } finally {
    if (taskSync) await taskSync;
    await syncTask(); await refreshXiaoetongQueues();
    if (xeQueue) await loadXiaoetongQueue(true);
    xeBusy = false; updateXiaoetongControls();
    $("#xe-queue-message").textContent = message; $("#xe-queue-message").className = "form-msg" + (failed ? " err" : "");
    if (!failed && action !== "abandon" && !$("#tab-xiaoetong").hidden) $("#xe-monitor-heading").scrollIntoView?.({ block: "start" });
  }
}

async function refreshXiaoetongBrowsers() {
  const request = ++xeBrowsersRequest;
  try {
    const res = await fetch("/api/xiaoetong/browsers"), data = await res.json();
    if (request !== xeBrowsersRequest) return;
    if (!res.ok) throw new Error(errorText(data.detail, "浏览器列表读取失败"));
    if (!Array.isArray(data.browsers)) throw new Error("浏览器列表响应不完整，请重试。");
    xeBrowsers = data.browsers.filter(row => row && typeof row.id === "string" && typeof row.connected === "boolean");
    xeBrowsersKnown = true;
    const select = $("#xe-browser"), selected = select.value;
    select.replaceChildren(el("option", "", "请选择浏览器"));
    select.firstElementChild.value = "";
    for (const row of xeBrowsers) {
      const option = el("option", "", (row.label || row.name || "浏览器") + " · " + row.id + (row.connected ? "" : " · 未连接"));
      option.value = row.id; option.disabled = !row.connected; select.appendChild(option);
    }
    if (selected && !xeBrowsers.some(row => row.id === selected)) {
      const missing = el("option", "", "原实例未连接，请重新选择 · " + selected);
      missing.value = selected; missing.disabled = true; select.appendChild(missing);
    }
    select.value = selected;
    if (selected && !xiaoetongBrowserSelected()) {
      invalidateXiaoetongAccess();
      xeAccess = { state: "unavailable", message: "所选浏览器未连接，请在原浏览器启用连接或明确选择其他实例。" };
      showXiaoetongAccess();
    }
    $("#xe-browser-help").textContent = data.message || (xeBrowsers.some(row => row.connected)
      ? "请选择用于看课的浏览器；登录在其任务窗口正常完成，无需粘贴 Cookie。"
      : "没有已连接浏览器，请先启用 BrowserSkill 本地连接，再刷新列表。");
    clearLoadError("xiaoetong-browsers");
  } catch (err) {
    if (request !== xeBrowsersRequest) return;
    xeBrowsersKnown = false;
    invalidateXiaoetongAccess();
    xeAccess = { state: "unavailable", message: err.message || "浏览器连接状态未知，请刷新后操作。" };
    showXiaoetongAccess();
    loadErrors.set("xiaoetong-browsers", xeAccess.message); renderConnection();
  }
  updateXiaoetongControls();
}

async function previewXiaoetong() {
  if ($("#xe-preview").disabled) return;
  const input = $("#xe-url").value, request = ++xePreviewRequest;
  xeBusy = true; xeTarget = null; xePreviewInput = null; invalidateXiaoetongAccess();
  $("#xe-preview-result").hidden = true; xiaoetongMessage(""); updateXiaoetongControls();
  try {
    const res = await fetch("/api/xiaoetong/preview", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ url: input.trim() }) });
    const data = await res.json();
    if (request !== xePreviewRequest || input !== $("#xe-url").value) return;
    if (!res.ok) throw new Error(errorText(data.detail, "课时链接识别失败"));
    if (!data.target || data.target.platform !== "xiaoetong") throw new Error("课时身份响应不完整。");
    xeTarget = data.target; xePreviewInput = input;
    $("#xe-preview-result").replaceChildren(el("p", "", "小鹅通 · " + xeTarget.video_id), el("p", "hint", xeTarget.source_url), el("p", "hint", "已识别课时身份；完整观看权限尚待验证，开始时会再次核实。"));
    $("#xe-preview-result").hidden = false;
  } catch (err) {
    if (request === xePreviewRequest && input === $("#xe-url").value) xiaoetongMessage(err.message || "无法预览此课时", true);
  } finally { xeBusy = false; updateXiaoetongControls(); }
}

function showXiaoetongRecord() {
  const record = xeRecord;
  $("#xe-record-summary").textContent = record ? (record.target?.source_url || "课时") + " · " + (xiaoetongStatusLabels[record.status] || record.status)
    + "\n原设置：" + (record.config?.asr_model || record.run_options?.model || "已保存模型") + " · " + (record.config?.language || record.run_options?.language || "已保存语言")
    + (record.config?.device && record.config?.compute_type ? " · " + record.config.device + "/" + record.config.compute_type : "")
    + (record.run_options?.force ? " · 强制转写" : "") + " · 原浏览器 " + (record.run_options?.browser || "未记录") + " · 任务尾号 " + record.id.slice(-8)
    + (record.result?.reason ? "\n处理结果：" + record.result.reason : "")
    : "开始前先保存任务。载入历史不会替换上方的新任务草稿。";
  updateXiaoetongControls();
}

async function refreshXiaoetongRecords() {
  const request = ++xeRecordsRequest;
  try {
    const res = await fetch("/api/xiaoetong/tasks"), data = await res.json();
    if (request !== xeRecordsRequest) return;
    if (!res.ok) throw new Error(errorText(data.detail, "小鹅通历史读取失败"));
    if (!Array.isArray(data.records)) throw new Error("小鹅通历史响应不完整。");
    xeRecords = data.records; xeRecordsKnown = true;
    queueReviewRender();
    const select = $("#xe-record-select"), selected = select.value;
    select.replaceChildren(el("option", "", "选择历史任务")); select.firstElementChild.value = "";
    for (const record of xeRecords) {
      const option = el("option", "", (xiaoetongStatusLabels[record.status] || record.status) + " · " + (record.target?.video_id || "课时") + " · " + new Date(record.updated_at * 1000).toLocaleString() + " · " + record.id.slice(-8));
      option.value = record.id; select.appendChild(option);
    }
    select.value = xeRecords.some(row => row.id === selected) ? selected : "";
    if (xeRecord && xeRecord.id === select.value) xeRecord = { ...xeRecord, ...xeRecords.find(row => row.id === xeRecord.id) };
    else if (xeRecord && !select.value) { ++xeHistoryRequest; xeRecord = null; }
    showXiaoetongRecord(); clearLoadError("xiaoetong-history");
  } catch (err) {
    if (request !== xeRecordsRequest) return;
    xeRecordsKnown = false;
    loadErrors.set("xiaoetong-history", err.message || "小鹅通历史读取失败"); renderConnection();
  }
  updateXiaoetongControls();
}

async function loadXiaoetongRecord() {
  const id = $("#xe-record-select").value;
  if (!id || xeBusy) return;
  const request = ++xeHistoryRequest;
  xeRecord = null; showXiaoetongRecord(); $("#xe-record-summary").textContent = "正在读取历史任务…";
  try {
    const res = await fetch("/api/xiaoetong/tasks/" + encodeURIComponent(id)), data = await res.json();
    if (request !== xeHistoryRequest || $("#xe-record-select").value !== id) return;
    if (!res.ok) throw new Error(errorText(data.detail, "载入小鹅通任务失败"));
    if (!data.record || data.record.platform !== "xiaoetong" || data.record.id !== id) throw new Error("历史任务身份不符。");
    xeRecord = data.record; showXiaoetongRecord();
  } catch (err) {
    if (request !== xeHistoryRequest || $("#xe-record-select").value !== id) return;
    $("#xe-record-summary").textContent = err.message || "历史读取失败，请重试。";
  }
  updateXiaoetongControls();
}

function appendXiaoetongLog(text) {
  const box = $("#xe-log");
  if (!box.dataset.fresh) { box.replaceChildren(); box.dataset.fresh = "1"; }
  box.appendChild(el("span", "", String(text).replace(/\r/g, "\n")));
  while (box.childElementCount > 1000) box.firstElementChild.remove();
  if ($("#xe-log-follow").checked) box.scrollTop = box.scrollHeight;
}

function showXiaoetongSnapshot(snap) {
  queueReviewRender();
  const previousRun = xeSnapshot.run_id;
  xeSnapshot = snap; xeKnown = true; clearLoadError("xiaoetong");
  const own = snap.platform === "xiaoetong", other = snap.running && snap.running_platform !== "xiaoetong";
  if (own && ["collection", "queue"].includes(snap.operation) && previousRun !== snap.run_id
      && (xeAccessContext || ["accessible", "checking"].includes(xeAccess.state))) invalidateXiaoetongAccess();
  $("#xe-status").textContent = other ? platformName({ platform: snap.running_platform || snap.platform }) + "任务正在运行，小鹅通操作等待空闲"
    : own ? (snap.operation === "queue" ? "选定课时队列 · " : snap.operation === "collection" ? "专栏目录采集 · " : snap.operation === "access" ? "课程访问验证 · " : "") + (xiaoetongStatusLabels[snap.status] || snap.status) : "小鹅通任务空闲";
  const counts = own ? snap.counts || {} : {}, stages = { source: "核对课时与权限", download: "获取完整音频", model: "加载模型", transcribe: "本地识别", quality: "校验内容", export: "保存稿件" };
  $("#xe-progress").textContent = "本轮成功 " + (counts.success || 0) + " / 失败 " + (counts.failed || 0) + " / 跳过 " + (counts.skipped || 0)
    + (own && snap.stage ? " · " + (stages[snap.stage] || snap.stage) : "") + (own && snap.record_id ? " · 任务尾号 " + snap.record_id.slice(-8) : "");
  if (own && snap.operation === "collection") $("#xe-progress").textContent = snap.xiaoetong_collection ? xiaoetongCollectionProgress(snap.xiaoetong_collection) : "正在读取目录采集进度…";
  if (own && snap.operation === "queue") {
    $("#xe-progress").textContent = xiaoetongQueueProgress(snap.xiaoetong_queue || {}) + (snap.stage ? " · " + (stages[snap.stage] || snap.stage) : "");
    const revision = `${snap.queue_id}:${snap.xiaoetong_queue?.updated_at}:${snap.status}`;
    if (xeQueue?.id === snap.queue_id && revision !== xeQueueRevision) { xeQueueRevision = revision; loadXiaoetongQueue(true); }
  }
  const single = !["collection", "queue"].includes(snap.operation);
  const access = own && single ? snap.access : null, context = xeAccessContext;
  if (access && context && xePreviewInput === $("#xe-url").value && context.runId === snap.run_id && context.version === xeInputVersion && xeTarget?.id === access.target_id && context.targetId === access.target_id && context.browser === access.browser && access.browser === $("#xe-browser").value) {
    xeAccess = access; showXiaoetongAccess();
    if (access.state === "accessible" && snap.access_metadata) $("#xe-preview-result").replaceChildren(el("p", "", snap.access_metadata.title || "当前课时"), el("p", "hint", "完整时长 " + snap.access_metadata.duration + " 秒 · 已验证当前课时访问"), el("p", "hint", xeTarget.source_url));
  }
  if (own && single && !snap.running && !access && context?.runId === snap.run_id && xeAccess.state === "checking" && context.targetId === xeTarget?.id) {
    xeAccess = { state: "unverified", message: "本次任务未得到新的课程访问结果；成品复用不会重新验证登录。" }; showXiaoetongAccess();
  }
  $("#xe-run-message").textContent = own ? [snap.message, access?.message].filter(Boolean).join("\n") : "";
  $("#xe-run-message").className = "form-msg" + (own && ["failed", "error"].includes(snap.status) ? " err" : "");
  const failures = own ? snap.failed_items || [] : [];
  $("#xe-failures").replaceChildren(...failures.map(row => el("li", "", (row.id || "当前课时") + " · " + (row.reason || "处理未完成"))));
  $("#xe-failures").hidden = !failures.length;
  const box = $("#xe-log"), scroll = box.scrollTop;
  box.replaceChildren(); box.dataset.fresh = "1";
  if (own) (snap.logs || []).forEach(appendXiaoetongLog);
  if (previousRun === snap.run_id && !$("#xe-log-follow").checked) box.scrollTop = scroll;
  if (own && snap.run_id && !snap.running && xeFinishedRun !== snap.run_id) {
    xeFinishedRun = snap.run_id;
    if (snap.operation === "collection") refreshXiaoetongCollections().then(() => loadXiaoetongCollection(true));
    else if (snap.operation === "queue") refreshXiaoetongQueues().then(() => loadXiaoetongQueue(true));
    else refreshXiaoetongRecords();
  }
  updateXiaoetongControls();
}

function syncXiaoetong() {
  if (xeSync) return xeSync;
  const version = xeStateVersion;
  xeSync = (async () => {
    const res = await fetch("/api/tasks?platform=xiaoetong"), data = await res.json();
    if (version !== xeStateVersion) return;
    if (!res.ok) throw new Error(errorText(data.detail, "小鹅通状态读取失败"));
    showXiaoetongSnapshot(data);
  })().catch(err => {
    if (version !== xeStateVersion) return;
    xeKnown = false; $("#xe-status").textContent = "小鹅通状态未知，请刷新后操作";
    loadErrors.set("xiaoetong", err.message || "小鹅通状态读取失败"); updateXiaoetongControls(); renderConnection();
  }).finally(() => { xeSync = null; if (version !== xeStateVersion && taskStateKnown) return syncXiaoetong(); });
  return xeSync;
}

async function runXiaoetongAction(action) {
  const id = action === "check" ? "xe-check" : action === "login" ? "xe-login" : "xe-" + action;
  if ($("#" + id).disabled) return;
  let url = "/api/xiaoetong/tasks", payload = {}, target = xeTarget;
  const browser = $("#xe-browser").value;
  if (action === "stop") url = "/api/tasks/stop?platform=xiaoetong";
  else if (["resume", "retry"].includes(action)) { target = xeRecord.target; url += "/" + encodeURIComponent(xeRecord.id) + "/resume"; payload = { browser }; }
  else if (["check", "login"].includes(action)) { url = "/api/xiaoetong/access"; payload = { url: $("#xe-url").value.trim(), browser, login_help: action === "login" }; }
  else {
    payload = { url: $("#xe-url").value.trim(), browser, artifact_dir: $("#xe-artifact-dir")?.value.trim() || undefined, force: !!$("#xe-force").checked };
    if ($("#xe-model").value.trim()) payload.model = $("#xe-model").value.trim();
    if ($("#xe-language").value.trim()) payload.language = $("#xe-language").value.trim();
  }
  xeBusy = true; ++xeHistoryRequest; updateXiaoetongControls();
  const accessContext = action === "stop" ? null : { targetId: target.id, browser, version: xeInputVersion, runId: null };
  if (accessContext) {
    xeAccessContext = accessContext;
    if (target.id === xeTarget?.id) { xeAccess = { state: "checking", message: "正在核对当前课时与所选浏览器。" }; showXiaoetongAccess(); }
  }
  xiaoetongMessage(action === "stop" ? "正在请求安全停止…" : "正在提交任务…");
  let message = "", failed = false, known = false;
  try {
    const res = await fetch(url, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload) }), data = await res.json();
    known = true;
    if (!res.ok) throw new Error(errorText(data.detail, "小鹅通操作失败"));
    if (accessContext && xeAccessContext === accessContext) xeAccessContext.runId = data.snapshot?.run_id || data.record?.run_id || null;
    if (data.record) { await refreshXiaoetongRecords(); $("#xe-record-select").value = data.record.id; xeRecord = data.record; showXiaoetongRecord(); }
    if (data.snapshot) showXiaoetongSnapshot(data.snapshot);
    message = action === "stop" ? "已请求停止，等待当前步骤安全结束。" : action === "login" ? "已提交登录与访问验证，需要人工操作时请在任务窗口完成并点击“继续”。" : "任务已提交，请查看执行与监控。";
  } catch (err) {
    failed = true;
    if (accessContext && xeAccessContext === accessContext) {
      xeAccessContext = null;
      if (target.id === xeTarget?.id) { xeAccess = { state: "unverified", message: "未获得访问验证结果，请刷新状态后重新核对。" }; showXiaoetongAccess(); }
    }
    message = known ? err.message || "小鹅通操作失败" : "请求结果未确认，请刷新状态与历史后再操作。";
  } finally {
    if (taskSync) await taskSync;
    await syncTask(); await refreshXiaoetongRecords();
    if (action === "stop") { await refreshXiaoetongCollections(); await loadXiaoetongCollection(true); await refreshXiaoetongQueues(); await loadXiaoetongQueue(true); }
    xeBusy = false; updateXiaoetongControls(); xiaoetongMessage(message, failed);
    if (!failed && !$("#tab-xiaoetong").hidden) $("#xe-monitor-heading").scrollIntoView?.({ block: "start" });
  }
}

function resetXiaoetongDraftAccess() {
  ++xePreviewRequest; xeTarget = null; xePreviewInput = null; $("#xe-preview-result").hidden = true;
  invalidateXiaoetongAccess(); xiaoetongMessage(""); updateXiaoetongControls();
}

function initXiaoetong() {
  $("#xe-url").addEventListener("input", resetXiaoetongDraftAccess);
  $("#xe-browser").addEventListener("change", () => { invalidateXiaoetongAccess(); updateXiaoetongControls(); });
  for (const id of ["xe-model", "xe-language", "xe-force"]) $("#" + id).addEventListener("input", updateXiaoetongControls);
  $("#xe-preview").addEventListener("click", previewXiaoetong);
  $("#xe-browsers-refresh").addEventListener("click", refreshXiaoetongBrowsers);
  $("#xe-record-select").addEventListener("change", () => { ++xeHistoryRequest; xeRecord = null; showXiaoetongRecord(); });
  $("#xe-load-record").addEventListener("click", loadXiaoetongRecord);
  for (const action of ["start", "stop", "resume", "retry", "check", "login"]) $("#xe-" + action).addEventListener("click", () => runXiaoetongAction(action));
  $("#xe-collection-url").addEventListener("input", updateXiaoetongControls);
  $("#xe-collection-select").addEventListener("change", () => { ++xeCollectionRequest; xeCollection = null; showXiaoetongCollection(); });
  $("#xe-collection-load").addEventListener("click", () => loadXiaoetongCollection());
  $("#xe-collection-start").addEventListener("click", () => runXiaoetongCollection());
  $("#xe-collection-resume").addEventListener("click", () => runXiaoetongCollection(true));
  $("#xe-select-all").addEventListener("click", () => { if (!$("#xe-select-all").disabled) { xeSelected = new Set(xiaoetongQueueCandidates()); showXiaoetongCollection(); } });
  $("#xe-select-none").addEventListener("click", () => { if (!$("#xe-select-none").disabled) { xeSelected.clear(); showXiaoetongCollection(); } });
  $("#xe-queue-urls").addEventListener("input", updateXiaoetongControls);
  for (const action of ["start", "manual", "resume", "retry", "abandon"]) $("#xe-queue-" + action).addEventListener("click", () => runXiaoetongQueue(action));
  $("#xe-queue-select").addEventListener("change", () => { ++xeQueueRequest; xeQueue = null; xeQueueRevision = ""; showXiaoetongQueue(); });
  $("#xe-queue-load").addEventListener("click", () => loadXiaoetongQueue());
  $("#xe-refresh").addEventListener("click", async () => { await syncTask(); await refreshXiaoetongRecords(); await refreshXiaoetongBrowsers(); await refreshXiaoetongCollections(); await loadXiaoetongCollection(true); await refreshXiaoetongQueues(); await loadXiaoetongQueue(true); });
  showXiaoetongAccess(); showXiaoetongRecord(); showXiaoetongCollection(); showXiaoetongQueue();
}
