"use strict";

const reviewPlatforms = { run: "B站", douyin: "抖音", youtube: "YouTube", xiaoetong: "小鹅通" };
const reviewFields = {
  run: ["r-urls", "btn-preview", "r-browser-url"],
  douyin: ["dy-urls", "dy-preview", "dy-collection-url"],
  youtube: ["yt-url", "yt-preview", "yt-collection-url"],
  xiaoetong: ["xe-url", "xe-preview", "xe-collection-url"],
};
const reviewOptions = {
  run: ["r-model", "r-language", "r-limit", "r-force", "r-nosub"],
  douyin: ["dy-model", "dy-language", "dy-force"],
  youtube: ["yt-model", "yt-language", "yt-force", "yt-nosub"],
  xiaoetong: ["xe-model", "xe-language", "xe-force"],
};

let reviewBilibili = {}, reviewRenderQueued = false, reviewSignature = "";
const expandedReviews = new Map();

function queueReviewRender() {
  if (reviewRenderQueued || $("#tab-workbench").hidden) return;
  reviewRenderQueued = true;
  queueMicrotask(() => {
    reviewRenderQueued = false;
    if (!$("#tab-workbench").hidden) renderReview();
  });
}

function openReviewPlatform(platform, target) {
  if (platform === "run" && runPlatform !== "bilibili") selectRunPlatform("bilibili");
  showTab(platform);
  const node = $("#" + target);
  for (let parent = node.parentElement; parent; parent = parent.parentElement) {
    if (parent.tagName === "DETAILS") parent.open = true;
  }
  if (!node.matches("button,input,select,textarea,a[href]")) node.tabIndex = -1;
  node.scrollIntoView({ block: "nearest" });
  node.focus({ preventScroll: true });
}

function reviewHistory(platform, records, select, load, kind, statuses = {}) {
  return records.map(record => {
    const counts = [
      record.failed_count ? `${record.failed_count} 条失败` : "",
      record.pending_count ? `${record.pending_count} 条待处理` : "",
    ].filter(Boolean).join(" · ");
    const doneBatches = record.completed_batches?.length;
    const done = ["done", "success", "skipped"].includes(record.status) ||
      (platform === "run" && record.list_complete && record.total_batches > 0 && doneBatches === record.total_batches);
    const progress = Number.isInteger(record.processed) && record.total ? `${record.processed} / ${record.total}`
      : kind === "清单" && Number.isInteger(record.item_count) ? `${record.item_count} 条`
      : record.list_complete && record.total_batches && (platform === "run" || done) ? `${doneBatches} / ${record.total_batches} 批`
      : record.item_count ? `${record.item_count} 条` : "—";
    return {
      platform, kind, progress, key: record.id, updated: record.updated_at,
      title: record.title || record.target?.title || record.source_label || record.target?.video_id ||
        record.source?.key || record.source?.column_id || record.source_id || kind,
      status: counts || (done ? "已完成" : statuses[record.status] || (kind === "清单" ? record.complete ? "已核验" : "已保存" : "已保存")),
      alert: !!record.failed_count || ["error", "failed", "done_with_failures"].includes(record.status),
      open() {
        const field = $("#" + select);
        const button = $("#" + load);
        openReviewPlatform(platform, select);
        if (field.disabled) return;
        field.value = record.id;
        field.dispatchEvent(new Event("change", { bubbles: true }));
        if (!button.disabled) button.click();
      },
    };
  });
}

function reviewCurrent(platform, snapshot, monitor) {
  const running = snapshot.running && (snapshot.running_platform || snapshot.platform) === (platform === "run" ? "bilibili" : platform);
  const collecting = snapshot.browser_collecting || snapshot.collection_collecting || ["collection", "access"].includes(snapshot.operation);
  const failed = snapshot.failed_count || 0;
  const pending = snapshot.pending_count || 0;
  const deferred = !running && ["run", "douyin"].includes(platform) && (pending || failed || snapshot.resumable);
  if (!running && !deferred) return [];
  const progress = snapshot.batch_total_items ? `${snapshot.batch_completed_items} / ${snapshot.batch_total_items}`
    : pending ? `${pending} 条待处理` : "—";
  const messages = [failed ? `${failed} 条失败` : "", pending && snapshot.batch_total_items ? `${pending} 条待转` : ""].filter(Boolean);
  const status = running ? snapshot.status === "stopping" ? "正在停止" : "进行中"
    : snapshot.request_policy?.paused ? "访问暂停" : messages.join(" · ") || (snapshot.list_incomplete ? "清单未完成" : "待继续");
  const history = platform === "run" ? taskRecords.find(record => record.id === snapshot.batch_record_id)
    : platform === "douyin" ? dyRecords.find(record => record.id === snapshot.record_id) : null;
  const sourceItems = history && snapshot.browser_list?.record_id === history.id ? snapshot.browser_list.items || [] : [];
  const titles = new Map(sourceItems.map(item => [item.bvid, item.title]));
  const problems = deferred ? (snapshot.failed_items || []).slice(0, 4).map(item => {
    const id = item.id || item.bvid;
    return [titles.get(id) || id, item.reason || "失败"];
  }) : [];
  const waiting = deferred ? (snapshot.pending_items || []).slice(0, 4).map(id => titles.get(id) || id) : [];
  return [{
    platform, updated: Infinity, key: "current-" + platform,
    title: history?.source_label || (running ? collecting ? "当前取源任务" : "当前转写任务" : "上次转写批次"),
    kind: collecting && running ? "取源" : "转写", progress, status, alert: !!failed,
    detail: deferred ? { problems, waiting, failed, pending, hasMore: failed > problems.length || pending > waiting.length } : null,
    ratio: snapshot.batch_total_items ? Math.round(100 * snapshot.batch_completed_items / snapshot.batch_total_items) : null,
    libraryKeys: snapshot.whole_season_total && sourceItems.length === snapshot.whole_season_total ? Array.from(titles.keys()) : [],
    historyKey: history?.id,
    open: () => openReviewPlatform(platform, monitor),
  }];
}

function reviewDetails(row, button) {
  const line = el("tr", "review-detail");
  const cell = el("td");
  cell.colSpan = 5;
  const key = row.key;
  line.id = key + "-details";
  line.hidden = !(expandedReviews.get(key) ?? true);
  button.setAttribute("aria-controls", line.id);
  button.setAttribute("aria-expanded", String(!line.hidden));
  button.addEventListener("click", () => {
    line.hidden = !line.hidden;
    expandedReviews.set(key, !line.hidden);
    button.setAttribute("aria-expanded", String(!line.hidden));
  });
  const entries = [
    ...row.detail.problems.map(([title, reason]) => [title, reason, "review-alert"]),
    ...row.detail.waiting.map(title => [title, "待转写", ""]),
  ];
  for (const [title, status, style] of entries) {
    const item = el("div", "review-detail-item");
    item.append(el("span", "", title), el("span", style, status));
    cell.append(item);
  }
  if (row.detail.hasMore) cell.append(el("p", "hint", "其余条目在任务详情中查看。"));
  const actions = el("div", "review-detail-actions");
  const retryId = row.platform === "run" ? "btn-retry" : "dy-retry";
  const resumeId = row.platform === "run" ? "btn-resume" : "dy-resume";
  for (const [label, id, relevant] of [["重试失败项", retryId, row.detail.failed], ["继续任务", resumeId, row.detail.pending || !entries.length]]) {
    if (!relevant) continue;
    const action = el("button", "mini", label);
    action.disabled = $("#" + id).disabled;
    action.addEventListener("click", () => {
      row.open();
      const original = $("#" + id);
      if (!original.disabled) original.click();
    });
    actions.append(action);
  }
  const details = el("button", "review-open mini", "任务详情 →");
  details.addEventListener("click", row.open);
  actions.append(details);
  if (row.libraryKeys.length) {
    const library = el("button", "review-open mini", "本合集稿件 →");
    library.addEventListener("click", () => {
      reviewLibraryKeys = new Set(row.libraryKeys);
      $("#review-library-title").textContent = row.title;
      $("#review-library-scope").hidden = false;
      activeUp = null;
      $("#lib-platform").value = "all";
      $("#lib-search").value = "";
      showTab("library", { collection: true });
      $("#review-clear-library").focus();
    });
    actions.append(library);
  }
  cell.append(actions);
  line.append(cell);
  return line;
}

function renderReview() {
  const platform = $("#review-filter").value;
  const query = $("#review-search").value.toLowerCase().trim();
  const current = [
    ...reviewCurrent("run", reviewBilibili, "monitor-heading"),
    ...reviewCurrent("douyin", dySnapshot, "dy-monitor-heading"),
    ...reviewCurrent("youtube", ytSnapshot, "yt-monitor-heading"),
    ...reviewCurrent("xiaoetong", xeSnapshot, "xe-monitor-heading"),
  ];
  const covered = new Set(current.map(row => row.historyKey).filter(Boolean));
  const rows = [
    ...current,
    ...reviewHistory("run", taskRecords, "task-record-select", "btn-load-record", "批次"),
    ...reviewHistory("douyin", dyRecords, "dy-record-select", "dy-load-record", "转写", douyinStatusLabels),
    ...reviewHistory("douyin", dyCollections, "dy-collection-select", "dy-collection-load", "清单"),
    ...reviewHistory("youtube", ytRecords, "yt-record-select", "yt-load-record", "单视频", youtubeStatusLabels),
    ...reviewHistory("youtube", ytCollections, "yt-collection-select", "yt-collection-load", "清单", youtubeStatusLabels),
    ...reviewHistory("youtube", ytQueues, "yt-queue-select", "yt-queue-load", "队列", youtubeStatusLabels),
    ...reviewHistory("xiaoetong", xeRecords, "xe-record-select", "xe-load-record", "单课", xiaoetongStatusLabels),
    ...reviewHistory("xiaoetong", xeCollections, "xe-collection-select", "xe-collection-load", "清单", xiaoetongStatusLabels),
    ...reviewHistory("xiaoetong", xeQueues, "xe-queue-select", "xe-queue-load", "队列", xiaoetongStatusLabels),
  ].filter(row => !covered.has(row.key) && (platform === "all" || platform === row.platform) &&
    [row.title, row.key, row.kind, row.status, reviewPlatforms[row.platform]].join(" ").toLowerCase().includes(query))
    .sort((left, right) => right.updated - left.updated);
  const signature = JSON.stringify([rows, ...["btn-retry", "btn-resume", "dy-retry", "dy-resume"].map(id => $("#" + id).disabled)]);
  if (reviewSignature !== signature) {
    reviewSignature = signature;
    const focused = $("#review-rows").contains(document.activeElement) ? document.activeElement.dataset.taskKey : null;
    const buttons = new Map();
    $("#review-rows").replaceChildren(...rows.flatMap(row => {
      const line = el("tr");
      const title = el("th", "", row.title);
      title.scope = "row";
      const action = el("td");
      const button = el("button", "review-open", row.detail ? "待办 ▾" : "查看 →");
      button.type = "button";
      button.dataset.taskKey = `${row.platform}:${row.kind}:${row.key}`;
      button.setAttribute("aria-label", `查看 ${row.title}（${reviewPlatforms[row.platform]}）`);
      if (!row.detail) button.addEventListener("click", row.open);
      buttons.set(button.dataset.taskKey, button);
      action.append(button);
      const progress = el("td", "review-progress", row.progress);
      if (Number.isFinite(row.ratio)) {
        const meter = el("progress");
        meter.value = row.ratio;
        meter.max = 100;
        meter.setAttribute("aria-hidden", "true");
        progress.append(meter);
      }
      line.append(title, el("td", "", `${reviewPlatforms[row.platform]} · ${row.kind}`),
        progress, el("td", row.alert ? "review-alert" : "", row.status), action);
      return row.detail ? [line, reviewDetails(row, button)] : [line];
    }));
    if (focused) (buttons.get(focused) || $("#review-search")).focus({ preventScroll: true });
  }
  const empty = $("#review-empty");
  empty.hidden = !!rows.length;
  empty.textContent = loadingWorkbench ? "正在读取任务…" : loadErrors.size ? "部分数据读取失败，请重试连接。"
    : query || platform !== "all" ? "没有符合筛选条件的任务。" : "还没有任务。点击「新建转写」添加视频或合集。";
}

function reviewSource(line) {
  if (/^BV[0-9A-Za-z]{10}$/.test(line)) return { platform: "run" };
  const links = line.match(/https?:\/\/[^\s<>"“”]+/gi);
  if (links?.length !== 1) return null;
  const raw = links[0].replace(/[，。；！、）)\]}]+$/, "");
  let url;
  try { url = new URL(raw); } catch { return null; }
  if (url.username || url.password || url.port) return null;
  const host = url.hostname;
  const path = url.pathname;
  if (host === "space.bilibili.com" && raw === line) return { platform: "run", collection: true };
  if (/^(?:(?:www|m)\.)?bilibili\.com$|^b23\.tv$/.test(host) && raw === line) return { platform: "run" };
  if (/^(?:(?:www|v|jingxuan)\.)?douyin\.com$|^www\.iesdouyin\.com$/.test(host)) {
    return { platform: "douyin", collection: raw === line && /^\/(?:user|collection)\//.test(path) };
  }
  if (/^(?:(?:www|m)\.)?youtube\.com$|^youtu\.be$/.test(host) && raw === line) {
    return { platform: "youtube", collection: /^\/(?:@|channel\/|playlist(?:\/|$))/.test(path) };
  }
  if (/^app[a-z0-9]+\.h5\.xiaoeknow\.com$/.test(host) && raw === line) {
    return { platform: "xiaoetong", collection: path.startsWith("/p/course/column/") };
  }
  return null;
}

function updateReviewOptions() {
  for (const [platform, [modelId, languageId]] of Object.entries(reviewOptions)) {
    const config = (platform === "run" ? selectedTaskRecord?.config
      : platform === "douyin" ? dyRecord?.config : null) || savedConfig;
    const model = $("#" + modelId).value.trim() || config.asr_model;
    const language = $("#" + languageId).value.trim() || config.language;
    $("#review-options-" + platform).textContent = model && language
      ? ` · ${model} / ${language === "auto" ? "自动识别语言" : language}` : "";
  }
}

function submitReviewIntake(event) {
  event.preventDefault();
  const input = $("#review-input");
  const error = $("#review-input-error");
  const fail = text => {
    error.textContent = text;
    error.hidden = false;
    input.setAttribute("aria-invalid", "true");
    input.focus();
  };
  const lines = input.value.split(/\r?\n/).map(line => line.trim()).filter(Boolean);
  if (!lines.length) return fail("请粘贴视频或合集链接。");
  if (lines.length > 100 || new TextEncoder().encode(lines.join("\n")).length > 32768) return fail("每次最多 100 条，总长度不超过 32 KiB。");
  const sources = lines.map(line => line.length <= 2048 ? reviewSource(line) : null);
  const invalid = sources.indexOf(null);
  if (invalid !== -1) return fail(`无法识别第 ${invalid + 1} 条。请检查链接，或从「平台操作」进入对应页面。`);
  const { platform, collection } = sources[0];
  if (sources.some(source => source.platform !== platform)) return fail("请按平台分开提交。");
  if (lines.length > 1 && (sources.some(source => source.collection) || ["youtube", "xiaoetong"].includes(platform))) {
    return fail("此入口每次接受一个合集或单视频链接。批量任务可在平台页面配置。");
  }
  const [single, preview, list] = reviewFields[platform];
  const field = $("#" + (collection ? list : single));
  if (field.disabled || !taskStateKnown || !configReady || taskBusy) return fail("任务状态未就绪或已有任务运行，当前输入已保留。");
  const replace = field.value && field.value !== lines.join("\n");
  const resetBilibili = platform === "run" && !collection && (selectedTaskRecord || $("#r-bvids").value.trim() || $("#r-mid").value.trim());
  const changedOptions = !collection && [...reviewOptions[platform], ({ run: "r-artifact-dir", douyin: "dy-single-artifact-dir", youtube: "yt-artifact-dir", xiaoetong: "xe-artifact-dir" })[platform]].map(id => $("#" + id)).filter(Boolean)
    .filter(node => node.type === "checkbox" ? node.checked : !!node.value);
  if ((replace || resetBilibili || changedOptions?.length) &&
      !window.confirm(`用本次输入替换${reviewPlatforms[platform]}的当前草稿？已保存的任务和稿件会保留。`)) return;
  if (resetBilibili) {
    $("#task-record-select").value = "";
    loadTaskRecord("");
  }
  for (const node of changedOptions || []) {
    if (node.type === "checkbox") node.checked = false;
    else node.value = "";
  }
  field.value = lines.join("\n");
  field.dispatchEvent(new Event("input", { bubbles: true }));
  if (platform === "run") updateBrowserControls();
  if (platform === "youtube") updateYouTubeControls();
  if (platform === "xiaoetong") updateXiaoetongControls();
  $("#review-intake").close();
  openReviewPlatform(platform, field.id);
  if (!collection) $("#" + preview).click();
  input.value = "";
}

function initReview() {
  for (const [model, language] of Object.values(reviewOptions)) {
    $("#" + model).addEventListener("change", updateReviewOptions);
    $("#" + language).addEventListener("change", updateReviewOptions);
  }
  $("#review-filter").addEventListener("change", renderReview);
  $("#review-search").addEventListener("input", renderReview);
  $("#review-new").addEventListener("click", () => {
    $("#review-platform-menu").open = false;
    $("#review-intake").showModal();
    $("#review-input").focus();
  });
  $("#review-close").addEventListener("click", () => $("#review-intake").close());
  $("#review-guide").addEventListener("click", () => {
    showTab("guide");
    $("#review-back").focus();
  });
  $("#review-clear-library").addEventListener("click", () => {
    reviewLibraryKeys = null;
    $("#review-library-scope").hidden = true;
    renderLibrary();
    $("#lib-search").focus();
  });
  $("#review-back").addEventListener("click", () => {
    const page = $("#tab-guide").hidden ? "workbench" : "config";
    showTab(page);
    $("#tab-button-" + page).focus();
  });
  $$("[data-review-platform]").forEach(button => button.addEventListener("click", () => {
    $("#review-platform-menu").open = false;
    openReviewPlatform(button.dataset.reviewPlatform, reviewFields[button.dataset.reviewPlatform][0]);
  }));
  $("#review-intake-form").addEventListener("submit", submitReviewIntake);
  $("#review-input").addEventListener("input", () => {
    $("#review-input-error").hidden = true;
    $("#review-input").removeAttribute("aria-invalid");
  });
}
