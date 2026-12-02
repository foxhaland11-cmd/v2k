/* YouTube 视频与清单页面；共享全局任务锁与 SSE，草稿和历史独立保留。 */
"use strict";

let ytSnapshot = {}, ytKnown = false, ytBusy = false, ytSync = null, ytStateVersion = 0;
let ytRecord = null, ytRecords = [], ytPreviewInput = null, ytHistoryRequest = 0, ytRecordsRequest = 0, ytFinishedRun = "";
let ytCollection = null, ytCollections = [], ytCollectionsKnown = false, ytCollectionsRequest = 0, ytCollectionRequest = 0, ytCollectionRevision = "";
let ytQueue = null, ytQueues = [], ytQueuesKnown = false, ytQueuesRequest = 0, ytQueueRequest = 0, ytQueueRevision = "";
const youtubeStatusLabels = { pending: "等待继续", abandoned: "已结束，可恢复", incomplete: "成品缺件，待修复", partial: "部分完成，可继续", saved: "已保存", idle: "空闲", running: "运行中", stopping: "停止中，等待当前步骤结束", done: "已完成", stopped: "已停止", interrupted: "已中断，等待手动恢复", error: "任务出错", failed: "处理失败", done_with_failures: "处理失败" };

function youtubeMessage(text, error = false) {
  $("#yt-message").textContent = text;
  $("#yt-message").className = "form-msg" + (error ? " err" : "");
}

function updateYouTubeControls() {
  const known = taskStateKnown && ytKnown;
  const locked = ytBusy || taskBusy || !known || !configReady;
  const ownRunning = taskBusy && executingPlatform === "youtube";
  $("#yt-preview").disabled = ytBusy || !$("#yt-url").value.trim() || ownRunning;
  $("#yt-start").disabled = locked || ytPreviewInput !== $("#yt-url").value || !ytPreviewInput;
  $("#yt-stop").disabled = ytBusy || !known || !ownRunning || ytSnapshot.status === "stopping";
  $("#yt-record-select").disabled = ytBusy;
  $("#yt-load-record").disabled = ytBusy || !$("#yt-record-select").value;
  $("#yt-resume").disabled = locked || !ytRecord?.resumable || ytRecord.id !== $("#yt-record-select").value;
  $("#yt-refresh").disabled = ytBusy;
  $("#yt-collection-start").disabled = locked || !ytCollectionsKnown || !$("#yt-collection-url").value.trim();
  $("#yt-collection-url").disabled = ytBusy || ownRunning;
  $("#yt-collection-select").disabled = ytBusy;
  $("#yt-collection-load").disabled = ytBusy || !$("#yt-collection-select").value;
  $("#yt-collection-resume").disabled = locked || !ytCollectionsKnown || !ytCollection?.resumable || ytCollection.id !== $("#yt-collection-select").value;
  const queueSelected = ytQueue && ytQueue.id === $("#yt-queue-select").value;
  const otherQueueUnfinished = ytQueues.some(queue => queue.has_unfinished && queue.id !== ytQueue?.id);
  $("#yt-queue-start").disabled = locked || !ytQueuesKnown || !ytCollectionsKnown || !ytCollection?.complete
    || ytCollection.id !== $("#yt-collection-select").value || !(ytCollection.ordinary_count > 0) || !!ytCollection.unknown_count
    || ytQueues.some(queue => queue.has_unfinished);
  $("#yt-queue-select").disabled = ytBusy;
  $("#yt-queue-load").disabled = ytBusy || !$("#yt-queue-select").value;
  $("#yt-queue-resume").disabled = locked || !ytQueuesKnown || otherQueueUnfinished || !queueSelected || !ytQueue.resumable || !!ytQueue.failed_count;
  $("#yt-queue-retry").disabled = locked || !ytQueuesKnown || otherQueueUnfinished || !queueSelected || !ytQueue.retryable;
  $("#yt-queue-abandon").disabled = locked || !ytQueuesKnown || !queueSelected || !ytQueue.abandonable;
  showYouTubeQueueStart();
  for (const id of ["yt-url", "yt-model", "yt-language", "yt-force", "yt-nosub"]) $("#" + id).disabled = ytBusy || ownRunning;
}

function showYouTubeRecord() {
  const record = ytRecord;
  if (!record) {
    $("#yt-record-summary").textContent = "任务开始后自动保存。载入历史不会替换上方的新任务输入。";
  } else {
    const cfg = record.config || {}, options = record.run_options || {};
    $("#yt-record-summary").textContent = `${record.target?.source_url || record.target?.id || "视频"} · ${youtubeStatusLabels[record.status] || record.status}\n`
      + `原设置：${options.model || cfg.asr_model || "已保存模型"} · ${options.language || cfg.language || "已保存语言"} · ${options.no_subtitle || cfg.prefer_subtitle === false ? "本地转写" : "字幕优先"}${options.force ? " · 强制处理" : ""} · 任务尾号 ${record.id.slice(-8)}`
      + (record.result?.reason ? `\n处理结果：${record.result.reason}` : "");
  }
  updateYouTubeControls();
}

async function refreshYouTubeRecords() {
  const request = ++ytRecordsRequest;
  try {
    const res = await fetch("/api/youtube/tasks");
    const data = await res.json();
    if (request !== ytRecordsRequest) return;
    if (!res.ok) throw new Error(errorText(data.detail, "YouTube 历史任务读取失败"));
    ytRecords = data.records || [];
    queueReviewRender();
    const select = $("#yt-record-select"), selected = select.value;
    select.replaceChildren(el("option", "", "选择历史任务"));
    select.firstElementChild.value = "";
    ytRecords.forEach(record => {
      const option = el("option", "", `${youtubeStatusLabels[record.status] || record.status} · ${record.target?.video_id || record.target?.id || "视频"} · ${new Date(record.updated_at * 1000).toLocaleString()} · ${record.id.slice(-8)}`);
      option.value = record.id;
      select.appendChild(option);
    });
    select.value = ytRecords.some(record => record.id === selected) ? selected : "";
    if (ytRecord && ytRecord.id === select.value) {
      const latest = ytRecords.find(record => record.id === ytRecord.id);
      ytRecord = { ...ytRecord, ...latest };
      showYouTubeRecord();
    } else if (ytRecord && !select.value) {
      ytRecord = null;
      showYouTubeRecord();
    }
    clearLoadError("youtube-history");
  } catch (err) {
    if (request !== ytRecordsRequest) return;
    loadErrors.set("youtube-history", err.message || "YouTube 历史任务读取失败");
    renderConnection();
  }
  updateYouTubeControls();
}

async function loadYouTubeRecord() {
  const id = $("#yt-record-select").value;
  if (!id || ytBusy) return;
  const request = ++ytHistoryRequest;
  ytRecord = null;
  showYouTubeRecord();
  $("#yt-record-summary").textContent = "正在读取历史任务…";
  try {
    const res = await fetch("/api/youtube/tasks/" + encodeURIComponent(id));
    const data = await res.json();
    if (request !== ytHistoryRequest || $("#yt-record-select").value !== id) return;
    if (!res.ok) throw new Error(errorText(data.detail, "载入 YouTube 任务失败"));
    ytRecord = data.record;
    showYouTubeRecord();
  } catch (err) {
    if (request !== ytHistoryRequest || $("#yt-record-select").value !== id) return;
    $("#yt-record-summary").textContent = err.message || "载入 YouTube 任务失败，请重试";
    updateYouTubeControls();
  }
}

async function previewYouTube() {
  if ($("#yt-preview").disabled) return;
  const input = $("#yt-url").value;
  ytBusy = true;
  ytPreviewInput = null;
  $("#yt-preview-result").hidden = true;
  youtubeMessage("");
  updateYouTubeControls();
  try {
    const res = await fetch("/api/youtube/preview", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ url: input.trim() }) });
    const data = await res.json();
    if (input !== $("#yt-url").value) return;
    if (!res.ok) throw new Error(errorText(data.detail, "视频链接识别失败"));
    const target = data.target;
    $("#yt-preview-result").replaceChildren(el("p", "", `YouTube · ${target.video_id || target.id}`), el("p", "hint", target.source_url), el("p", "hint", "已识别链接；视频可访问性与类型将在开始时核实。"));
    $("#yt-preview-result").hidden = false;
    ytPreviewInput = input;
  } catch (err) {
    if (input === $("#yt-url").value) youtubeMessage(err.message || "无法预览此链接", true);
  } finally {
    ytBusy = false;
    updateYouTubeControls();
  }
}

function appendYouTubeLog(text) {
  const box = $("#yt-log");
  if (!box.dataset.fresh) { box.replaceChildren(); box.dataset.fresh = "1"; }
  box.appendChild(el("span", "", String(text).replace(/\r/g, "\n")));
  while (box.childElementCount > 1000) box.firstElementChild.remove();
  if ($("#yt-log-follow").checked) box.scrollTop = box.scrollHeight;
}

function showYouTubeSnapshot(snap) {
  queueReviewRender();
  const previousRun = ytSnapshot.run_id;
  ytSnapshot = snap;
  ytKnown = true;
  clearLoadError("youtube");
  const own = snap.platform === "youtube";
  const otherRunning = snap.running && snap.running_platform !== "youtube";
  $("#yt-status").textContent = otherRunning ? `${platformName({ platform: snap.running_platform || snap.platform })}任务正在运行，YouTube 操作等待空闲`
    : own ? youtubeStatusLabels[snap.status] || snap.status : "YouTube 任务空闲";
  const counts = own ? snap.counts || {} : {};
  const stages = { source: "读取视频信息", metadata: "读取视频信息", subtitle: "获取字幕", download: "获取音频", transcribe: "本地转写", model: "加载模型", export: "保存稿件", quality: "校验内容", merge: "整理稿件" };
  $("#yt-progress").textContent = `本轮成功 ${counts.success || 0} / 失败 ${counts.failed || 0} / 跳过 ${counts.skipped || 0}`
    + (own && snap.stage ? ` · ${stages[snap.stage] || snap.stage}` : "")
    + (own && snap.record_id ? ` · ${snap.running ? "当前" : "最近"}任务尾号 ${snap.record_id.slice(-8)}` : "");
  $("#yt-run-message").textContent = own ? snap.message || "" : "";
  $("#yt-run-message").className = "form-msg" + (["error", "failed", "done_with_failures"].includes(snap.status) && own ? " err" : "");
  if (own && snap.operation === "collection") {
    const collection = snap.youtube_collection || {};
    $("#yt-status").textContent = `清单采集 · ${youtubeStatusLabels[snap.status] || snap.status}`;
    $("#yt-progress").textContent = youtubeCollectionProgress(collection)
      + (snap.collection_id ? ` · 清单尾号 ${snap.collection_id.slice(-8)}` : "");
    if (ytCollection?.id === snap.collection_id) {
      const revision = `${snap.collection_id}:${collection.updated_at}:${snap.status}`;
      if (revision !== ytCollectionRevision) {
        ytCollectionRevision = revision;
        loadYouTubeCollection(true);
      }
    }
  }
  if (own && snap.operation === "queue") {
    const queue = snap.youtube_queue || {};
    $("#yt-status").textContent = `批量转写 · ${youtubeStatusLabels[snap.status] || snap.status}`;
    $("#yt-progress").textContent = youtubeQueueProgress(queue)
      + (snap.current_video ? ` · 当前 ${snap.current_video}` : "")
      + (snap.queue_id ? ` · 队列尾号 ${snap.queue_id.slice(-8)}` : "");
    if (ytQueue?.id === snap.queue_id) {
      const revision = `${snap.queue_id}:${queue.updated_at}:${snap.status}`;
      if (revision !== ytQueueRevision) { ytQueueRevision = revision; loadYouTubeQueue(true); }
    }
  }
  const failures = own ? snap.failed_items || [] : [];
  $("#yt-failures").replaceChildren(...failures.map(item => el("li", "", `${item.id || "当前视频"} · ${item.reason || "处理未完成"}`)));
  $("#yt-failures").hidden = !failures.length;
  const box = $("#yt-log"), scroll = box.scrollTop;
  box.replaceChildren(); box.dataset.fresh = "1";
  if (own) (snap.logs || []).forEach(appendYouTubeLog);
  if (previousRun === snap.run_id && !$("#yt-log-follow").checked) box.scrollTop = scroll;
  if (own && snap.run_id && !snap.running && ytFinishedRun !== snap.run_id) {
    ytFinishedRun = snap.run_id;
    refreshYouTubeRecords();
    refreshYouTubeCollections();
    refreshYouTubeQueues();
  }
  updateYouTubeControls();
}

function syncYouTube() {
  if (ytSync) return ytSync;
  const version = ytStateVersion;
  ytSync = (async () => {
    const res = await fetch("/api/tasks?platform=youtube");
    const data = await res.json();
    if (version !== ytStateVersion) return;
    if (!res.ok) throw new Error(errorText(data.detail, "YouTube 状态读取失败"));
    showYouTubeSnapshot(data);
  })().catch(err => {
    if (version !== ytStateVersion) return;
    ytKnown = false;
    $("#yt-status").textContent = "YouTube 状态未知，请刷新后操作";
    loadErrors.set("youtube", err.message || "YouTube 状态读取失败");
    updateYouTubeControls(); renderConnection();
  }).finally(() => {
    ytSync = null;
    if (version !== ytStateVersion && taskStateKnown) return syncYouTube();
  });
  return ytSync;
}

async function runYouTubeAction(action) {
  const button = $(action === "start" ? "#yt-start" : action === "resume" ? "#yt-resume" : "#yt-stop");
  if (button.disabled) return;
  let url = "/api/youtube/tasks", payload = {};
  if (action === "resume") url += "/" + encodeURIComponent(ytRecord.id) + "/resume";
  else if (action === "stop") url = "/api/tasks/stop?platform=youtube";
  else {
    payload = { url: $("#yt-url").value.trim(), artifact_dir: $("#yt-artifact-dir")?.value.trim() || undefined, force: !!$("#yt-force").checked, no_subtitle: !!$("#yt-nosub").checked };
    if ($("#yt-model").value.trim()) payload.model = $("#yt-model").value.trim();
    if ($("#yt-language").value.trim()) payload.language = $("#yt-language").value.trim();
  }
  ytBusy = true;
  ++ytHistoryRequest;
  updateYouTubeControls();
  youtubeMessage(action === "stop" ? "正在请求安全停止…" : "正在启动视频任务…");
  let message = "", failed = false, responseKnown = false;
  try {
    const res = await fetch(url, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload) });
    const data = await res.json();
    responseKnown = true;
    if (!res.ok) throw new Error(errorText(data.detail, "YouTube 操作失败"));
    if (data.record) {
      ytRecord = data.record;
      await refreshYouTubeRecords();
      $("#yt-record-select").value = data.record.id;
      ytRecord = data.record;
      showYouTubeRecord();
    }
    message = action === "stop" ? "已请求停止，等待当前步骤安全结束。" : "任务已提交，可在“执行与监控”区查看进度。";
  } catch (err) {
    failed = true;
    message = responseKnown ? err.message || "YouTube 操作失败，请检查当前状态。" : "请求结果未确认，请刷新状态与历史后再操作。";
  } finally {
    if (taskSync) await taskSync;
    await syncTask();
    await refreshYouTubeRecords();
    ytBusy = false;
    updateYouTubeControls();
    youtubeMessage(message, failed);
    if (!failed && action !== "stop" && !$("#tab-youtube").hidden) $("#yt-monitor-heading").scrollIntoView?.({ block: "start" });
  }
}

function initYouTube() {
  $("#yt-queue-start").addEventListener("click", () => runYouTubeQueue("start"));
  $("#yt-queue-resume").addEventListener("click", () => runYouTubeQueue("resume"));
  $("#yt-queue-retry").addEventListener("click", () => runYouTubeQueue("retry"));
  $("#yt-queue-abandon").addEventListener("click", () => runYouTubeQueue("abandon"));
  $("#yt-queue-load").addEventListener("click", () => loadYouTubeQueue());
  $("#yt-queue-select").addEventListener("change", () => { ++ytQueueRequest; ytQueue = null; ytQueueRevision = ""; showYouTubeQueue(); });
  for (const id of ["yt-model", "yt-language", "yt-force", "yt-nosub"]) $("#" + id).addEventListener("input", updateYouTubeControls);
  $("#yt-collection-url").addEventListener("input", updateYouTubeControls);
  $("#yt-collection-select").addEventListener("change", () => { ++ytCollectionRequest; ytCollection = null; ytCollectionRevision = ""; showYouTubeCollection(); });
  $("#yt-collection-start").addEventListener("click", () => runYouTubeCollection(false));
  $("#yt-collection-resume").addEventListener("click", () => runYouTubeCollection(true));
  $("#yt-collection-load").addEventListener("click", () => loadYouTubeCollection());
  $("#yt-url").addEventListener("input", () => {
    ytPreviewInput = null;
    $("#yt-preview-result").hidden = true;
    youtubeMessage("");
    updateYouTubeControls();
  });
  $("#yt-record-select").addEventListener("change", () => {
    ++ytHistoryRequest;
    ytRecord = null;
    showYouTubeRecord();
  });
  $("#yt-preview").addEventListener("click", previewYouTube);
  $("#yt-load-record").addEventListener("click", loadYouTubeRecord);
  $("#yt-start").addEventListener("click", () => runYouTubeAction("start"));
  $("#yt-resume").addEventListener("click", () => runYouTubeAction("resume"));
  $("#yt-stop").addEventListener("click", () => runYouTubeAction("stop"));
  $("#yt-refresh").addEventListener("click", async () => { await syncTask(); await refreshYouTubeRecords(); await refreshYouTubeCollections(); await refreshYouTubeQueues(); if (ytCollection) await loadYouTubeCollection(); if (ytQueue) await loadYouTubeQueue(); });
  $("#yt-log-follow").addEventListener("change", () => {
    if ($("#yt-log-follow").checked) $("#yt-log").scrollTop = $("#yt-log").scrollHeight;
  });
}

function youtubeCollectionProgress(record) {
  const items = record.items || [];
  const count = kind => record[kind + "_count"] ?? items.filter(item => item.classification === kind).length;
  return `已发现 ${record.item_count ?? items.length} 条 · 普通 ${count("ordinary")} / 排除 ${count("excluded")} / 未确认 ${count("unknown")}`;
}

function showYouTubeCollection() {
  const record = ytCollection;
  const detail = $("#yt-collection-detail"), list = $("#yt-collection-items");
  list.replaceChildren();
  detail.hidden = !record;
  if (!record) {
    $("#yt-collection-summary").textContent = "清单逐页保存；停止或重启后可手动继续。到达本轮上限不代表全部采集完成。";
    updateYouTubeControls(); return;
  }
  const gaps = Array.isArray(record.gaps) ? record.gaps.length : record.gaps;
  $("#yt-collection-summary").textContent = `${record.title || record.url || record.source?.url || "来源清单"} · ${youtubeStatusLabels[record.status] || record.status}
`
    + youtubeCollectionProgress(record) + ` · 已观察 ${record.pages || 0} 页
`
    + (record.listing_complete ? "列举：已确认自然末页" : "列举：尚未完整") + " · "
    + (record.classification_complete ? "类型：核验完成" : "类型：仍有待核验项")
    + (record.complete ? " · 来源清单完整（转写进度见批量任务）" : " · 来源清单尚未完整")
    + (gaps || record.missing_count ? `
仍有来源缺口${record.missing_count ? `，本轮未重见旧条目 ${record.missing_count} 条` : ""}；已保存条目继续保留。` : "")
    + (record.message ? `
${record.message}` : "");
  const items = record.items || [];
  $("#yt-collection-items-label").textContent = `查看已保存条目（${record.item_count ?? items.length} 条${items.length > 200 ? "，显示前 200 条" : ""}）`;
  if (!items.length) list.appendChild(el("li", "hint", "尚未取得视频条目；不会将空结果标为完整清单。"));
  items.slice(0, 200).forEach(item => {
    const row = el("li");
    const title = item.title || item.video_id || item.id || "未知视频";
    const link = el(/^[A-Za-z0-9_-]{11}$/.test(item.video_id || "") ? "a" : "span", "", title);
    if (link.tagName === "A") {
      link.href = "https://www.youtube.com/watch?v=" + item.video_id;
      link.target = "_blank"; link.rel = "noopener noreferrer";
    }
    row.appendChild(link);
    const reasons = { video_not_live: "", unchecked: "等待元信息核验", short_or_live: "Shorts、直播或回放不在普通视频范围", unknown_type: "暂时无法确认视频类型", metadata_error: "元信息核验失败，可稍后继续" };
    const reason = reasons[item.reason] ?? item.reason;
    row.appendChild(el("span", "hint", `${({ ordinary: "普通视频", excluded: "已排除", unknown: "待确认" })[item.classification] || "待确认"}${reason ? " · " + reason : ""}`));
    list.appendChild(row);
  });
  updateYouTubeControls();
}

async function refreshYouTubeCollections() {
  const request = ++ytCollectionsRequest;
  try {
    const res = await fetch("/api/youtube/collections");
    const data = await res.json();
    if (request !== ytCollectionsRequest) return;
    if (!res.ok) throw new Error(errorText(data.detail, "YouTube 清单读取失败"));
    ytCollections = data.records || []; ytCollectionsKnown = true;
    queueReviewRender();
    const select = $("#yt-collection-select"), selected = select.value;
    select.replaceChildren(el("option", "", "选择来源清单")); select.firstElementChild.value = "";
    ytCollections.forEach(record => {
      const option = el("option", "", `${youtubeStatusLabels[record.status] || record.status} · ${record.title || record.url || record.source?.url || "来源清单"} · ${record.id.slice(-8)}`);
      option.value = record.id; select.appendChild(option);
    });
    select.value = ytCollections.some(record => record.id === selected) ? selected : "";
    if (ytCollection && ytCollection.id === select.value) {
      const latest = ytCollections.find(record => record.id === select.value);
      if (latest.updated_at >= ytCollection.updated_at) ytCollection = { ...ytCollection, ...latest };
      showYouTubeCollection();
    } else if (ytCollection && !select.value) {
      ++ytCollectionRequest; ytCollection = null; showYouTubeCollection();
    }
    clearLoadError("youtube-collections");
  } catch (err) {
    if (request !== ytCollectionsRequest) return;
    ytCollectionsKnown = false;
    loadErrors.set("youtube-collections", err.message || "YouTube 清单读取失败"); renderConnection();
  }
  updateYouTubeControls();
}

async function loadYouTubeCollection(quiet = false) {
  const id = $("#yt-collection-select").value;
  if (!id || (!quiet && ytBusy)) return;
  const request = ++ytCollectionRequest;
  if (!quiet) { ytCollection = null; showYouTubeCollection(); $("#yt-collection-summary").textContent = "正在读取来源清单…"; }
  try {
    const res = await fetch("/api/youtube/collections/" + encodeURIComponent(id));
    const data = await res.json();
    if (request !== ytCollectionRequest || $("#yt-collection-select").value !== id) return;
    if (!res.ok) throw new Error(errorText(data.detail, "来源清单载入失败"));
    if (ytCollection?.id === id && data.record.updated_at < ytCollection.updated_at) return;
    ytCollection = data.record; showYouTubeCollection();
  } catch (err) {
    if (request !== ytCollectionRequest || $("#yt-collection-select").value !== id) return;
    ytCollection = null; showYouTubeCollection();
    $("#yt-collection-summary").textContent = err.message || "来源清单载入失败，请重试";
  }
}

async function runYouTubeCollection(resume) {
  if ($(resume ? "#yt-collection-resume" : "#yt-collection-start").disabled) return;
  const url = "/api/youtube/collections" + (resume ? "/" + encodeURIComponent(ytCollection.id) + "/resume" : "");
  const payload = resume ? {} : { url: $("#yt-collection-url").value.trim() };
  ytBusy = true; ++ytCollectionRequest; ++ytCollectionsRequest; updateYouTubeControls();
  let message = "", failed = false, known = false;
  $("#yt-collection-message").textContent = "正在提交采集任务…";
  try {
    const res = await fetch(url, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload) });
    const data = await res.json(); known = true;
    if (!res.ok) throw new Error(errorText(data.detail, "清单采集未启动"));
    await refreshYouTubeCollections();
    if (data.record) {
      $("#yt-collection-select").value = data.record.id;
      ytCollection = data.record; showYouTubeCollection();
    }
    message = "采集任务已提交；仅保存来源清单，不会启动视频转写。";
  } catch (err) {
    failed = true;
    message = known ? err.message || "清单采集未启动" : "请求结果未确认，请刷新状态与历史后再操作。";
  } finally {
    if (taskSync) await taskSync;
    await syncTask(); await refreshYouTubeCollections();
    if (ytCollection) await loadYouTubeCollection(true);
    ytBusy = false; updateYouTubeControls();
    $("#yt-collection-message").textContent = message;
    $("#yt-collection-message").className = "form-msg" + (failed ? " err" : "");
    if (!failed && !$("#tab-youtube").hidden) $("#yt-monitor-heading").scrollIntoView?.({ block: "start" });
  }
}

function showYouTubeQueueStart() {
  const record = ytCollection;
  const settings = `${$("#yt-model").value.trim() || savedConfig.asr_model || "保存的模型"} · ${$("#yt-language").value.trim() || savedConfig.language || "保存的语言"} · ${$("#yt-nosub").checked || savedConfig.prefer_subtitle === false ? "本地转写" : "字幕优先"}${$("#yt-force").checked ? " · 强制处理已有成品" : ""}`;
  $("#yt-queue-start-summary").textContent = record
    ? `${record.title || "选中清单"}：普通 ${record.ordinary_count || 0} 条，排除 ${record.excluded_count || 0} 条，未确认 ${record.unknown_count || 0} 条。
本次设置：${settings}。
`
      + (!record.complete || record.unknown_count ? "须先完成清单与类型核验。" : !record.ordinary_count ? "没有可处理的普通视频。" : ytQueues.some(queue => queue.has_unfinished) ? "已有未结束的批量任务，请在下方载入后继续、重试，或结束并保留记录。" : "点击后冻结这份清单与设置，串行转写普通视频；排除项不计作转写成功。")
    : "先载入已完整核验的来源清单。";
}

function youtubeQueueProgress(queue) {
  return `总计 ${queue.total || 0} · 已完成 ${queue.processed || 0} · 成功 ${queue.success_count || 0} / 跳过 ${queue.skipped_count || 0} / 失败 ${queue.failed_count || 0} / 待处理 ${queue.pending_count || 0}`
    + (queue.repair_count ? ` · 缺件待修 ${queue.repair_count}` : "")
    + (queue.batch_total ? ` · 第 ${queue.batch_index || 1}/${queue.batch_total} 批（每批最多 100 条）` : "");
}

function showYouTubeQueue() {
  if (!ytQueue) $("#yt-queue-summary").textContent = "整份清单按顺序串行处理，每批最多 100 条。任务重启后等待手动继续。";
  else {
    const cfg = ytQueue.config || {}, options = ytQueue.run_options || {};
    $("#yt-queue-summary").textContent = `${ytQueue.title || "清单批量任务"} · ${youtubeStatusLabels[ytQueue.status] || ytQueue.status} · 队列尾号 ${ytQueue.id.slice(-8)}
`
      + youtubeQueueProgress(ytQueue) + `
来源共 ${ytQueue.source_total || ytQueue.total || 0} 条，排除 ${ytQueue.excluded_count || 0} 条；排除项不计作成功。`
      + `
原设置：${options.model || cfg.asr_model || "任务已保存模型"} · ${options.language || cfg.language || "任务已保存语言"} · ${options.no_subtitle || cfg.prefer_subtitle === false ? "本地转写" : "字幕优先"}${options.force ? " · 强制处理" : ""}`
      + (ytQueue.failed_count ? "\n请先只重试失败项；重试完成后再手动继续剩余视频。" : "")
      + (ytQueues.some(queue => queue.has_unfinished && queue.id !== ytQueue.id) ? "\n另有未结束的批量任务，请先完成或结束该任务，再恢复当前任务。" : "")
      + (ytQueue.message ? "\n" + ytQueue.message : "");
  }
  updateYouTubeControls();
}

async function refreshYouTubeQueues() {
  const request = ++ytQueuesRequest;
  try {
    const res = await fetch("/api/youtube/queues"), data = await res.json();
    if (request !== ytQueuesRequest) return;
    if (!res.ok) throw new Error(errorText(data.detail, "YouTube 批量历史读取失败"));
    if (!Array.isArray(data.records)) throw new Error("YouTube 批量历史响应不完整，请刷新重试");
    ytQueues = data.records; ytQueuesKnown = true;
    queueReviewRender();
    const select = $("#yt-queue-select"), selected = select.value;
    select.replaceChildren(el("option", "", "选择批量任务")); select.firstElementChild.value = "";
    ytQueues.forEach(queue => {
      const option = el("option", "", `${youtubeStatusLabels[queue.status] || queue.status} · ${queue.title || "清单批量任务"} · ${queue.total || 0} 条 · ${queue.id.slice(-8)}`);
      option.value = queue.id; select.appendChild(option);
    });
    select.value = ytQueues.some(queue => queue.id === selected) ? selected : "";
    if (ytQueue && ytQueue.id === select.value) {
      const latest = ytQueues.find(queue => queue.id === select.value);
      if (latest.updated_at >= ytQueue.updated_at) ytQueue = { ...ytQueue, ...latest };
      showYouTubeQueue();
    } else if (ytQueue && !select.value) { ++ytQueueRequest; ytQueue = null; showYouTubeQueue(); }
    clearLoadError("youtube-queues");
  } catch (err) {
    if (request !== ytQueuesRequest) return;
    ytQueuesKnown = false; loadErrors.set("youtube-queues", err.message || "YouTube 批量历史读取失败"); renderConnection();
  }
  updateYouTubeControls();
}

async function loadYouTubeQueue(quiet = false) {
  const id = $("#yt-queue-select").value;
  if (!id || (!quiet && ytBusy)) return;
  const request = ++ytQueueRequest;
  if (!quiet) { ytQueue = null; showYouTubeQueue(); $("#yt-queue-summary").textContent = "正在读取批量任务…"; }
  try {
    const res = await fetch("/api/youtube/queues/" + encodeURIComponent(id)), data = await res.json();
    if (request !== ytQueueRequest || $("#yt-queue-select").value !== id) return;
    if (!res.ok) throw new Error(errorText(data.detail, "批量任务载入失败"));
    if (ytQueue?.id === id && data.record.updated_at < ytQueue.updated_at) return;
    ytQueue = data.record; showYouTubeQueue();
  } catch (err) {
    if (request !== ytQueueRequest || $("#yt-queue-select").value !== id) return;
    ytQueue = null; showYouTubeQueue(); $("#yt-queue-summary").textContent = err.message || "批量任务载入失败";
  }
}

async function runYouTubeQueue(action) {
  if ($("#yt-queue-" + action).disabled) return;
  let url = "/api/youtube/queues/" + encodeURIComponent(ytQueue?.id || "") + "/" + action, payload = {};
  if (action === "start") {
    url = "/api/youtube/collections/" + encodeURIComponent(ytCollection.id) + "/start";
    payload = { artifact_dir: $("#yt-queue-artifact-dir")?.value.trim() || undefined, force: !!$("#yt-force").checked, no_subtitle: !!$("#yt-nosub").checked };
    if ($("#yt-model").value.trim()) payload.model = $("#yt-model").value.trim();
    if ($("#yt-language").value.trim()) payload.language = $("#yt-language").value.trim();
  }
  ytBusy = true; ++ytQueueRequest; ++ytQueuesRequest; updateYouTubeControls();
  $("#yt-queue-message").textContent = action === "abandon" ? "正在结束并保留批量任务记录…" : "正在提交批量任务…";
  let message = "", failed = false, known = false;
  try {
    const res = await fetch(url, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload) });
    const data = await res.json(); known = true;
    if (!res.ok) throw new Error(errorText(data.detail, "批量任务操作失败"));
    await refreshYouTubeQueues();
    if (data.record) { $("#yt-queue-select").value = data.record.id; ytQueue = data.record; showYouTubeQueue(); }
    message = action === "abandon" ? "已结束本次批量任务，记录、音频与稿件均保留。可开始新队列，也可稍后载入此记录继续或重试。"
      : action === "retry" ? "只重试失败项；结束后可手动继续剩余视频。" : "批量任务已提交，进度与停止按钮见下方监控区。";
  } catch (err) {
    failed = true; message = known ? err.message || "批量任务操作失败" : "请求结果未确认，请刷新状态与历史后再操作。";
  } finally {
    if (taskSync) await taskSync;
    await syncTask(); await refreshYouTubeQueues();
    if (ytQueue) await loadYouTubeQueue(true);
    ytBusy = false; updateYouTubeControls();
    $("#yt-queue-message").textContent = message; $("#yt-queue-message").className = "form-msg" + (failed ? " err" : "");
    if (!failed && action !== "abandon" && !$("#tab-youtube").hidden) $("#yt-monitor-heading").scrollIntoView?.({ block: "start" });
  }
}
