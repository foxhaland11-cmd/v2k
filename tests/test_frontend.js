"use strict";

// Run the real browser script with small DOM/network doubles; this is not visual QA.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const root = path.resolve(__dirname, "..");
const script = ["analysis_topics.js", "analysis.js", "research.js", "youtube.js", "xiaoetong.js", "workbench.js", "app.js"].map(name => fs.readFileSync(path.join(root, "webapp/static", name), "utf8")).join("\n");
const html = fs.readFileSync(path.join(root, "webapp/static/index.html"), "utf8");

class Element {
  constructor(tag = "div") {
    this.tagName = tag.toUpperCase();
    this.children = [];
    this.dataset = {};
    this.value = "";
    this._text = "";
    this.classList = { toggle() {}, add() {}, remove() {} };
  }
  addEventListener(name, callback) { (this.listeners ||= {})[name] = callback; }
  setAttribute(name, value) { this[name] = String(value); }
  removeAttribute(name) { delete this[name]; }
  focus() {}
  showModal() { this.open = true; }
  contains(child) { return this.children.includes(child); }
  close() { this.open = false; }
  appendChild(child) { child.parentElement = this; this.children.push(child); return child; }
  append(...children) { children.forEach((child) => this.appendChild(child)); }
  replaceChildren(...children) { this.children = []; this._text = ""; this.append(...children); }
  remove() { this.parentElement.children.splice(this.parentElement.children.indexOf(this), 1); }
  set textContent(value) { this._text = String(value); this.children = []; }
  get textContent() { return this._text + this.children.map((child) => child.textContent).join(""); }
  set innerHTML(value) { assert.equal(value, "", "untrusted content must use textContent"); this.replaceChildren(); }
  get firstElementChild() { return this.children[0]; }
  get childElementCount() { return this.children.length; }
}

async function fixture() {
  const nodes = new Map([...html.matchAll(/id="([^"]+)"/g)].map((match) => ["#" + match[1], Object.assign(new Element(), { id: match[1] })]));
  const tabs = [...html.matchAll(/<button id="(tab-button-[^"]+)"[^>]*data-tab="([^"]+)"/g)].map(match => {
    const node = nodes.get("#" + match[1]);
    node.dataset.tab = match[2];
    node.focus = () => { state.focused = node.id; };
    return node;
  });
  const panels = [...html.matchAll(/<section id="(tab-[^"]+)" class="tabpanel"/g)].map(match => nodes.get("#" + match[1]));
  const configSections = [...html.matchAll(/<section[^>]*id="([^"]+)"[^>]*data-config-section="([^"]+)"/g)]
    .map(([, id, configSection]) => Object.assign(nodes.get("#" + id), { dataset: { configSection } }));
  const configTargets = [...html.matchAll(/<button[^>]*id="([^"]+)"[^>]*data-config-target="([^"]+)"/g)]
    .map(([, id, configTarget]) => Object.assign(nodes.get("#" + id), { dataset: { configTarget } }));
  const configLinks = [...html.matchAll(/<button[^>]*data-open-config="([^"]+)"/g)]
    .map(([, openConfig]) => Object.assign(new Element("button"), { dataset: { openConfig } }));
  const configPicks = [...html.matchAll(/<input[^>]*id="([^"]+)"[^>]*data-config-pick="([^"]+)"/g)]
    .map(([, id, configPick]) => Object.assign(nodes.get("#" + id), { dataset: { configPick }, checked: false }));
  const clearFields = [...html.matchAll(/<input[^>]*data-clear="([^"]+)"/g)].map(([, clear]) => {
    const checkbox = Object.assign(new Element("input"), { dataset: { clear }, checked: false });
    nodes.set(`[data-clear="${clear}"]`, checkbox);
    return checkbox;
  });
  nodes.set(".config-editor", new Element());
  nodes.get("#r-browser-scope").value = "all";
  nodes.get("#review-filter").value = "all";
  nodes.get("#log-follow").checked = true;
  const views = ["md", "srt", "txt"].map((view) => Object.assign(new Element("button"), { dataset: { view } }));
  const state = {
    streams: [], timers: new Map(), nextTasks: [], calls: [], article: {}, library: [], recheckResponse: null, records: [], dyRecords: [], dyCollections: [], ytRecords: [], ytCollections: [], ytQueues: [], xeRecords: [], xeCollections: [], xeQueues: [], xeBrowsers: [{id: "fixture-browser", name: "Edge", label: "看课", connected: true}],
    snapshot: { run_id: "", status: "idle", running: false, last_event_id: 0, logs: [] },
  };
  for (const node of [...configSections, nodes.get("#xe-browser")]) {
    node.focus = () => { state.focused = node.id; };
  }
  const response = (data, ok = true) => ({ ok, json: async () => data });
  const context = vm.createContext({
    console, URL, URLSearchParams, TextDecoder, queueMicrotask,
    document: {
      querySelector(selector) { assert.ok(nodes.has(selector), "unknown HTML node: " + selector); return nodes.get(selector); },
      querySelectorAll(selector) {
        return {
          ".view-switch .mini": views, ".tab": tabs, ".tabpanel": panels,
          "[data-config-section]": configSections, "[data-config-target]": configTargets, "[data-open-config]": configLinks,
          "[data-config-pick]": configPicks,
          "[data-clear]": clearFields, "[data-clear]:checked": clearFields.filter(node => node.checked),
        }[selector] || [];
      },
      createElement(tag) { return new Element(tag); },
      addEventListener() {},
    },
    EventSource: class {
      constructor(url) { this.url = url; this.closed = false; state.streams.push(this); }
      close() { this.closed = true; }
    },
    setTimeout(fn, delay) { const id = Symbol(); state.timers.set(id, { fn, delay }); return id; },
    clearTimeout(id) { state.timers.delete(id); },
    fetch: async (url, options) => {
      state.calls.push(url);
      // Legacy results in this fixture have no paged topic index.
      if (/^\/api\/analysis\/results\/[^/]+\/topics$/.test(url)) {
        return { ...response({ detail: "没有这份主题整理成果" }, false), status: 404 };
      }
      if (url === "/api/tasks?platform=xiaoetong") return state.xeTasksResponse || response({ ...state.snapshot, platform: state.snapshot.platform || "bilibili", running_platform: state.snapshot.running ? state.snapshot.platform || "bilibili" : null, ...state.xeSnapshot });
      if (url === "/api/xiaoetong/browsers") return state.xeBrowsersResponse || response({browsers: state.xeBrowsers});
      if (url === "/api/xiaoetong/preview") {
        state.xePreviewBody = JSON.parse(options.body);
        return state.xePreviewResponse || response({target: {id: "xiaoetong_appfixture_l_" + "a".repeat(24), platform: "xiaoetong", video_id: "l_" + "a".repeat(24), source_url: "https://appfixture.h5.xiaoeknow.com/v4/course/alive/l_" + "a".repeat(24)}});
      }
      if (url === "/api/xiaoetong/tasks" && !options?.method) return state.xeListResponse || response({records: state.xeRecords});
      if (url === "/api/xiaoetong/queues" && !options?.method) return state.xeQueueListResponse || response({records: state.xeQueues});
      if (url.startsWith("/api/xiaoetong/queues")) {
        if (options?.method === "POST") {
          state.xeQueuePosts = (state.xeQueuePosts || 0) + 1;
          state.xeQueueAction = {url, body: JSON.parse(options.body)};
          if (state.xeQueueActionResponse instanceof Error) throw state.xeQueueActionResponse;
          return state.xeQueueActionResponse || response({ok: true, record: state.xeQueues[0]});
        }
        return state.xeQueueResponse || response({record: state.xeQueues.find(record => url.endsWith(record.id))});
      }
      if (url === "/api/xiaoetong/collections" && !options?.method) return state.xeCollectionListResponse || response({records: state.xeCollections});
      if (url.startsWith("/api/xiaoetong/collections")) {
        if (options?.method === "POST") {
          state.xeCollectionPosts = (state.xeCollectionPosts || 0) + 1;
          state.xeCollectionAction = {url, body: JSON.parse(options.body)};
          if (state.xeCollectionActionResponse instanceof Error) throw state.xeCollectionActionResponse;
          return state.xeCollectionActionResponse || response({ok: true, record: state.xeCollections[0]});
        }
        return state.xeCollectionResponse || response({record: state.xeCollections.find(record => url.endsWith(record.id))});
      }
      if (url.startsWith("/api/xiaoetong/tasks") || url === "/api/xiaoetong/access" || url === "/api/tasks/stop?platform=xiaoetong") {
        if (options?.method === "POST") {
          state.xePosts = (state.xePosts || 0) + 1;
          state.xeAction = {url, body: JSON.parse(options.body)};
          if (state.xeActionResponse instanceof Error) throw state.xeActionResponse;
          return state.xeActionResponse || response({ok:true});
        }
        return state.xeRecordResponse || response({record: state.xeRecords.find(record => url.endsWith(record.id))});
      }
      if (url === "/api/tasks?platform=youtube") return state.ytTasksResponse || response({ ...state.snapshot,
        platform: state.snapshot.platform || "bilibili", running_platform: state.snapshot.running ? state.snapshot.platform || "bilibili" : null, ...state.ytSnapshot });
      if (url === "/api/youtube/preview") {
        state.ytPreviewBody = JSON.parse(options.body);
        return state.ytPreviewResponse || response({ target: { id: "youtube_AbCdEfGhI12", platform: "youtube", video_id: "AbCdEfGhI12", source_url: "https://www.youtube.com/watch?v=AbCdEfGhI12" } });
      }
      if (url === "/api/youtube/queues" && !options?.method) return state.ytQueueListResponse || response({ records: state.ytQueues });
      if (url.startsWith("/api/youtube/queues/") || url.startsWith("/api/youtube/collections/") && url.endsWith("/start")) {
        if (options?.method === "POST") {
          state.ytQueueAction = { url, body: JSON.parse(options.body) };
          if (state.ytQueueActionResponse instanceof Error) throw state.ytQueueActionResponse;
          return state.ytQueueActionResponse || response({ ok: true, record: state.ytQueues[0] });
        }
        return state.ytQueueResponse || response({ record: state.ytQueues.find(queue => url.endsWith(queue.id)) });
      }
      if (url === "/api/youtube/collections" && !options?.method) return state.ytCollectionListResponse || response({ records: state.ytCollections });
      if (url.startsWith("/api/youtube/collections")) {
        if (options?.method === "POST") {
          state.ytCollectionAction = { url, body: JSON.parse(options.body) };
          if (state.ytCollectionActionResponse instanceof Error) throw state.ytCollectionActionResponse;
          return state.ytCollectionActionResponse || response({ ok: true, record: state.ytCollections[0] });
        }
        return state.ytCollectionResponse || response({ record: state.ytCollections.find(record => url.endsWith(record.id)) });
      }
      if (url === "/api/youtube/tasks" && !options?.method) return state.ytListResponse || response({ records: state.ytRecords });
      if (url.startsWith("/api/youtube/tasks") || url === "/api/tasks/stop?platform=youtube") {
        if (options?.method === "POST") {
          state.ytAction = { url, body: JSON.parse(options.body) };
          if (state.ytActionResponse instanceof Error) throw state.ytActionResponse;
          return state.ytActionResponse || response({ ok: true });
        }
        return state.ytRecordResponse || response({ record: state.ytRecords.find(record => url.endsWith(record.id)) });
      }
      if (url === "/api/tasks?platform=douyin") return state.dyTasksResponse || response({ ...state.snapshot, request_policy: {}, pending_count: 0, failed_count: 0, resumable: false,
        platform: state.snapshot.platform || "bilibili", running_platform: state.snapshot.running ? state.snapshot.platform || "bilibili" : null, view_platform: "douyin", ...state.dySnapshot });
      if (url === "/api/douyin/collections") {
        if (options?.method === "POST") {
          state.dyCollectionAction = { url, body: JSON.parse(options.body) };
          if (state.dyCollectionActionResponse instanceof Error) throw state.dyCollectionActionResponse;
          return state.dyCollectionActionResponse || response({ ok: true });
        }
        return response({ records: state.dyCollections });
      }
      if (url.startsWith("/api/douyin/collections/")) {
        if (options?.method === "POST") {
          state.dyCollectionAction = { url, body: JSON.parse(options.body) };
          return response({ ok: true });
        }
        return state.dyCollectionResponse || response(state.dyCollections.find(record => url.endsWith(record.id)));
      }
      if (url === "/api/task-records?platform=douyin") {
        if (options?.method === "POST") {
          const record = { ...JSON.parse(options.body), id: "d" + String(state.dyRecords.length + 1).padStart(31, "0"), platform: "douyin" };
          state.dyRecords.push(record); return response({ record });
        }
        return response({ records: state.dyRecords });
      }
      if (url.startsWith("/api/task-records/") && url.endsWith("?platform=douyin")) {
        if (state.dyRecordResponse) return state.dyRecordResponse;
        return response(state.dyRecords.find(record => url.includes(record.id)));
      }
      if (url.startsWith("/api/tasks/") && url.endsWith("?platform=douyin")) {
        state.dyAction = { url, body: options.body && JSON.parse(options.body) };
        return state.dyActionResponse || response({ ok: true });
      }
      if (url === "/api/tasks/preview" && JSON.parse(options.body).platform === "douyin") {
        state.dyPreviewBody = JSON.parse(options.body);
        return state.dyPreviewResponse || response({ accepted: [{ id: "douyin_7615073301408320802", video_id: "7615073301408320802", platform: "douyin", entry_type: "jingxuan" }], duplicates: [], rejected: [] });
      }
      if (url === "/api/task-records") {
        if (options?.method === "POST") {
          const payload = JSON.parse(options.body);
          const previous = state.records.find(record => record.id === payload.id);
          const record = { config: { asr_model: "medium", device: "cpu", compute_type: "int8", language: "zh", out_dir: "out" },
            batches: {}, created_at: 1793510000, updated_at: 1793510000, ...previous, ...payload,
            id: previous?.id || String(state.records.length + 1).padStart(32, "0") };
          if (previous) state.records[state.records.indexOf(previous)] = record;
          else state.records.push(record);
          if (record.browser_list && state.snapshot.browser_list) state.snapshot.browser_list.record_id = record.id;
          return response({ record });
        }
        return response({ records: state.records });
      }
      if (url.startsWith("/api/task-records/")) {
        const record = state.records.find(record => record.id === url.split("/").at(-1));
        return response(record || { detail: "没有这个任务号" }, !!record);
      }
      if (url === "/api/tasks/start") { state.startBody = JSON.parse(options.body); return response({ ok: true }); }
      if (url === "/api/tasks") {
        const next = state.nextTasks.shift();
        if (next instanceof Error) throw next;
        return next || response(state.snapshot);
      }
      if (url === "/api/tasks/recheck") return state.recheckResponse || response({ ok: true });
      if (url === "/api/tasks/browser-list") {
        state.browserBody = JSON.parse(options.body);
        if (state.browserResponse instanceof Error) throw state.browserResponse;
        if (state.browserResponse) return state.browserResponse;
        state.snapshot = { ...state.snapshot, run_id: "browser-run", status: "running", running: true,
          browser_collecting: true, stage: "browser_list", request_policy: { paused: false },
          browser_list: { url: state.browserBody.url, phase: "opening", message: "正在打开独立 Edge", items: [], limit_reached: false, stopped: false } };
        return response({ ok: true });
      }
      if (url === "/api/tasks/stop") {
        state.snapshot = { ...state.snapshot, status: "stopped", running: false, browser_collecting: false,
          browser_list: state.snapshot.browser_list ? { ...state.snapshot.browser_list, phase: "stopped", stopped: true, message: "浏览器获取已停止" } : null };
        return response({ ok: true });
      }
      if (url === "/api/tasks/cancel-cooldown") {
        if (state.cancelResponse instanceof Error) throw state.cancelResponse;
        if (state.cancelResponse) return state.cancelResponse;
        state.snapshot = { ...state.snapshot, request_policy: { ...state.snapshot.request_policy, retry_at: 0, retry_after: 0 } };
        return response({ ok: true });
      }
      if (url === "/api/config") return response({ asr_model: "medium", device: "cpu", compute_type: "int8", language: "zh", model_dir: "models", data_dir: "data", out_dir: "out", ...state.config });
      if (url === "/api/meta") return response({ gpu: false, models: {}, completed: 0 });
      if (url === "/api/library") return response({ articles: state.library });
      if (url === "/api/library/import") {
        state.importBody = JSON.parse(options.body);
        if (state.importResponse instanceof Error) throw state.importResponse;
        return state.importResponse;
      }
      if (url.startsWith("/api/library/")) return response(state.article);
      throw new Error("unexpected request: " + url);
    },
  });
  await vm.runInContext(script, context, { filename: "app.js" });
  return { state, context, nodes, response, views, configSections, configTargets, configLinks,
    read: (code) => vm.runInContext(code, context) };
}

async function main() {
  const { state, context, nodes, response, read } = await fixture();
  for (const rule of ["uint", "uint-or-empty"]) {
    for (const value of ["", "0", "42", "99999999999", "3546874915064659", "9007199254740991"]) {
      assert.equal(read(`RULES[${JSON.stringify(rule)}](${JSON.stringify(value)})`), true);
    }
    for (const value of ["-1", "1.5", "1e5", "9007199254740992", "9007199254740993", "99999999999999999"]) {
      assert.equal(read(`RULES[${JSON.stringify(rule)}](${JSON.stringify(value)})`), false);
    }
  }
  nodes.get("#r-mid").value = "3546874915064659";
  assert.equal(String(context.runOptions().mid), "3546874915064659");
  nodes.get("#r-mid").value = "";
  console.log("ok - UID accepts safe 16-digit integers and rejects precision loss before submission");
  {
    const xe = await fixture(), node = id => xe.nodes.get("#" + id);
    const input = "https://appfixture.h5.xiaoeknow.com/v4/course/alive/l_" + "a".repeat(24);
    assert.equal(node("xe-browser").value, "", "even one connected browser requires an explicit selection");
    node("r-bvids").value = "BV1aaaaaaaaa";
    node("xe-url").value = input; node("xe-url").listeners.input();
    xe.context.selectRunPlatform("xiaoetong");
    assert.equal(node("tab-xiaoetong").hidden, false);
    assert.equal(xe.read("runPlatform"), "bilibili");
    await xe.context.previewXiaoetong();
    assert.match(node("xe-access-state").textContent, /待验证/);
    assert.equal(node("xe-start").disabled, true);
    node("xe-browser").value = "fixture-browser"; node("xe-browser").listeners.change();
    assert.equal(node("xe-start").disabled, false);
    const calls = xe.state.calls.length;
    xe.context.showTab("run"); xe.context.showTab("xiaoetong");
    assert.equal(node("r-bvids").value, "BV1aaaaaaaaa"); assert.equal(node("xe-url").value, input);
    assert.equal(xe.state.calls.length, calls);
    const target = xe.read("xeTarget");
    const snapshot = { run_id: "x-access", platform: "xiaoetong", operation: "access", running: false, status: "done", last_event_id: 1,
      access: { state: "accessible", target_id: target.id, browser: "fixture-browser", message: "该课验证通过" }, access_metadata: { title: "<img src=x onerror=bad>", duration: 19 } };
    xe.state.snapshot = snapshot; xe.state.xeActionResponse = xe.response({ ok: true, snapshot });
    await xe.context.runXiaoetongAction("check");
    assert.equal(xe.state.xeAction.url, "/api/xiaoetong/access");
    assert.deepEqual(xe.state.xeAction.body, { url: input, browser: "fixture-browser", login_help: false });
    assert.match(node("xe-access-state").textContent, /该课可访问/);
    assert.match(node("xe-preview-result").textContent, /<img src=x onerror=bad>/);
    assert.match(node("xe-preview-result").textContent, /已验证当前课时访问/);
    xe.read('xeAccess = {state: "checking", message: "重新验证"}; showXiaoetongAccess()');
    assert.doesNotMatch(node("xe-preview-result").textContent, /已验证当前课时访问/);
    assert.match(node("xe-preview-result").textContent, /完整观看权限尚待验证/);
    xe.context.showXiaoetongSnapshot(snapshot);
    xe.context.showXiaoetongSnapshot({ ...snapshot, status: "stopped", access_metadata: null,
      access: { ...snapshot.access, state: "unverified", message: "验证已停止" } });
    assert.match(node("xe-access-state").textContent, /待验证/);
    assert.doesNotMatch(node("xe-preview-result").textContent, /已验证当前课时访问/);
    assert.match(node("xe-preview-result").textContent, /appfixture/);
    xe.context.showXiaoetongSnapshot(snapshot);
    node("xe-url").value = input + "?changed=1"; node("xe-url").listeners.input();
    xe.context.showXiaoetongSnapshot(snapshot);
    assert.match(node("xe-access-state").textContent, /验证已失效/);
    assert.doesNotMatch(node("xe-preview-result").textContent, /已验证当前课时访问/);
    assert.equal(node("xe-start").disabled, true);
    assert.match(html, /id="xe-url"[^>]*aria-describedby/);
    assert.match(html, /<button data-review-platform="xiaoetong"/);
    console.log("PASS Xiaoetong explicit browser selection, isolated drafts, identity-only preview and bound access proof use safe text");
  }
  {
    const xe = await fixture(), node = id => xe.nodes.get("#" + id);
    node("xe-url").value = "https://appfixture.h5.xiaoeknow.com/v4/course/alive/l_" + "a".repeat(24); node("xe-url").listeners.input();
    await xe.context.previewXiaoetong();
    node("xe-browser").value = "fixture-browser"; node("xe-browser").listeners.change();
    const target = xe.read("xeTarget");
    const snapshot = { run_id: "x-login", platform: "xiaoetong", operation: "access", running: false, status: "failed", last_event_id: 2,
      access: { state: "login_required", target_id: target.id, browser: "fixture-browser", message: "请正常扫码" } };
    xe.state.snapshot = snapshot; xe.state.xeActionResponse = xe.response({ ok: true, snapshot });
    await xe.context.runXiaoetongAction("login");
    assert.equal(xe.state.xeAction.body.login_help, true);
    assert.match(node("xe-access-state").textContent, /未登录/);
    xe.state.xeBrowsers = [{ id: "different-browser", connected: true, name: "另一个浏览器" }];
    await xe.context.refreshXiaoetongBrowsers();
    assert.equal(node("xe-browser").value, "fixture-browser", "disconnection never switches to a different connected profile");
    assert.equal(node("xe-start").disabled, true);
    assert.match(node("xe-access-state").textContent, /未连接/);
    node("xe-browser").value = "different-browser"; node("xe-browser").listeners.change();
    xe.context.showXiaoetongSnapshot(snapshot);
    assert.doesNotMatch(node("xe-access-state").textContent, /请正常扫码/);
    assert.equal(node("xe-start").disabled, false);
    console.log("PASS Xiaoetong login help and profile disconnection remain explicit without inheriting old access proofs");
  }
  {
    const xe = await fixture(), node = id => xe.nodes.get("#" + id);
    const target = { id: "xiaoetong_appold_l_" + "b".repeat(24), platform: "xiaoetong", video_id: "l_" + "b".repeat(24), source_url: "https://appold.h5.xiaoeknow.com/v4/course/alive/l_" + "b".repeat(24) };
    const record = { id: "d".repeat(32), platform: "xiaoetong", target, status: "interrupted", resumable: true, updated_at: 100,
      config: { asr_model: "small", language: "zh" }, run_options: { browser: "old-browser", model: "small", language: "zh", force: true } };
    xe.state.xeRecords = [record];
    await xe.context.refreshXiaoetongRecords(); node("xe-record-select").value = record.id;
    node("xe-url").value = "新任务草稿"; node("xe-model").value = "medium"; node("xe-language").value = "en";
    node("xe-browser").value = "fixture-browser"; node("xe-browser").listeners.change();
    await xe.context.loadXiaoetongRecord();
    assert.equal(node("xe-url").value, "新任务草稿"); assert.equal(node("xe-model").value, "medium"); assert.equal(node("xe-language").value, "en");
    assert.match(node("xe-record-summary").textContent, /old-browser/);
    assert.equal(node("xe-resume").disabled, false); assert.equal(node("xe-retry").disabled, true);
    xe.state.xeActionResponse = xe.response({ ok: true, record });
    await xe.context.runXiaoetongAction("resume");
    assert.equal(xe.state.xeAction.url, "/api/xiaoetong/tasks/" + record.id + "/resume");
    assert.deepEqual(xe.state.xeAction.body, { browser: "fixture-browser" });
    assert.equal(node("xe-url").value, "新任务草稿");
    xe.state.xeRecords = [{ ...record, status: "failed" }]; await xe.context.refreshXiaoetongRecords();
    assert.equal(node("xe-retry").disabled, false);
    let finishOld;
    xe.state.xeRecordResponse = new Promise(resolve => { finishOld = resolve; });
    const loading = xe.context.loadXiaoetongRecord();
    node("xe-record-select").value = "other"; node("xe-record-select").listeners.change();
    finishOld(xe.response({ record })); await loading;
    assert.equal(xe.read("xeRecord"), null);
    assert.equal(node("xe-url").value, "新任务草稿");
    console.log("PASS Xiaoetong history retains frozen targets/settings, current explicit browser and untouched new drafts; late loads are discarded");
  }
  {
    const xe = await fixture(), node = id => xe.nodes.get("#" + id);
    xe.state.snapshot = { run_id: "xe-running", platform: "xiaoetong", running_platform: "xiaoetong", operation: "video", running: true, status: "running", last_event_id: 80, logs: ["小鹅通日志"], counts: {} };
    await xe.context.syncTask();
    assert.match(node("global-task-summary").textContent, /小鹅通任务/);
    node("btn-view-running-task").listeners.click(); assert.equal(node("tab-xiaoetong").hidden, false);
    assert.equal(node("xe-stop").disabled, false); assert.equal(node("dy-stop").disabled, true); assert.equal(node("yt-stop").disabled, true);
    await xe.state.streams.at(-1).onmessage({ data: JSON.stringify({ type: "log", platform: "xiaoetong", run_id: "xe-running", id: 81, text: "<script>isolated</script>" }) });
    assert.match(node("xe-log").textContent, /<script>isolated<\/script>/);
    assert.doesNotMatch(node("log-box").textContent, /isolated/); assert.doesNotMatch(node("yt-log").textContent, /isolated/);
    await xe.context.runXiaoetongAction("stop");
    assert.equal(xe.state.xeAction.url, "/api/tasks/stop?platform=xiaoetong");
    xe.state.snapshot = { run_id: "yt-running", platform: "youtube", running_platform: "youtube", running: true, status: "running", last_event_id: 90 };
    await xe.context.syncTask();
    assert.equal(node("xe-stop").disabled, true); assert.equal(node("xe-start").disabled, true);
    xe.context.taskStateUnavailable("lost connection");
    assert.equal(node("xe-resume").disabled, true); assert.equal(node("xe-check").disabled, true);
    console.log("PASS Xiaoetong task ownership, global locks, shared SSE logs and uncertain connections stay platform-isolated");
  }
  {
    const xe = await fixture(), node = id => xe.nodes.get("#" + id);
    const nativeFetch = xe.context.fetch;
    let resolveOld, waiting = true;
    xe.context.fetch = (url, options) => url === "/api/tasks?platform=xiaoetong" && waiting
      ? new Promise(resolve => { resolveOld = resolve; }) : nativeFetch(url, options);
    const pending = xe.context.syncXiaoetong();
    xe.state.snapshot = { run_id: "new-xe", platform: "xiaoetong", running: false, status: "done", last_event_id: 92, logs: ["new result"] };
    waiting = false; xe.context.showSnapshot(xe.state.snapshot);
    resolveOld(xe.response({ run_id: "old-xe", platform: "xiaoetong", running: true, status: "running", logs: ["stale log"] }));
    await pending;
    assert.equal(xe.read("xeSnapshot.run_id"), "new-xe"); assert.doesNotMatch(node("xe-log").textContent, /stale log/);
    node("xe-url").value = "https://appfixture.h5.xiaoeknow.com/v4/course/alive/l_" + "a".repeat(24); node("xe-url").listeners.input();
    await xe.context.previewXiaoetong(); node("xe-browser").value = "fixture-browser"; node("xe-browser").listeners.change();
    xe.state.xeActionResponse = new Error("connection lost");
    const before = xe.state.xePosts || 0;
    await xe.context.runXiaoetongAction("start");
    assert.match(node("xe-message").textContent, /结果未确认/);
    assert.equal(xe.state.xePosts, before + 1, "unconfirmed operations are submitted once and never replayed automatically");
    assert.match(node("xe-url").value, /appfixture/);
    assert.match(node("xe-access-state").textContent, /待验证/);
    console.log("PASS Xiaoetong stale snapshots and unconfirmed submissions preserve drafts and do not replay work");
  }
  {
    const xe = await fixture(), node = id => xe.nodes.get("#" + id);
    const url = "https://appfixture.h5.xiaoeknow.com/v4/course/alive/l_" + "a".repeat(24);
    let resolvePreview;
    xe.state.xePreviewResponse = new Promise(resolve => { resolvePreview = resolve; });
    node("xe-url").value = url; node("xe-url").listeners.input();
    const preview = xe.context.previewXiaoetong();
    node("xe-url").value = url + "?new=1"; node("xe-url").listeners.input();
    resolvePreview(xe.response({target: { id: "old", platform: "xiaoetong", source_url: url }}));
    await preview;
    assert.equal(xe.read("xeTarget"), null); assert.equal(node("xe-preview-result").hidden, true); assert.equal(node("xe-start").disabled, true);
    xe.state.xePreviewResponse = null; await xe.context.previewXiaoetong();
    node("xe-browser").value = "fixture-browser"; node("xe-browser").listeners.change();
    const record = {id: "f".repeat(32), platform: "xiaoetong", status: "failed", resumable: true, updated_at: 10, target: xe.read("xeTarget"), config: {asr_model: "medium", language: "zh"}, run_options: {browser: "fixture-browser"}};
    xe.state.xeRecords = [record]; await xe.context.refreshXiaoetongRecords(); node("xe-record-select").value = record.id; await xe.context.loadXiaoetongRecord();
    assert.equal(node("xe-resume").disabled, false);
    xe.state.xeListResponse = xe.response({detail: "历史记录损坏"}, false); await xe.context.refreshXiaoetongRecords();
    assert.equal(node("xe-start").disabled, true); assert.equal(node("xe-resume").disabled, true); assert.equal(node("xe-check").disabled, false);
    assert.equal(xe.read("xeRecord.id"), record.id); assert.equal(node("xe-url").value, url + "?new=1");
    xe.state.xeListResponse = null; await xe.context.refreshXiaoetongRecords();
    assert.equal(node("xe-start").disabled, false); assert.equal(node("xe-resume").disabled, false);
    xe.state.xeBrowsersResponse = xe.response({detail: "连接状态不可读"}, false); await xe.context.refreshXiaoetongBrowsers();
    assert.equal(node("xe-start").disabled, true); assert.equal(node("xe-check").disabled, true); assert.equal(node("xe-browser").value, "fixture-browser");
    console.log("PASS Xiaoetong late previews, damaged history and unreadable browser state fail closed without losing drafts or records");
  }
  {
    const xe = await fixture(), node = id => xe.nodes.get("#" + id);
    const source = {kind: "column", column_id: "p_" + "a".repeat(24), shop_id: "appfixture", url: "https://appfixture.h5.xiaoeknow.com/p/course/column/p_" + "a".repeat(24)};
    const record = {id: "c".repeat(32), source, title: "<img src=x onerror=bad>专栏", status: "stopped", pages: 1, total: 3, listing_complete: false, updated_at: 10,
      items: [{id: "a", title: "回放一", classification: "ended_replay_candidate", source_url: "https://appfixture.h5.xiaoeknow.com/v4/course/alive/l_" + "a".repeat(24), can_view: 1},
        {id: "b", title: "未知课", classification: "unknown", can_view: 1}, {id: "c", title: "旧课", classification: "unsupported", can_view: 1}], order: ["a", "b"],
      differences: {added_ids: ["a"], changed_ids: ["b"], missing_ids: [], unseen_ids: ["c"], reordered: false}};
    xe.state.xeCollections = [record]; await xe.context.refreshXiaoetongCollections();
    node("xe-collection-url").value = source.url; node("xe-collection-url").listeners.input();
    assert.equal(node("xe-collection-start").disabled, true, "collection requires explicitly selected browser");
    node("xe-browser").value = "fixture-browser"; node("xe-browser").listeners.change();
    node("xe-url").value = "单课草稿"; node("xe-model").value = "small";
    assert.equal(node("xe-collection-start").disabled, false);
    await xe.context.runXiaoetongCollection();
    assert.deepEqual(xe.state.xeCollectionAction, {url: "/api/xiaoetong/collections", body: {browser: "fixture-browser", url: source.url}});
    assert.equal(node("xe-url").value, "单课草稿"); assert.equal(node("xe-model").value, "small");
    assert.equal(node("xe-collection-url").value, source.url); assert.equal(xe.state.xePosts || 0, 0, "collect never starts lesson ASR");
    assert.match(node("xe-collection-summary").textContent, /<img src=x onerror=bad>专栏/);
    assert.match(node("xe-collection-summary").textContent, /已采 1 页.*本轮 2 条.*累计保留 3 条.*部分目录/);
    assert.match(node("xe-collection-summary").textContent, /新增 1.*变化 1.*旧项尚未重见 1/);
    const rows = node("xe-collection-items").children;
    assert.equal(rows.length, 3); assert.equal(rows[1].children.at(-1).tagName, "SPAN"); assert.equal(rows[2].children.at(-1).tagName, "SPAN");
    assert.match(rows[2].textContent, /本轮尚未重见，保留历史/);
    assert.match(rows[0].textContent, /完整观看权限未验证/);
    xe.read('xeAccess = {state: "accessible", message: "旧验证"}; xeAccessContext = {runId: "old"}');
    const before = xe.state.calls.length;
    rows[0].children.at(-1).listeners.click();
    assert.equal(node("xe-url").value, record.items[0].source_url);
    assert.equal(xe.state.calls.length, before, "fill is a local explicit action, with no implicit preview, verification or ASR");
    assert.equal(xe.read("xeTarget"), null); assert.equal(xe.read("xeAccessContext"), null);
    assert.match(node("xe-access-state").textContent, /验证已失效/); assert.equal(node("xe-start").disabled, true);
    assert.equal(node("xe-collection-url").value, source.url);
    console.log("PASS Xiaoetong directory creation, partial differences and explicit candidate fill preserve drafts and never infer access or start ASR");
  }
  {
    const xe = await fixture(), node = id => xe.nodes.get("#" + id);
    const items = Array.from({length: 201}, (_, index) => ({id: "lesson_" + index, title: "回放 " + (index + 1), classification: "ended_replay_candidate",
      source_url: "https://appfixture.h5.xiaoeknow.com/v4/course/alive/l_" + index.toString(16).padStart(24, "0")}));
    const record = {id: "c".repeat(32), source: {kind: "column", url: "saved column"}, title: "201课目录", status: "done", listing_complete: true,
      items, order: items.map(item => item.id), pages: 26, total: 201, updated_at: 1};
    xe.state.xeCollections = [record]; await xe.context.refreshXiaoetongCollections();
    node("xe-collection-select").value = record.id; node("xe-collection-select").listeners.change();
    await xe.context.loadXiaoetongCollection();
    assert.equal(node("xe-collection-items").children.length, 201);
    assert.equal(node("xe-collection-items-label").textContent, "查看目录条目（201 条）");
    const lastButton = node("xe-collection-items").children.at(-1).children.at(-1), before = xe.state.calls.length;
    assert.equal(lastButton.disabled, false); lastButton.listeners.click();
    assert.equal(node("xe-url").value, items[200].source_url);
    assert.equal(xe.state.calls.length, before, "last course fill remains explicit and never starts a request");
    assert.equal(node("xe-start").disabled, true);
    console.log("PASS Xiaoetong directories retain selectable courses beyond 200 without implicit verification or ASR");
  }
  {
    const xe = await fixture(), node = id => xe.nodes.get("#" + id);
    const record = {id: "c".repeat(32), source: {kind: "column", url: "saved column"}, title: "目录", status: "done", pages: 3, total: 2, listing_complete: true,
      items: [{id: "a", title: "课A", classification: "unknown"}, {id: "b", title: "课B", classification: "unsupported"}, {id: "old", title: "旧课", classification: "unknown"}],
      order: ["b", "a"], differences: {added_ids: [], changed_ids: ["a"], missing_ids: ["old"], unseen_ids: ["old"], reordered: true}, updated_at: 10};
    xe.state.xeCollections = [record]; await xe.context.refreshXiaoetongCollections();
    node("xe-collection-select").value = record.id; node("xe-collection-select").listeners.change();
    node("xe-collection-url").value = "另一个目录草稿";
    await xe.context.loadXiaoetongCollection();
    assert.equal(node("xe-collection-url").value, "另一个目录草稿");
    assert.match(node("xe-collection-summary").textContent, /本轮列举完整/); assert.match(node("xe-collection-summary").textContent, /本轮未列出 1.*顺序变化/);
    assert.equal(node("xe-collection-resume").textContent, "重新核对目录");
    assert.match(node("xe-collection-items").children[0].textContent, /课B/);
    assert.match(node("xe-collection-items").children[2].textContent, /本轮未列出，保留历史/);
    node("xe-browser").value = "fixture-browser"; node("xe-browser").listeners.change();
    await xe.context.runXiaoetongCollection(true);
    assert.deepEqual(xe.state.xeCollectionAction, {url: "/api/xiaoetong/collections/" + record.id + "/resume", body: {browser: "fixture-browser"}});
    assert.equal(node("xe-collection-url").value, "另一个目录草稿");
    xe.state.xeCollectionActionResponse = new Error("connection lost");
    const posts = xe.state.xeCollectionPosts;
    await xe.context.runXiaoetongCollection(true);
    assert.equal(xe.state.xeCollectionPosts, posts + 1); assert.match(node("xe-collection-message").textContent, /结果未确认/);
    xe.state.xeCollectionListResponse = xe.response({detail: "目录损坏"}, false); await xe.context.refreshXiaoetongCollections();
    assert.equal(node("xe-collection-start").disabled, true); assert.equal(node("xe-collection-resume").disabled, true);
    assert.equal(xe.read("xeCollection.id"), record.id);
    xe.state.xeCollectionListResponse = null; await xe.context.refreshXiaoetongCollections();
    xe.state.snapshot = {platform: "youtube", running_platform: "youtube", running: true, status: "running", last_event_id: 1}; await xe.context.syncTask();
    assert.equal(node("xe-collection-start").disabled, true); assert.equal(node("xe-collection-resume").disabled, true);
    assert.equal(node("xe-collection-url").disabled, false, "foreign tasks permit local drafts");
    xe.context.taskStateUnavailable("disconnected");
    assert.equal(node("xe-collection-load").disabled, true); assert.equal(node("xe-collection-resume").disabled, true);
    console.log("PASS Xiaoetong complete directory rechecks use saved identity, retain differences and fail closed without automatic replay");
  }
  {
    const xe = await fixture(), node = id => xe.nodes.get("#" + id);
    const record = {id: "c".repeat(32), source: {kind: "column", url: "saved column"}, status: "partial", items: [], order: [], pages: 0, listing_complete: false, updated_at: 1};
    xe.state.xeCollections = [record]; await xe.context.refreshXiaoetongCollections();
    node("xe-collection-select").value = record.id; node("xe-collection-select").listeners.change();
    let resolveOld;
    xe.state.xeCollectionResponse = new Promise(resolve => { resolveOld = resolve; });
    const pending = xe.context.loadXiaoetongCollection();
    node("xe-collection-select").value = "other"; node("xe-collection-select").listeners.change();
    resolveOld(xe.response({record})); await pending;
    assert.equal(xe.read("xeCollection"), null, "late directory load must not overwrite a changed history selection");
    node("xe-url").value = "https://appfixture.h5.xiaoeknow.com/v4/course/alive/l_" + "a".repeat(24); node("xe-url").listeners.input();
    await xe.context.previewXiaoetong(); node("xe-browser").value = "fixture-browser"; node("xe-browser").listeners.change();
    xe.read('xeAccessContext = {runId: "collect", version: xeInputVersion, targetId: xeTarget.id, browser: "fixture-browser"}');
    xe.state.snapshot = {run_id: "collect", platform: "xiaoetong", running_platform: "xiaoetong", operation: "collection", running: true, status: "running", last_event_id: 5,
      collection_id: record.id, xiaoetong_collection: {...record, pages: 2, observed_count: 8, item_count: 9},
      access: {state: "accessible", target_id: xe.read("xeTarget.id"), browser: "fixture-browser"}, access_metadata: {title: "stale proof", duration: 30}};
    await xe.context.syncTask();
    assert.match(node("xe-status").textContent, /专栏目录采集/); assert.match(node("xe-progress").textContent, /已采 2 页.*本轮 8 条.*累计保留 9 条/);
    assert.doesNotMatch(node("xe-access-state").textContent, /该课可访问/); assert.doesNotMatch(node("xe-preview-result").textContent, /stale proof/);
    assert.equal(node("xe-collection-start").disabled, true); assert.equal(node("xe-stop").disabled, false);
    assert.equal(node("xe-collection-url").disabled, true);
    await xe.context.runXiaoetongAction("stop");
    assert.equal(xe.state.xeAction.url, "/api/tasks/stop?platform=xiaoetong");
    assert.equal(xe.state.xeCollectionPosts || 0, 0);
    console.log("PASS Xiaoetong directory history races, live progress, stop ownership and collection snapshots cannot contaminate lesson access proofs");
  }
  {
    const xe = await fixture(), node = id => xe.nodes.get("#" + id);
    const item = id => ({id, title: "课" + id, classification: "ended_replay_candidate", source_url: "https://appfixture.h5.xiaoeknow.com/v4/course/alive/l_" + id.repeat(24)});
    const collection = {id: "c".repeat(32), source: {kind: "column", url: "saved source"}, updated_at: 1, status: "partial", listing_complete: false,
      items: [item("a"), item("b"), item("c"), {id: "unknown", title: "未知", classification: "unknown"}], order: ["b", "unknown", "a"]};
    xe.state.xeCollections = [collection]; await xe.context.refreshXiaoetongCollections();
    node("xe-collection-select").value = collection.id; node("xe-collection-select").listeners.change(); await xe.context.loadXiaoetongCollection();
    node("xe-browser").value = "fixture-browser"; node("xe-browser").listeners.change();
    assert.equal(xe.read("xeSelected.size"), 0); assert.equal(node("xe-queue-start").disabled, true);
    const rows = node("xe-collection-items").children;
    assert.equal(rows[1].firstElementChild.tagName, "SPAN"); assert.equal(rows[3].firstElementChild.tagName, "SPAN", "old unseen candidate cannot enter queue");
    for (const index of [2, 0]) { const check = rows[index].firstElementChild.firstElementChild; check.checked = true; check.listeners.change(); }
    node("xe-model").value = "small"; node("xe-language").value = "zh"; node("xe-force").checked = true;
    node("xe-url").value = "单课草稿"; node("xe-queue-urls").value = "手动草稿";
    xe.read('xeAccess = {state:"accessible",message:"old"}; xeAccessContext={runId:"old"}');
    await xe.context.runXiaoetongQueue("start");
    assert.deepEqual(xe.state.xeQueueAction, {url: "/api/xiaoetong/queues", body: {collection_id: collection.id, selected_ids: ["b", "a"], browser: "fixture-browser", model: "small", language: "zh", force: true}});
    assert.equal(node("xe-url").value, "单课草稿"); assert.equal(node("xe-queue-urls").value, "手动草稿");
    assert.equal(xe.read("xeAccessContext"), null); assert.equal(xe.state.xePosts || 0, 0);
    assert.match(node("xe-queue-start-summary").textContent, /不代表整套/);
    node("xe-select-none").listeners.click(); assert.equal(xe.read("xeSelected.size"), 0);
    node("xe-select-all").listeners.click(); assert.equal(xe.read("xeSelected.size"), 2);
    xe.state.xeCollections = [{...collection, updated_at: 2}]; await xe.context.loadXiaoetongCollection(true);
    assert.equal(xe.read("xeSelected.size"), 0, "updated source must not silently reuse old selection");
    console.log("PASS Xiaoetong queues require explicit current candidates, freeze displayed order and settings, and clear selections when the source changes");
  }
  {
    const xe = await fixture(), node = id => xe.nodes.get("#" + id);
    node("xe-browser").value = "fixture-browser"; node("xe-browser").listeners.change();
    node("xe-queue-urls").value = " first link \r\n\nsecond link\n first link "; node("xe-queue-urls").listeners.input();
    await xe.context.runXiaoetongQueue("manual");
    assert.deepEqual(xe.state.xeQueueAction, {url: "/api/xiaoetong/queues", body: {browser: "fixture-browser", force: false, urls: ["first link", "second link", "first link"]}});
    assert.equal(node("xe-queue-urls").value, " first link \r\n\nsecond link\n first link ", "server validates and deduplicates without losing input");
    xe.state.xeQueueActionResponse = new Error("connection lost"); const before = xe.state.xeQueuePosts;
    await xe.context.runXiaoetongQueue("manual"); assert.equal(xe.state.xeQueuePosts, before + 1); assert.match(node("xe-queue-message").textContent, /结果未确认/);
    xe.state.xeQueueListResponse = xe.response({detail: "损坏"}, false); await xe.context.refreshXiaoetongQueues();
    assert.equal(node("xe-queue-manual").disabled, true);
    xe.state.xeQueueListResponse = null; xe.state.xeQueues = [{id:"unfinished", has_unfinished:true}]; await xe.context.refreshXiaoetongQueues();
    assert.equal(node("xe-queue-manual").disabled, true);
    console.log("PASS Xiaoetong manual links use the same queue route, preserve input and refuse blind replay, damaged history or an unfinished queue");
  }
  {
    const xe = await fixture(), node = id => xe.nodes.get("#" + id);
    const queue = {id: "d".repeat(32), title: "<script>冻结队列</script>", scope: "selection", listing_complete:false, status:"failed", updated_at:1,
      source_total:3, excluded_count:1, total:2, processed:1, success_count:1, failed_count:1, pending_count:0, retryable:true, resumable:false, abandonable:true, has_unfinished:true,
      config:{asr_model:"medium",language:"en"}, run_options:{browser:"old-browser",force:true}, items:[{id:"a",title:"成功课",status:"success"},{id:"b",title:"失败课",status:"failed",reason:"失败原因"}],
      excluded_items:[{id:"c",title:"<img>未见旧课",reason:"not_observed"}]};
    xe.state.xeQueues=[queue]; await xe.context.refreshXiaoetongQueues(); node("xe-queue-select").value=queue.id; await xe.context.loadXiaoetongQueue();
    node("xe-browser").value="fixture-browser"; node("xe-browser").listeners.change(); node("xe-model").value="tiny"; node("xe-url").value="新单课";
    assert.equal(node("xe-queue-resume").disabled,true); assert.equal(node("xe-queue-retry").disabled,false);
    assert.match(node("xe-queue-summary").textContent, /<script>冻结队列<\/script>/); assert.match(node("xe-queue-summary").textContent,/仅部分列举/);
    assert.match(node("xe-queue-items").children[2].textContent,/本轮未见的历史条目/);
    await xe.context.runXiaoetongQueue("retry"); assert.deepEqual(xe.state.xeQueueAction,{url:"/api/xiaoetong/queues/"+queue.id+"/retry",body:{browser:"fixture-browser"}});
    assert.equal(node("xe-model").value,"tiny"); assert.equal(node("xe-url").value,"新单课");
    assert.match(node("xe-queue-message").textContent,/仅重试失败项.*手动继续/);
    await xe.context.runXiaoetongQueue("abandon"); assert.deepEqual(xe.state.xeQueueAction,{url:"/api/xiaoetong/queues/"+queue.id+"/abandon",body:{}});
    assert.match(node("xe-queue-message").textContent,/未完成项不会记为成功/);
    const pending={...queue,status:"pending",updated_at:2,failed_count:0,pending_count:1,resumable:true,retryable:false}; xe.state.xeQueues=[pending]; await xe.context.loadXiaoetongQueue(true);
    assert.equal(node("xe-queue-resume").disabled,false); await xe.context.runXiaoetongQueue("resume");
    assert.deepEqual(xe.state.xeQueueAction,{url:"/api/xiaoetong/queues/"+queue.id+"/resume",body:{browser:"fixture-browser"}});
    let resolveOld; xe.state.xeQueueResponse=new Promise(resolve=>{resolveOld=resolve;}); const loading=xe.context.loadXiaoetongQueue();
    node("xe-queue-select").value="other"; node("xe-queue-select").listeners.change(); resolveOld(xe.response({record:queue})); await loading;
    assert.equal(xe.read("xeQueue"),null);
    console.log("PASS Xiaoetong queue history keeps frozen settings and drafts, retries only failures, preserves abandoned records and rejects late loads");
  }
  {
    const xe=await fixture(), node=id=>xe.nodes.get("#"+id);
    node("xe-url").value="https://appfixture.h5.xiaoeknow.com/v4/course/alive/l_"+"a".repeat(24); node("xe-url").listeners.input();
    await xe.context.previewXiaoetong(); node("xe-browser").value="fixture-browser"; node("xe-browser").listeners.change();
    xe.read('xeAccess={state:"accessible",message:"old proof"}; xeAccessContext={runId:"queue-run",version:xeInputVersion,targetId:xeTarget.id,browser:"fixture-browser"}');
    xe.state.snapshot={platform:"xiaoetong",running_platform:"xiaoetong",operation:"queue",run_id:"queue-run",running:true,status:"running",last_event_id:10,queue_id:"a".repeat(32),
      xiaoetong_queue:{total:205,processed:100,pending_count:105,batch_index:2,batch_total:3},access:{state:"accessible",target_id:xe.read("xeTarget.id"),browser:"fixture-browser"},access_metadata:{title:"wrong queue proof",duration:10}};
    await xe.context.syncTask(); assert.match(node("xe-status").textContent,/选定课时队列/); assert.match(node("xe-progress").textContent,/205.*第 2\/3 批/);
    assert.equal(xe.read("xeAccessContext"),null); assert.doesNotMatch(node("xe-access-state").textContent,/该课可访问/); assert.doesNotMatch(node("xe-preview-result").textContent,/wrong queue proof/);
    assert.equal(node("xe-queue-manual").disabled,true); assert.equal(node("xe-stop").disabled,false);
    await xe.context.runXiaoetongAction("stop"); assert.equal(xe.state.xeAction.url,"/api/tasks/stop?platform=xiaoetong");
    xe.state.snapshot={platform:"youtube",running_platform:"youtube",run_id:"foreign",running:true,status:"running",last_event_id:11}; await xe.context.syncTask();
    assert.equal(node("xe-stop").disabled,true); assert.equal(node("xe-queue-start").disabled,true); assert.equal(node("xe-queue-urls").disabled,false);
    xe.context.taskStateUnavailable("lost"); assert.equal(node("xe-queue-resume").disabled,true);
    console.log("PASS Xiaoetong queue progress, stop ownership and foreign locks remain isolated from single-lesson access proofs");
  }
  const separate = await fixture();
  separate.nodes.get("#r-bvids").value = "BV1aaaaaaaaa";
  separate.nodes.get("#dy-urls").value = "抖音草稿 https://www.douyin.com/video/12345678901";
  separate.nodes.get("#dy-urls").listeners.input();
  separate.context.selectRunPlatform("youtube");
  separate.nodes.get("#yt-url").value = "https://youtu.be/AbCdEfGhI12";
  assert.equal(separate.nodes.get("#tab-youtube").hidden, false);
  const callsBeforeSwitch = separate.state.calls.length;
  separate.context.selectRunPlatform("douyin");
  assert.equal(separate.nodes.get("#tab-douyin").hidden, false);
  assert.equal(separate.read("runPlatform"), "bilibili", "YouTube navigation leaves the B站 form untouched");
  assert.equal(separate.nodes.get("#tab-run").hidden, true);
  assert.equal(separate.nodes.get("#tab-douyin").hidden, false);
  separate.context.showTab("run");
  assert.equal(separate.nodes.get("#r-bvids").value, "BV1aaaaaaaaa");
  assert.match(separate.nodes.get("#yt-url").value, /AbCdEfGhI12/);
  separate.context.showTab("douyin");
  assert.match(separate.nodes.get("#dy-urls").value, /12345678901/);
  assert.match(separate.nodes.get("#dy-draft-status").textContent, /1 条草稿/);
  assert.equal(separate.state.calls.length, callsBeforeSwitch, "navigation must not start, stop, preview or load a task");
  assert.match(html, /id="dy-start"[^>]*disabled/);
  assert.match(html, /id="dy-preview"[^>]*disabled/);
  separate.context.showSnapshot({ run_id: "bili-run", status: "running", running: true });
  assert.match(separate.nodes.get("#global-task-summary").textContent, /B站任务.*运行中/);
  separate.nodes.get("#btn-view-running-task").listeners.click();
  assert.equal(separate.nodes.get("#tab-run").hidden, false);
  assert.equal(separate.read("runPlatform"), "bilibili");
  separate.context.showSnapshot({ run_id: "bili-run", status: "done", running: false });
  assert.equal(separate.nodes.get("#global-task").hidden, true);
  separate.nodes.get("#tab-button-workbench").listeners.keydown({ key: "ArrowDown", preventDefault() {} });
  assert.equal(separate.nodes.get("#tab-distill-tasks").hidden, false);
  assert.equal(separate.state.focused, "tab-button-distill-tasks");
  separate.nodes.get("#tab-button-distill-tasks").listeners.keydown({ key: "ArrowDown", preventDefault() {} });
  assert.equal(separate.nodes.get("#tab-library").hidden, false);
  assert.equal(separate.nodes.get("#tab-button-library").tabIndex, 0);
  assert.equal(separate.state.focused, "tab-button-library");
  assert.equal(separate.context.reviewSource("https://www.youtube.com/@review/videos").collection, true);
  assert.equal(separate.context.reviewSource("复制 https://v.douyin.com/test/ 打开抖音").platform, "douyin");
  assert.equal(separate.context.reviewSource("https://bilibili.com.example.org/video/BV1aaaaaaaaa"), null);
  console.log("ok - independent B站/抖音 pages preserve drafts, expose task ownership and start locked until state is known");
  const yt = await fixture();
  const y = id => yt.nodes.get("#" + id);
  await yt.context.loadWorkbench();
  await yt.context.loadConfig();
  await yt.context.syncTask();
  y("yt-url").value = "https://youtu.be/AbCdEfGhI12";
  y("yt-url").listeners.input();
  assert.equal(y("yt-start").disabled, true);
  await yt.context.previewYouTube();
  assert.equal(yt.state.ytPreviewBody.url, y("yt-url").value);
  assert.equal(y("yt-start").disabled, false);
  assert.match(y("yt-preview-result").textContent, /将在开始时核实/);
  y("yt-model").value = "small";
  y("yt-language").value = "en";
  y("yt-nosub").checked = true;
  y("yt-force").checked = true;
  await yt.context.runYouTubeAction("start");
  assert.equal(yt.state.ytAction.url, "/api/youtube/tasks");
  assert.deepEqual(yt.state.ytAction.body, { url: "https://youtu.be/AbCdEfGhI12", model: "small", language: "en", no_subtitle: true, force: true });
  yt.state.ytPreviewResponse = yt.response({ detail: [{ msg: "仅支持普通单视频" }] }, false);
  y("yt-url").value = "https://www.youtube.com/playlist?list=PLexample";
  y("yt-url").listeners.input();
  await yt.context.previewYouTube();
  assert.match(y("yt-message").textContent, /仅支持普通单视频/);
  assert.equal(y("yt-start").disabled, true);
  let resolveYTPreview;
  yt.state.ytPreviewResponse = new Promise(resolve => { resolveYTPreview = resolve; });
  const previewYT = yt.context.previewYouTube();
  y("yt-url").value = "https://youtu.be/NewVideo123";
  y("yt-url").listeners.input();
  resolveYTPreview(yt.response({ target: { video_id: "stale", source_url: "<img src=x onerror=alert(1)>" } }));
  await previewYT;
  assert.equal(y("yt-preview-result").hidden, true);
  assert.equal(y("yt-start").disabled, true);
  delete yt.state.ytPreviewResponse;
  await yt.context.previewYouTube();
  console.log("ok - YouTube single video preview gates start, rejects unsupported inputs and ignores stale identity responses");

  const ytRecord = { id: "e".repeat(32), platform: "youtube", target: { video_id: "AbCdEfGhI12", source_url: "https://www.youtube.com/watch?v=AbCdEfGhI12" },
    config: { asr_model: "medium", language: "zh", prefer_subtitle: false }, run_options: {}, status: "interrupted", resumable: true, updated_at: 1793510000 };
  yt.state.ytRecords = [ytRecord];
  await yt.context.refreshYouTubeRecords();
  y("yt-record-select").value = ytRecord.id;
  await yt.context.loadYouTubeRecord();
  assert.match(y("yt-record-summary").textContent, /已中断.*原设置：medium.*本地转写/s);
  assert.equal(y("yt-url").value, "https://youtu.be/NewVideo123", "loading history must preserve the new draft");
  yt.context.showTab("douyin");
  yt.context.showTab("youtube");
  assert.equal(y("yt-record-select").value, ytRecord.id);
  assert.equal(yt.read("ytRecord.id"), ytRecord.id);
  await yt.context.runYouTubeAction("resume");
  assert.equal(yt.state.ytAction.url, `/api/youtube/tasks/${ytRecord.id}/resume`);
  assert.deepEqual(yt.state.ytAction.body, {}, "resume must not reconstruct frozen target or settings from the draft");
  yt.state.ytActionResponse = yt.response({ detail: "另一个视频任务正在运行" }, false);
  await yt.context.runYouTubeAction("resume");
  assert.match(y("yt-message").textContent, /另一个视频任务/);
  assert.equal(y("yt-record-select").value, ytRecord.id);
  delete yt.state.ytActionResponse;
  yt.state.ytRecords[0] = { ...ytRecord, status: "done", resumable: false };
  await yt.context.refreshYouTubeRecords();
  assert.equal(y("yt-resume").disabled, true);
  const ytActionBefore = yt.state.ytAction;
  await yt.context.runYouTubeAction("resume");
  assert.equal(yt.state.ytAction, ytActionBefore, "completed history never auto-restarts");
  let resolveYTRecord;
  yt.state.ytRecordResponse = new Promise(resolve => { resolveYTRecord = resolve; });
  const oldYTHistory = yt.context.loadYouTubeRecord();
  y("yt-record-select").value = "new-choice";
  y("yt-record-select").listeners.change();
  resolveYTRecord(yt.response({ record: ytRecord }));
  await oldYTHistory;
  assert.equal(yt.read("ytRecord"), null);
  assert.equal(y("yt-record-select").value, "new-choice");
  delete yt.state.ytRecordResponse;
  console.log("ok - YouTube history keeps drafts and selected tasks across tabs, resumes only frozen records and discards late loads");

  yt.state.snapshot = { run_id: "yt-run", running: true, status: "running", platform: "youtube", running_platform: "youtube", last_event_id: 20,
    stage: "transcribe", counts: { success: 1 }, logs: ["<script>仅 YouTube 日志</script>"] };
  await yt.context.syncTask();
  assert.match(y("global-task-summary").textContent, /YouTube任务/);
  y("btn-view-running-task").listeners.click();
  assert.equal(y("tab-youtube").hidden, false);
  for (const id of ["btn-start", "btn-stop", "dy-start", "dy-stop", "yt-start"]) assert.equal(y(id).disabled, true, id);
  assert.equal(y("yt-stop").disabled, false);
  assert.equal(y("log-box").textContent, "");
  assert.equal(y("dy-log").textContent, "");
  assert.match(y("yt-log").textContent, /<script>仅 YouTube/);
  assert.doesNotMatch(y("task-progress").textContent, /成功 1/);
  await yt.state.streams.at(-1).onmessage({ data: JSON.stringify({ type: "log", platform: "youtube", run_id: "yt-run", id: 21, text: "<img src=x onerror=alert(1)>" }) });
  assert.match(y("yt-log").textContent, /<img src=x/);
  assert.equal(y("log-box").textContent, "");
  assert.equal(y("dy-log").textContent, "");
  assert.equal(yt.state.streams.filter(stream => !stream.closed).length, 1, "all video pages share one live stream");
  const beforeForeignStop = yt.state.calls.length;
  await yt.context.stopTask();
  await yt.context.douyinAction("stop");
  assert.equal(yt.state.calls.length, beforeForeignStop, "foreign controls may not stop YouTube");
  await yt.context.runYouTubeAction("stop");
  assert.equal(yt.state.ytAction.url, "/api/tasks/stop?platform=youtube");
  yt.state.snapshot = { run_id: "dy-active", platform: "douyin", running_platform: "douyin", running: true, status: "running", logs: ["抖音日志"] };
  await yt.context.syncTask();
  assert.equal(y("yt-stop").disabled, true);
  assert.match(y("yt-status").textContent, /抖音任务正在运行/);
  assert.equal(y("yt-log").textContent, "");
  yt.state.streams.at(-1).onerror();
  assert.equal(y("yt-stop").disabled, true);
  assert.equal(y("yt-start").disabled, true);
  assert.equal(y("yt-resume").disabled, true);
  yt.state.snapshot = { running: false, status: "idle", logs: [] };
  yt.state.ytTasksResponse = yt.response({ detail: "历史文件需要检查" }, false);
  await yt.context.syncTask();
  assert.equal(y("yt-start").disabled, true);
  assert.match(y("connection-message").textContent, /历史文件需要检查/);
  delete yt.state.ytTasksResponse;
  await yt.context.syncTask();
  assert.equal(y("yt-start").disabled, false);
  const ytHistoryCalls = yt.state.calls.filter(url => url === "/api/youtube/tasks").length;
  yt.state.snapshot = { run_id: "yt-in-other-window", running: false, status: "done", platform: "youtube", last_event_id: 45,
    counts: { success: 1 }, logs: ["另一窗口的 YouTube 任务已经完成"] };
  await yt.state.streams.at(-1).onmessage({ data: JSON.stringify({ type: "snapshot", snapshot: yt.state.snapshot }) });
  await yt.context.syncYouTube();
  for (let tick = 0; tick < 6; tick++) await Promise.resolve();
  assert.equal(y("yt-status").textContent, "已完成");
  assert.match(y("yt-log").textContent, /另一窗口/);
  assert.ok(yt.state.calls.filter(url => url === "/api/youtube/tasks").length > ytHistoryCalls, "terminal snapshot alone refreshes YouTube history");
  assert.equal(y("log-box").textContent, "");
  let resolveOldYTSnapshot;
  yt.state.ytTasksResponse = new Promise(resolve => { resolveOldYTSnapshot = resolve; });
  const oldYTSync = yt.context.syncYouTube();
  yt.state.snapshot = { run_id: "new-youtube-run", platform: "youtube", running: false, status: "done", last_event_id: 50, counts: { success: 1 }, logs: ["最新终态日志"] };
  yt.context.showSnapshot(yt.state.snapshot, true);
  delete yt.state.ytTasksResponse;
  resolveOldYTSnapshot(yt.response({ run_id: "older-run", platform: "youtube", running: true, running_platform: "youtube", status: "running", logs: ["旧日志"] }));
  await oldYTSync;
  assert.equal(yt.read("ytSnapshot.run_id"), "new-youtube-run", "a pending older snapshot is discarded and followed by a fresh read");
  assert.equal(y("yt-status").textContent, "已完成");
  assert.equal(y("yt-log").textContent, "最新终态日志");
  let oldList, newList;
  yt.state.ytListResponse = new Promise(resolve => { oldList = resolve; });
  const oldRefresh = yt.context.refreshYouTubeRecords();
  yt.state.ytListResponse = new Promise(resolve => { newList = resolve; });
  const newRefresh = yt.context.refreshYouTubeRecords();
  newList(yt.response({ records: [{ ...ytRecord, status: "failed", result: { reason: "<script>历史原因按文本显示</script>" } }] }));
  await newRefresh;
  oldList(yt.response({ records: [{ ...ytRecord, status: "running" }] }));
  await oldRefresh;
  assert.equal(yt.read("ytRecords[0].status"), "failed", "older list response must not replace newer history");
  delete yt.state.ytListResponse;
  yt.state.ytActionResponse = new TypeError("Failed to fetch");
  await yt.context.runYouTubeAction("start");
  assert.match(y("yt-message").textContent, /未确认/);
  assert.equal(y("yt-url").value, "https://youtu.be/NewVideo123");

  {
  const yc = await fixture(), c = id => yc.nodes.get("#" + id);
  const collection = { id: "c".repeat(32), url: "https://www.youtube.com/@Example/videos", title: "公开频道 <script>文本</script>", kind: "channel", status: "partial", resumable: true,
    item_count: 3, ordinary_count: 1, excluded_count: 1, unknown_count: 1, pages: 2, listing_complete: true, classification_complete: false, complete: false, updated_at: 12,
    items: [
      { video_id: "AbCdEfGhI12", title: "<img src=x onerror=alert(1)>", classification: "ordinary", source_url: "javascript:alert(1)" },
      { video_id: "OtherVideo1", title: "直播回放", classification: "excluded", reason: "not ordinary" },
      { video_id: "bad", title: "待核验", classification: "unknown", reason: "metadata_error" },
    ] };
  yc.state.ytCollections = [collection];
  await yc.context.refreshYouTubeCollections();
  c("yt-collection-url").value = "https://www.youtube.com/playlist?list=PLnewdraft";
  c("yt-collection-url").listeners.input();
  assert.equal(c("yt-collection-start").disabled, false);
  c("yt-collection-select").value = collection.id;
  await yc.context.loadYouTubeCollection();
  assert.match(c("yt-collection-summary").textContent, /普通 1 \/ 排除 1 \/ 未确认 1/);
  assert.match(c("yt-collection-summary").textContent, /自然末页.*仍有待核验项.*尚未完整/s);
  assert.match(c("yt-collection-items").textContent, /<img src=x/);
  assert.equal(c("yt-collection-items").children[0].children[0].href, "https://www.youtube.com/watch?v=AbCdEfGhI12");
  assert.equal(c("yt-collection-items").children[2].children[0].href, undefined);
  assert.match(c("yt-collection-items").textContent, /元信息核验失败，可稍后继续/);
  assert.doesNotMatch(c("yt-collection-items").textContent, /metadata_error/);
  yc.context.showTab("run"); yc.context.showTab("youtube");
  assert.equal(c("yt-collection-url").value, "https://www.youtube.com/playlist?list=PLnewdraft");
  assert.equal(c("yt-collection-select").value, collection.id);
  await yc.context.runYouTubeCollection(true);
  assert.equal(yc.state.ytCollectionAction.url, `/api/youtube/collections/${collection.id}/resume`);
  assert.deepEqual(yc.state.ytCollectionAction.body, {});
  assert.equal(c("yt-url").value, "");
  console.log("PASS YouTube collections preserve drafts, distinguish list/type completeness and render safe links/text");

  yc.state.snapshot = { run_id: "collect-run", running: true, status: "running", platform: "youtube", running_platform: "youtube", operation: "collection", collection_id: collection.id,
    youtube_collection: { ...collection, updated_at: 13 }, stage: "collection", counts: { success: 0, failed: 0 }, logs: ["采集分页"] };
  await yc.context.syncTask(); await new Promise(setImmediate);
  assert.match(c("yt-status").textContent, /清单采集/);
  assert.match(c("yt-progress").textContent, /已发现 3 条/);
  assert.equal(c("yt-stop").disabled, false);
  for (const id of ["yt-collection-start", "yt-collection-resume", "yt-start", "btn-start", "dy-start"]) assert.equal(c(id).disabled, true, id);
  assert.equal(yc.read("ytRecord"), null, "collection snapshot must not replace single-video selection");
  yc.state.snapshot = { ...yc.state.snapshot, running: false, status: "partial", running_platform: null };
  await yc.context.syncTask(); await new Promise(setImmediate);
  assert.equal(c("yt-collection-resume").disabled, false);
  let oldCollectionResolve;
  yc.state.ytCollectionResponse = new Promise(resolve => oldCollectionResolve = resolve);
  const oldCollectionLoad = yc.context.loadYouTubeCollection(); await new Promise(setImmediate);
  c("yt-collection-select").value = "different"; c("yt-collection-select").listeners.change();
  oldCollectionResolve(yc.response({ record: collection })); await oldCollectionLoad;
  assert.equal(yc.read("ytCollection"), null);
  assert.doesNotMatch(c("yt-collection-summary").textContent, /公开频道/);
  yc.state.ytCollectionResponse = null;
  c("yt-collection-select").value = collection.id;
  yc.state.ytCollections = [{ ...collection, status: "done", resumable: false, complete: true, classification_complete: true, unknown_count: 0 }];
  await yc.context.loadYouTubeCollection();
  assert.equal(c("yt-collection-resume").disabled, true);
  assert.match(c("yt-collection-summary").textContent, /来源清单完整（转写进度见批量任务）/);
  yc.state.ytCollections = [{ ...yc.state.ytCollections[0], status: "interrupted", resumable: true }];
  await yc.context.loadYouTubeCollection();
  assert.equal(c("yt-collection-resume").disabled, false, "complete checkpoint with interrupted status can finish manually");
  let oldStatusResolve;
  yc.state.ytCollectionResponse = new Promise(resolve => oldStatusResolve = resolve);
  const oldStatusLoad = yc.context.loadYouTubeCollection(true);
  yc.state.ytCollections = [{ ...collection, updated_at: 15, status: "done", resumable: false, complete: true, classification_complete: true, unknown_count: 0 }];
  await yc.context.refreshYouTubeCollections();
  oldStatusResolve(yc.response({ record: { ...collection, updated_at: 12, status: "running", resumable: false } }));
  await oldStatusLoad;
  assert.equal(yc.read("ytCollection.status"), "done", "late detail cannot overwrite a newer terminal list revision");
  yc.state.ytCollectionResponse = null;
  console.log("PASS YouTube collection monitoring keeps platform locking, video history and late detail responses separate");

  yc.state.ytCollectionListResponse = yc.response({ detail: "清单文件损坏，已保留备份" }, false);
  await yc.context.refreshYouTubeCollections();
  assert.equal(c("yt-collection-start").disabled, true);
  assert.equal(c("yt-collection-resume").disabled, true);
  assert.equal(c("yt-collection-select").value, collection.id);
  yc.state.ytCollectionListResponse = null;
  yc.state.ytCollections = [{ ...collection, items: [], item_count: 0, ordinary_count: 0, excluded_count: 0, unknown_count: 0, listing_complete: false, status: "error", message: "无法访问来源" }];
  await yc.context.refreshYouTubeCollections(); await yc.context.loadYouTubeCollection();
  assert.match(c("yt-collection-items").textContent, /尚未取得视频条目/);
  yc.state.ytCollectionActionResponse = yc.response({ detail: "已有其他平台任务运行" }, false);
  await yc.context.runYouTubeCollection(false);
  assert.match(c("yt-collection-message").textContent, /已有其他平台/);
  assert.equal(c("yt-collection-url").value, "https://www.youtube.com/playlist?list=PLnewdraft");
  yc.state.ytCollectionActionResponse = new Error("connection lost");
  await yc.context.runYouTubeCollection(false);
  assert.match(c("yt-collection-message").textContent, /结果未确认/);
  console.log("PASS YouTube collection corruption, empty lists and ambiguous requests preserve history and disable unsafe actions");
  }


  {
    const qf = await fixture(), q = id => qf.nodes.get("#" + id);
    const source = { id: "a".repeat(32), title: "<script>频道标题</script>", status: "done", updated_at: 1,
      complete: true, listing_complete: true, classification_complete: true, ordinary_count: 205, excluded_count: 2, unknown_count: 0, item_count: 207, items: [], resumable: false };
    qf.state.ytCollections = [source];
    await qf.context.refreshYouTubeCollections(); q("yt-collection-select").value = source.id; await qf.context.loadYouTubeCollection();
    q("yt-model").value = "medium"; q("yt-language").value = "en"; q("yt-force").checked = true; q("yt-nosub").checked = true;
    qf.context.updateYouTubeControls();
    assert.equal(q("yt-queue-start").disabled, false);
    assert.match(q("yt-queue-start-summary").textContent, /普通 205 条，排除 2 条/);
    assert.match(q("yt-queue-start-summary").textContent, /medium · en · 本地转写 · 强制/);
    const queue = { id: "b".repeat(32), collection_id: source.id, title: source.title, status: "stopped", updated_at: 2,
      total: 205, processed: 100, success_count: 98, skipped_count: 2, failed_count: 0, pending_count: 105, repair_count: 0,
      batch_index: 2, batch_total: 3, excluded_count: 2, source_total: 207, resumable: true, retryable: false, has_unfinished: true,
      config: { asr_model: "medium", language: "en", prefer_subtitle: false }, run_options: { force: true, no_subtitle: true } };
    qf.state.ytQueueActionResponse = qf.response({ ok: true, record: queue });
    await qf.context.runYouTubeQueue("start");
    assert.equal(qf.state.ytQueueAction.url, `/api/youtube/collections/${source.id}/start`);
    assert.deepEqual(qf.state.ytQueueAction.body, { model: "medium", language: "en", force: true, no_subtitle: true });
    qf.state.ytQueues = [queue]; await qf.context.refreshYouTubeQueues(); q("yt-queue-select").value = queue.id; await qf.context.loadYouTubeQueue();
    assert.equal(q("yt-queue-start").disabled, true, "unfinished queue must not be replaced");
    assert.equal(q("yt-queue-resume").disabled, false); assert.equal(q("yt-queue-retry").disabled, true);
    assert.match(q("yt-queue-summary").textContent, /第 2\/3 批/); assert.match(q("yt-queue-summary").textContent, /排除 2 条/);
    q("yt-url").value = "single video draft"; q("yt-collection-url").value = "collection draft";
    qf.context.showTab("douyin"); qf.context.showTab("youtube");
    assert.equal(q("yt-queue-select").value, queue.id); assert.equal(q("yt-url").value, "single video draft");
    q("yt-model").value = "large-v3"; await qf.context.runYouTubeQueue("resume");
    assert.deepEqual(qf.state.ytQueueAction.body, {}, "resume cannot mix new settings");
    assert.equal(qf.state.ytQueueAction.url, `/api/youtube/queues/${queue.id}/resume`);
    console.log("PASS YouTube queues freeze eligible ordinary scope/settings and preserve independent histories/drafts");

    queue.failed_count = 1; queue.skipped_count = 1; queue.processed = 99; queue.retryable = true; queue.resumable = false; queue.status = "failed"; queue.updated_at = 3;
    await qf.context.refreshYouTubeQueues(); await qf.context.loadYouTubeQueue();
    assert.equal(q("yt-queue-resume").disabled, true); assert.equal(q("yt-queue-retry").disabled, false);
    assert.match(q("yt-queue-summary").textContent, /已完成 99/);
    await qf.context.runYouTubeQueue("retry");
    assert.equal(qf.state.ytQueueAction.url, `/api/youtube/queues/${queue.id}/retry`); assert.deepEqual(qf.state.ytQueueAction.body, {});
    qf.state.snapshot = { run_id: "queue-run", platform: "youtube", running_platform: "youtube", running: true, status: "running",
      operation: "queue", queue_id: queue.id, youtube_queue: queue, record_id: null, counts: {}, current_video: "youtube_AbCdEfGhI12", logs: ["<script>queue log</script>"] };
    await qf.context.syncTask(); await qf.context.syncYouTube();
    assert.match(q("yt-status").textContent, /批量转写/); assert.match(q("yt-progress").textContent, /总计 205/);
    assert.equal(q("yt-start").disabled, true); assert.equal(q("yt-collection-start").disabled, true);
    assert.equal(q("yt-queue-resume").disabled, true); assert.equal(q("yt-queue-retry").disabled, true);
    assert.equal(q("yt-stop").disabled, false); assert.equal(q("dy-stop").disabled, true);
    assert.match(q("yt-log").textContent, /<script>queue log/);
    qf.state.snapshot = { run_id: "", status: "idle", running: false, last_event_id: 0, logs: [] }; await qf.context.syncTask(); await qf.context.syncYouTube();
    Object.assign(queue, { status: "incomplete", processed: 204, success_count: 203, skipped_count: 1, pending_count: 1, failed_count: 0, repair_count: 1, resumable: true, retryable: false, has_unfinished: false, updated_at: 4 });
    await qf.context.refreshYouTubeQueues(); await qf.context.loadYouTubeQueue();
    assert.match(q("yt-queue-summary").textContent, /成品缺件/); assert.equal(q("yt-queue-resume").disabled, false);
    assert.equal(q("yt-queue-start").disabled, false, "completed historical missing output does not permanently block new queues");
    qf.state.ytQueues = [queue, { ...queue, id: "c".repeat(32), has_unfinished: true, status: "stopped" }];
    await qf.context.refreshYouTubeQueues();
    assert.equal(q("yt-queue-resume").disabled, true, "old completed queue repair waits for the unfinished queue");
    assert.match(q("yt-queue-summary").textContent, /另有未结束/);
    assert.equal(q("yt-queue-load").disabled, false, "other queues remain readable");
    qf.state.ytQueues = [queue]; await qf.context.refreshYouTubeQueues();
    source.complete = false; source.unknown_count = 1; source.updated_at = 5; await qf.context.refreshYouTubeCollections();
    assert.equal(q("yt-queue-start").disabled, true);
    source.complete = true; source.unknown_count = 0; source.ordinary_count = 0; source.updated_at = 6; await qf.context.refreshYouTubeCollections();
    assert.equal(q("yt-queue-start").disabled, true);
    console.log("PASS YouTube queue retry, repair and cross-platform monitoring stay separate from source and video tasks");

    qf.state.ytQueueListResponse = qf.response({ detail: "队列文件损坏，已保留" }, false); await qf.context.refreshYouTubeQueues();
    assert.equal(q("yt-queue-resume").disabled, true); assert.equal(q("yt-queue-select").value, queue.id);
    qf.state.ytQueueListResponse = qf.response({ records: {} }); await qf.context.refreshYouTubeQueues();
    assert.equal(q("yt-queue-resume").disabled, true); assert.match(qf.read("loadErrors.get(\"youtube-queues\")"), /响应不完整/);
    qf.state.ytQueueListResponse = null; await qf.context.refreshYouTubeQueues();
    let resolveOldQueue; qf.state.ytQueueResponse = new Promise(resolve => resolveOldQueue = resolve);
    const oldQueueLoad = qf.context.loadYouTubeQueue(); await new Promise(setImmediate);
    q("yt-queue-select").value = ""; q("yt-queue-select").listeners.change();
    resolveOldQueue(qf.response({ record: queue })); await oldQueueLoad; assert.equal(qf.read("ytQueue"), null);
    qf.state.ytQueueResponse = null; q("yt-queue-select").value = queue.id; await qf.context.loadYouTubeQueue();
    qf.state.ytQueueActionResponse = qf.response({ detail: "已有其他任务运行" }, false); await qf.context.runYouTubeQueue("resume");
    assert.match(q("yt-queue-message").textContent, /已有其他任务/);
    qf.state.ytQueueActionResponse = new Error("connection lost"); await qf.context.runYouTubeQueue("resume");
    assert.match(q("yt-queue-message").textContent, /结果未确认/); assert.equal(q("yt-collection-url").value, "collection draft");
    console.log("PASS YouTube queue errors and late responses keep frozen selection safe without automatic retries");
  }

  {
    const qa = await fixture(), q = id => qa.nodes.get("#" + id);
    const source = { id: "a".repeat(32), status: "done", updated_at: 1, complete: true, ordinary_count: 2, unknown_count: 0, items: [] };
    const queue = { id: "b".repeat(32), title: "Keep my queue", status: "stopped", updated_at: 2,
      total: 2, processed: 1, pending_count: 1, failed_count: 0, success_count: 1, resumable: true,
      retryable: false, abandonable: true, has_unfinished: true, items: [{ id: "youtube_AbCdEfGhI12", status: "success" }],
      config: { asr_model: "medium" }, run_options: { language: "en" } };
    qa.state.ytCollections = [source]; qa.state.ytQueues = [queue];
    await qa.context.refreshYouTubeCollections(); q("yt-collection-select").value = source.id; await qa.context.loadYouTubeCollection();
    await qa.context.refreshYouTubeQueues(); q("yt-queue-select").value = queue.id; await qa.context.loadYouTubeQueue();
    assert.equal(q("yt-queue-abandon").disabled, false);
    assert.equal(typeof q("yt-queue-abandon").listeners.click, "function");
    assert.match(html, /结束并保留记录/);
    assert.match(html, /已有音频和稿件继续保留/);
    for (const [name, value] of [["ytBusy", true], ["taskBusy", true], ["taskStateKnown", false], ["ytKnown", false], ["ytQueuesKnown", false]]) {
      const previous = qa.read(name); qa.read(`${name} = ${value}`); qa.context.updateYouTubeControls();
      assert.equal(q("yt-queue-abandon").disabled, true, name + " must lock abandon");
      const count = qa.state.calls.length; await qa.context.runYouTubeQueue("abandon");
      assert.equal(qa.state.calls.length, count, "disabled abandon cannot submit");
      qa.read(`${name} = ${previous}`);
    }
    q("yt-queue-select").value = "other"; qa.context.updateYouTubeControls();
    assert.equal(q("yt-queue-abandon").disabled, true, "stale detail cannot abandon another selected queue");
    q("yt-queue-select").value = queue.id; qa.context.updateYouTubeControls();
    qa.state.ytQueueActionResponse = qa.response({ detail: "已有其他平台任务运行" }, false);
    await qa.context.runYouTubeQueue("abandon");
    assert.match(q("yt-queue-message").textContent, /已有其他平台/);
    assert.equal(q("yt-queue-start").disabled, true, "rejected abandon cannot release current queue");
    qa.state.ytQueueActionResponse = new Error("connection lost"); await qa.context.runYouTubeQueue("abandon");
    assert.match(q("yt-queue-message").textContent, /结果未确认/);
    const abandoned = { ...queue, status: "abandoned", updated_at: 3, abandonable: false, has_unfinished: false, message: "已结束，可恢复" };
    qa.state.ytQueues = [abandoned]; qa.state.ytQueueActionResponse = qa.response({ ok: true, record: abandoned });
    await qa.context.runYouTubeQueue("abandon");
    assert.equal(qa.state.ytQueueAction.url, `/api/youtube/queues/${queue.id}/abandon`);
    assert.deepEqual(qa.state.ytQueueAction.body, {});
    assert.equal(q("yt-queue-abandon").disabled, true); assert.equal(q("yt-queue-start").disabled, false);
    assert.equal(q("yt-queue-resume").disabled, false); assert.equal(q("yt-queue-select").value, queue.id);
    assert.match(q("yt-queue-summary").textContent, /已结束，可恢复/);
    assert.match(q("yt-queue-message").textContent, /记录、音频与稿件均保留/);
    assert.deepEqual(JSON.parse(qa.read("JSON.stringify(ytQueue.items)")), queue.items);
    await qa.context.runYouTubeQueue("resume");
    assert.equal(qa.state.ytQueueAction.url, `/api/youtube/queues/${queue.id}/resume`);
    Object.assign(abandoned, { failed_count: 1, resumable: false, retryable: true, updated_at: 4 });
    await qa.context.refreshYouTubeQueues(); await qa.context.loadYouTubeQueue();
    assert.equal(q("yt-queue-retry").disabled, false, "abandoned failed items remain retryable");
    qa.state.ytQueues.push({ ...queue, id: "c".repeat(32) }); await qa.context.refreshYouTubeQueues();
    assert.equal(q("yt-queue-resume").disabled, true); assert.equal(q("yt-queue-retry").disabled, true);
    console.log("PASS YouTube queue end preserves history, releases new queues and keeps busy/stale/error guards and later recovery");
  }

  console.log("ok - YouTube shared SSE is platform-isolated and safe text, global conflicts/unknown state lock actions, uncertain requests preserve drafts");

  const dy = await fixture();
  const dyInput = "https://jingxuan.douyin.com/m/video/7615073301408320802";
  dy.nodes.get("#r-bvids").value = "BV1aaaaaaaaa";
  dy.nodes.get("#dy-urls").value = dyInput;
  dy.nodes.get("#dy-urls").listeners.input();
  assert.equal(dy.nodes.get("#dy-start").disabled, true, "preview is required");
  await dy.context.previewDouyin();
  assert.equal(dy.state.dyPreviewBody.platform, "douyin");
  assert.equal(dy.state.dyPreviewBody.urls[0], dyInput);
  assert.equal(dy.nodes.get("#dy-start").disabled, false);
  await dy.context.douyinAction("start");
  assert.equal(dy.state.dyAction.url, "/api/tasks/start?platform=douyin");
  assert.equal(dy.state.dyAction.body.platform, "douyin");
  assert.equal(dy.state.dyAction.body.task_record_id, dy.state.dyRecords[0].id);
  assert.equal(dy.state.records.length, 0);
  assert.equal(dy.nodes.get("#r-bvids").value, "BV1aaaaaaaaa");
  assert.match(dy.nodes.get("#dy-preview-result").textContent, /7615073301408320802/);
  console.log("ok - Douyin preview and start preserve string identity and save only its own history");

  let resolvePreview;
  dy.state.dyPreviewResponse = new Promise(resolve => { resolvePreview = resolve; });
  const stalePreview = dy.context.previewDouyin();
  dy.nodes.get("#dy-urls").value = "https://www.douyin.com/video/7545420167690341641";
  dy.nodes.get("#dy-urls").listeners.input();
  dy.context.showTab("run");
  resolvePreview(dy.response({ accepted: [{ id: "douyin_7615073301408320802", platform: "douyin" }], duplicates: [], rejected: [] }));
  await stalePreview;
  assert.equal(dy.read("dyPreviewInput"), null);
  assert.equal(dy.nodes.get("#dy-start").disabled, true);
  assert.equal(dy.nodes.get("#dy-preview-result").hidden, true);
  assert.match(dy.nodes.get("#dy-urls").value, /7545420167690341641/);
  console.log("ok - late Douyin preview cannot authorize changed drafts or overwrite the B站 page");

  dy.state.snapshot = { run_id: "dy-run", running: true, status: "running", platform: "douyin", running_platform: "douyin", last_event_id: 10,
    stage: "transcribe", current_video: "douyin_7615073301408320802", counts: { success: 1 }, logs: ["仅抖音日志"] };
  await dy.context.syncTask();
  assert.match(dy.nodes.get("#global-task-summary").textContent, /抖音任务/);
  assert.equal(dy.nodes.get("#btn-stop").disabled, true);
  assert.equal(dy.nodes.get("#btn-start").disabled, true);
  assert.equal(dy.nodes.get("#dy-stop").disabled, false);
  assert.equal(dy.nodes.get("#log-box").textContent.includes("仅抖音日志"), false);
  assert.match(dy.nodes.get("#dy-log").textContent, /仅抖音日志/);
  await dy.state.streams.at(-1).onmessage({ data: JSON.stringify({ type: "log", platform: "douyin", run_id: "dy-run", id: 11, text: "抖音后续日志" }) });
  assert.match(dy.nodes.get("#dy-log").textContent, /抖音后续日志/);
  assert.equal(dy.nodes.get("#log-box").textContent.includes("抖音后续日志"), false);
  await dy.context.douyinAction("stop");
  assert.equal(dy.state.dyAction.url, "/api/tasks/stop?platform=douyin");
  console.log("ok - global video ownership disables foreign controls and routes live logs only to Douyin");

  dy.state.snapshot = { run_id: "dy-run", running: false, status: "paused", platform: "douyin", logs: [] };
  dy.state.dySnapshot = { pending_count: 1, failed_count: 1, resumable: true, request_policy: { paused: true, reason: "合成验证提示", retry_at: Date.now() / 1000 + 300 } };
  await dy.context.syncTask();
  assert.equal(dy.nodes.get("#dy-recheck").disabled, true);
  assert.equal(dy.nodes.get("#dy-cancel-cooldown").disabled, false);
  assert.equal(dy.nodes.get("#dy-resume").disabled, true);
  await dy.context.douyinAction("cancel-cooldown");
  assert.equal(dy.state.dyAction.url, "/api/tasks/cancel-cooldown?platform=douyin");
  dy.state.dySnapshot.request_policy.retry_at = 0;
  await dy.context.syncTask();
  assert.equal(dy.nodes.get("#dy-recheck").disabled, false);
  assert.equal(dy.nodes.get("#dy-resume").disabled, true);
  assert.equal(dy.nodes.get("#request-policy").hidden, true, "Douyin pause must not become B站 policy");
  dy.state.dySnapshot.request_policy = {};
  await dy.context.syncTask();
  assert.equal(dy.nodes.get("#dy-resume").disabled, false);
  assert.equal(dy.nodes.get("#dy-retry").disabled, false);
  assert.equal(dy.nodes.get("#dy-start").disabled, true, "pending batch cannot be replaced by new inputs");
  console.log("ok - Douyin pending and pause stay independent, cooldown cancellation does not imply recovery");

  const dyHistory = await fixture();
  const savedDy = { id: "d".repeat(32), platform: "douyin", status: "done", inputs: { urls: dyInput }, run_options: { model: "small", language: "zh", force: true } };
  dyHistory.state.dyRecords.push(savedDy);
  await dyHistory.context.refreshDouyinRecords();
  assert.match(dyHistory.nodes.get("#dy-record-select").textContent, /已完成/);
  assert.doesNotMatch(dyHistory.nodes.get("#dy-record-select").textContent, /\bdone\b/);
  dyHistory.nodes.get("#dy-record-select").value = savedDy.id;
  let resolveHistory;
  dyHistory.state.dyRecordResponse = new Promise(resolve => { resolveHistory = resolve; });
  const staleHistory = dyHistory.context.loadDouyinRecord();
  dyHistory.context.showTab("run");
  dyHistory.nodes.get("#dy-urls").value = "new draft";
  dyHistory.nodes.get("#dy-urls").listeners.input();
  resolveHistory(dyHistory.response(savedDy));
  await staleHistory;
  assert.equal(dyHistory.nodes.get("#dy-urls").value, "new draft");
  assert.equal(dyHistory.read("dyRecord"), null);
  dyHistory.state.dyRecordResponse = null;
  dyHistory.nodes.get("#dy-record-select").value = savedDy.id;
  await dyHistory.context.loadDouyinRecord();
  assert.equal(dyHistory.nodes.get("#dy-model").value, "small");
  assert.equal(dyHistory.nodes.get("#dy-force").checked, true);
  assert.equal(dyHistory.nodes.get("#dy-start").disabled, true);
  assert.equal(dyHistory.nodes.get("#tab-run").hidden, false, "history response must not change the user's current page");
  console.log("ok - Douyin history restores only its own draft and ignores a superseded response");

  const collections = await fixture(), collectionNode = id => collections.nodes.get("#" + id);
  const collectionItems = Array.from({ length: 205 }, (_, index) => {
    const id = "754542016769034" + String(index).padStart(5, "0");
    return { id: "douyin_" + id, video_id: id, source_url: "https://www.douyin.com/video/" + id, title: index ? "视频 " + index : "<script>标题按文本显示</script>" };
  });
  const collection = { id: "c".repeat(32), url: "https://www.douyin.com/collection/7545420167690341641", kind: "mix", items: collectionItems, pages: 11, complete: false, message: "停止时已保存" };
  collections.state.dyCollections.push(collection);
  await collections.context.refreshDouyinCollections();
  collectionNode("dy-collection-select").value = collection.id;
  collectionNode("dy-collection-select").listeners.change();
  await collections.context.loadDouyinCollection();
  assert.match(collectionNode("dy-collection-status").textContent, /部分清单.*205.*11.*停止时已保存/);
  assert.equal(collectionNode("dy-collection-start").disabled, true);
  assert.equal(collectionNode("dy-collection-resume").disabled, false);
  assert.equal(collectionNode("dy-collection-items").children.length, 100);
  assert.match(collectionNode("dy-collection-items").textContent, /<script>标题按文本显示<\/script>/);
  assert.equal(collectionNode("dy-collection-items").firstElementChild.tagName, "LI");
  collectionNode("dy-collection-page").value = "2";
  collectionNode("dy-collection-page").listeners.change();
  assert.equal(collectionNode("dy-collection-items").children.length, 5);
  collectionNode("dy-collection-fill").listeners.click();
  assert.equal(collectionNode("dy-urls").value.split("\n").length, 5);
  assert.match(collectionNode("dy-draft-status").textContent, /第 3 页.*部分清单/);
  assert.equal(collectionNode("dy-start").disabled, true, "imported page still needs explicit preview");
  assert.equal(collections.read("dyRecord"), null);
  await collections.context.douyinCollectionAction("resume");
  assert.deepEqual(collections.state.dyCollectionAction.body, { record_id: collection.id });
  collection.complete = true;
  collections.state.dySnapshot = { douyin_collection: collection, douyin_queue: { collection_id: collection.id, total: 205, processed: 100, failed_count: 1, status: "done_with_failures" }, pending_count: 105, failed_count: 1, resumable: true };
  await collections.context.syncTask();
  assert.match(collectionNode("dy-queue-progress").textContent, /205.*100.*1.*当前批有失败.*重试后继续/);
  assert.equal(collectionNode("dy-resume").disabled, true, "failed collection batch must be retried before advancing");
  assert.equal(collectionNode("dy-collection-start").disabled, true, "existing queue cannot be replaced");
  collections.state.dySnapshot.douyin_queue = { ...collections.state.dySnapshot.douyin_queue, active_failed_count: 0, repairing: true };
  await collections.context.syncTask();
  assert.equal(collectionNode("dy-resume").disabled, false, "old batch failure must not block unfinished artifact repair");
  assert.equal(collectionNode("dy-retry").disabled, true, "old batch failure is not a current repair failure");
  assert.match(collectionNode("dy-queue-progress").textContent, /先继续补齐缺失稿件.*补齐后再处理原批失败/);
  assert.doesNotMatch(collectionNode("dy-queue-progress").textContent, /当前批有失败时/);
  await collections.context.douyinAction("resume");
  assert.equal(collections.state.dyAction.url, "/api/tasks/resume?platform=douyin");
  collections.state.dySnapshot.failed_count = 2;
  collections.state.dySnapshot.douyin_queue = { ...collections.state.dySnapshot.douyin_queue, failed_count: 2, active_failed_count: 1 };
  await collections.context.syncTask();
  assert.equal(collectionNode("dy-resume").disabled, true, "current repair failure must be retried before resuming");
  assert.equal(collectionNode("dy-retry").disabled, false);
  assert.match(collectionNode("dy-queue-progress").textContent, /失败 2 条.*补齐稿件时有失败.*先只重试失败项/);
  await collections.context.douyinAction("retry");
  assert.equal(collections.state.dyAction.url, "/api/tasks/retry?platform=douyin");
  collections.state.dySnapshot.douyin_queue = { ...collections.state.dySnapshot.douyin_queue, settling: true };
  await collections.context.syncTask();
  assert.match(collectionNode("dy-queue-progress").textContent, /缺失稿件已补齐.*继续收尾或重试原批失败项/);
  assert.doesNotMatch(collectionNode("dy-queue-progress").textContent, /补齐稿件时有失败/);
  assert.equal(collectionNode("dy-retry").disabled, false, "settled repair exposes original batch retry");
  console.log("ok - artifact repair actions use current failures while preserving old batch failure totals");
  collections.state.dySnapshot = { douyin_collection: collection };
  await collections.context.syncTask();
  assert.equal(collectionNode("dy-collection-start").disabled, false);
  assert.match(collectionNode("dy-collection-status").textContent, /清单完整/);
  collectionNode("dy-model").value = "small";
  collectionNode("dy-language").value = "zh";
  collectionNode("dy-force").checked = true;
  await collections.context.douyinCollectionAction("start");
  assert.equal(collections.state.dyCollectionAction.url, "/api/douyin/collections/" + collection.id + "/start");
  assert.deepEqual(collections.state.dyCollectionAction.body, { model: "small", language: "zh", force: true });
  assert.equal(collections.state.dyRecords.length, 0, "whole collection never saves a manual 100-item record");
  assert.equal(collections.state.records.length, 0, "Douyin collections do not change B站 records");
  console.log("ok - Douyin collection completeness, bounded preview, partial import and record-ID start preserve task boundaries");

  const otherCollection = { ...collection, id: "a".repeat(32), url: "https://www.douyin.com/user/other_author", kind: "author", items: collectionItems.slice(0, 2) };
  collections.state.dyCollections.push(otherCollection);
  await collections.context.refreshDouyinCollections();
  collectionNode("dy-collection-select").value = otherCollection.id;
  collectionNode("dy-collection-select").listeners.change();
  let resolveCollection;
  collections.state.dyCollectionResponse = new Promise(resolve => { resolveCollection = resolve; });
  const collectionLoad = collections.context.loadDouyinCollection();
  collectionNode("dy-collection-url").value = "new source draft";
  collectionNode("dy-collection-url").listeners.input();
  resolveCollection(collections.response(otherCollection));
  await collectionLoad;
  assert.equal(collectionNode("dy-collection-url").value, "new source draft");
  assert.equal(collections.read("dyCollection.id"), collection.id);
  collections.state.dyCollectionResponse = null;
  await collections.context.loadDouyinCollection();
  await collections.context.syncTask();
  assert.equal(collections.read("dyCollection.id"), otherCollection.id, "idle snapshot must not replace the chosen history");
  await collections.context.douyinCollectionAction("start");
  assert.equal(collections.read("dyCollection.id"), otherCollection.id, "starting a saved collection keeps its preview rather than the latest collected source");
  collections.state.dySnapshot = { request_policy: { paused: true, retry_at: 0 }, douyin_collection: collection };
  await collections.context.syncTask();
  assert.equal(collectionNode("dy-collect").disabled, true);
  assert.equal(collectionNode("dy-collection-start").disabled, true);
  assert.equal(collectionNode("dy-recheck").disabled, false);
  collections.state.dySnapshot = {};
  collections.state.snapshot = { ...collections.state.snapshot, running: true, status: "running", platform: "bilibili", running_platform: "bilibili" };
  await collections.context.syncTask();
  assert.equal(collectionNode("dy-collect").disabled, true);
  assert.equal(collectionNode("dy-collection-start").disabled, true);
  assert.equal(collectionNode("dy-stop").disabled, true);
  assert.equal(collectionNode("dy-collection-url").disabled, false, "foreign tasks allow local source drafts");
  collections.state.streams.at(-1).onerror();
  for (const id of ["dy-collect", "dy-collection-resume", "dy-collection-start", "dy-collection-load", "dy-collection-fill"]) assert.equal(collectionNode(id).disabled, true);
  console.log("ok - collection history races, selected source, pause and unknown/foreign task locks are isolated");

  const anchoredCollection = await fixture(), anchoredNode = id => anchoredCollection.nodes.get("#" + id);
  const anchoredUrl = "https://www.douyin.com/user/test-author?modal_id=7437542945395395874";
  const anchoredRecord = { ...collection, id: "b".repeat(32), kind: "video_mix", source_id: "7437542945395395874", url: anchoredUrl, items: collectionItems.slice(0, 2) };
  anchoredCollection.state.dyCollections.push(anchoredRecord);
  await anchoredCollection.context.refreshDouyinCollections();
  assert.match(anchoredNode("dy-collection-select").textContent, /视频所属合集/);
  anchoredNode("dy-collection-select").value = anchoredRecord.id;
  anchoredNode("dy-collection-select").listeners.change();
  await anchoredCollection.context.loadDouyinCollection();
  assert.match(anchoredNode("dy-collection-source").textContent, /^视频所属合集/);
  assert.doesNotMatch(anchoredNode("dy-collection-source").textContent, /博主作品/);
  assert.equal(anchoredNode("dy-collection-url").value, anchoredUrl);
  await anchoredCollection.context.douyinCollectionAction("collect");
  assert.deepEqual(anchoredCollection.state.dyCollectionAction.body, { url: anchoredUrl }, "anchor URL goes unchanged to backend, with no inferred collection ID");
  assert.match(html, /主页视频弹窗链接按该视频所属合集采集/);
  console.log("ok - video-anchored collection identity is distinct from author posts and never inferred by the browser");

  dy.state.streams.at(-1).onerror();
  for (const id of ["dy-preview", "dy-start", "dy-stop", "dy-resume", "dy-retry", "dy-recheck", "dy-cancel-cooldown", "dy-load-record", "dy-save-record"]) {
    assert.equal(dy.nodes.get("#" + id).disabled, true, id + " must lock on unknown global state");
  }
  const previousAction = dy.state.dyAction;
  await dy.context.douyinAction("resume");
  assert.equal(dy.state.dyAction, previousAction, "disconnected controls cannot submit");
  await dy.context.syncTask();
  assert.equal(dy.nodes.get("#dy-resume").disabled, false);
  dy.state.snapshot = { ...dy.state.snapshot, status: "running", running: true, platform: "bilibili", running_platform: "bilibili" };
  dy.context.showSnapshot(dy.state.snapshot);
  assert.equal(dy.nodes.get("#dy-stop").disabled, true);
  assert.equal(dy.nodes.get("#dy-resume").disabled, true);
  console.log("ok - unknown task state locks every Douyin control and restored ownership prevents a foreign stop");

  const dyUnknown = await fixture();
  dyUnknown.state.dySnapshot = { request_policy: { paused: true, retry_at: Date.now() / 1000 + 300 }, resumable: true, pending_count: 1 };
  await dyUnknown.context.syncDouyin();
  assert.equal(dyUnknown.state.timers.size, 1);
  dyUnknown.state.dyTasksResponse = dyUnknown.response({ detail: "isolated state unavailable" }, false);
  await dyUnknown.context.syncDouyin();
  assert.equal(dyUnknown.state.timers.size, 0, "a stale cooldown must not mark failed state as known later");
  assert.equal(dyUnknown.read("dyKnown"), false);
  assert.equal(dyUnknown.nodes.get("#dy-cancel-cooldown").disabled, true);
  console.log("ok - unavailable Douyin state cancels its old cooldown timer without unlocking controls");
  state.snapshot = { run_id: "test-run", status: "running", running: true, last_event_id: 7, logs: ["before disconnect"] };
  await context.syncTask();

  for (const failure of [new Error("offline"), response({ detail: "temporary server failure" }, false)]) {
    const oldStream = state.streams.at(-1);
    state.nextTasks.push(failure);
    await context.syncTask();
    assert.equal(oldStream.closed, true);
    assert.notEqual(state.streams.at(-1), oldStream);
    assert.equal(state.streams.at(-1).closed, false, "failure must restore an EventSource");
    assert.equal(state.timers.size, 1);
    const [timer] = state.timers.values();
    assert.equal(timer.delay, 3000);
    const before = nodes.get("#log-box").textContent;
    await oldStream.onmessage({ data: JSON.stringify({ type: "log", run_id: "test-run", id: 999, text: "stale stream" }) });
    assert.equal(nodes.get("#log-box").textContent, before);
    assert.equal(read("taskCursor"), 7);

    state.snapshot = { ...state.snapshot, last_event_id: 7, logs: ["restored snapshot"] };
    await timer.fn();
    assert.equal(state.timers.size, 0);
    assert.equal(nodes.get("#log-box").textContent, "restored snapshot");
    assert.equal(nodes.get("#btn-start").disabled, true);
    assert.ok(!nodes.get("#run-msg").textContent.includes("正在重连"), "successful recovery must clear the temporary error");
    assert.match(state.streams.at(-1).url, /after=7&run_id=test-run/);
  }

  const libraryCalls = state.calls.filter((url) => url === "/api/library").length;
  state.snapshot = { ...state.snapshot, running: false, status: "done", last_event_id: 8 };
  await context.syncTask();
  await new Promise(setImmediate);
  assert.equal(state.calls.filter((url) => url === "/api/library").length, libraryCalls + 1, "terminal snapshot must refresh the library without a terminal SSE event");
  assert.equal(nodes.get("#btn-start").disabled, false);
  console.log("ok - network/500 recovery, stale streams and terminal snapshot");

  const disconnected = state.streams.at(-1);
  disconnected.onerror();
  assert.match(nodes.get("#run-msg").textContent, /当前显示可能滞后/);
  assert.equal(nodes.get("#run-msg").className, "form-msg warn");
  disconnected.onopen();
  await context.syncTask();
  assert.equal(nodes.get("#run-msg").textContent, "");
  nodes.get("#run-msg").className = "form-msg err";
  await context.syncTask();
  assert.equal(nodes.get("#run-msg").className, "form-msg");
  nodes.get("#run-msg").textContent = "暂时无法同步任务状态，正在重连…";
  await state.streams.at(-1).onmessage({ data: JSON.stringify({ type: "snapshot", snapshot: state.snapshot }) });
  assert.equal(nodes.get("#run-msg").textContent, "", "authoritative SSE snapshot must also clear reconnect warning");
  console.log("ok - disconnected stream is visible and recovered state clears stale error styling");

  const uncertainStart = await fixture();
  uncertainStart.nodes.get("#r-bvids").value = "BV1qrstuvwxy";
  const startFetch = uncertainStart.context.fetch;
  let releaseStart;
  const submitted = new Promise(resolve => { releaseStart = resolve; });
  uncertainStart.context.fetch = async (url, options) => {
    if (url !== "/api/tasks/start") return startFetch(url, options);
    await submitted;
    uncertainStart.state.snapshot = {...uncertainStart.state.snapshot, status: "running", running: true, run_id: "accepted"};
    throw new TypeError("lost response");
  };
  const starting = uncertainStart.nodes.get("#btn-start").listeners.click();
  await new Promise(setImmediate);
  assert.equal(uncertainStart.nodes.get("#btn-start").disabled, true);
  assert.equal(uncertainStart.nodes.get("#r-platform").disabled, true);
  releaseStart();
  await starting;
  assert.equal(uncertainStart.read("taskBusy"), true);
  assert.equal(uncertainStart.nodes.get("#btn-start").disabled, true, "a lost start response must not authorize duplicate execution");

  nodes.get("#log-box").replaceChildren();
  for (let i = 0; i < 1005; i++) context.appendLog("line " + i + "\n");
  assert.equal(nodes.get("#log-box").childElementCount, 1000);
  assert.equal(nodes.get("#log-box").firstElementChild.textContent, "line 5\n");
  assert.equal(nodes.get("#log-box").children.at(-1).textContent, "line 1004\n");
  context.appendLog("本轮扫描 1，成功 1，失败 0，跳过 0；累计完成 5\n");
  assert.equal(nodes.get("#log-box").children.at(-1).className, "ok", "zero failures must not look like an error");
  context.appendLog("本轮扫描 2，成功 1，失败 1，跳过 0；累计完成 5\n");
  assert.equal(nodes.get("#log-box").children.at(-1).className, "err");
  console.log("ok - visible log history is bounded");

  state.article = { bvid: "BV1qrstuvwxy", md: "", srt: "", txt: "<script>private text, not HTML</script>" };
  await context.openReader({ bvid: state.article.bvid, title: "sample", up: "author", date: "", source: "asr:medium", chars: 12 });
  assert.equal(read("currentView"), "txt");
  assert.equal(nodes.get("#reader").open, true);
  assert.equal(nodes.get("#reader-body").children.at(-1).tagName, "PRE");
  assert.equal(nodes.get("#reader-body").children.at(-1).textContent, state.article.txt);
  console.log("ok - TXT-only article remains readable as plain text");

  const paused = { run_id: "pause-run", status: "paused", running: false, last_event_id: 10,
    failed_items: [{ bvid: "BV1qrstuvwxy", stage: "subtitle", reason: "等待检查" }],
    pending_count: 2, list_incomplete: true, resumable: true,
    request_policy: { paused: true, retry_at: Date.now() / 1000 + 1800, reason: "平台拦截或疑似拦截（HTTP 412）",
      operation_label: "读取 UP 主清单 · UID 123456 · 第 2 页（每页 5 条）" } };
  context.showSnapshot(paused);
  for (const name of ["#btn-start", "#btn-retry", "#btn-resume", "#btn-recheck"]) assert.equal(nodes.get(name).disabled, true);
  assert.equal(nodes.get("#btn-test").disabled, false, "model checks remain available during cooldown");
  assert.match(nodes.get("#task-pending").textContent, /已知未处理 2/);
  assert.match(nodes.get("#task-pending").textContent, /数量未知/);
  assert.match(nodes.get("#request-policy-detail").textContent, /最早可检查/);
  assert.match(nodes.get("#request-policy-detail").textContent, /HTTP 412/);
  assert.match(nodes.get("#request-policy-detail").textContent, /第 2 页/);
  const cooldownTimer = read("policyTimer");
  assert.ok(state.timers.has(cooldownTimer));
  state.streams.at(-1).onerror();
  assert.equal(state.timers.has(cooldownTimer), false, "a stale cooldown callback cannot restore task state after disconnect");
  assert.equal(read("taskStateKnown"), false);
  assert.equal(nodes.get("#btn-recheck").disabled, true);
  context.showSnapshot({ ...paused, request_policy: { ...paused.request_policy, retry_at: 1 } });
  assert.equal(nodes.get("#btn-start").disabled, true, "elapsed cooldown must not start a new unrelated task");
  assert.equal(nodes.get("#btn-retry").disabled, false);
  assert.equal(nodes.get("#btn-resume").disabled, false);
  assert.equal(nodes.get("#btn-recheck").disabled, false);
  assert.equal(nodes.get("#btn-test").disabled, false);
  assert.match(nodes.get("#request-policy-detail").textContent, /不会自动恢复/);
  assert.match(nodes.get("#request-policy-detail").textContent, /不代表平台已恢复/);
  context.showSnapshot({ ...paused, running: true, status: "running", stage: "recheck" });
  assert.match(nodes.get("#request-policy-detail").textContent, /正在检查原失败操作/);
  assert.ok(!nodes.get("#request-policy-detail").textContent.includes("不会发起平台请求"));
  assert.match(nodes.get("#task-progress").textContent, /检查原失败操作/);
  context.showSnapshot(state.snapshot);
  console.log("ok - pause, unknown remainder, manual resume and expired cooldown stay distinct");

  state.snapshot = { ...paused, failed_items: [], pending_count: 0, list_incomplete: false, resumable: false,
    request_policy: { ...paused.request_policy, retry_at: 1 } };
  context.showSnapshot(state.snapshot);
  assert.equal(nodes.get("#btn-recheck").disabled, false, "no saved batch must not strand recovery");
  state.snapshot = { ...state.snapshot, status: "running", running: true, checking: true };
  await nodes.get("#btn-recheck").listeners.click();
  assert.equal(state.calls.filter(url => url === "/api/tasks/recheck").length, 1);
  for (const name of ["#btn-start", "#btn-stop", "#btn-recheck"]) assert.equal(nodes.get(name).disabled, true);
  assert.match(nodes.get("#request-policy-detail").textContent, /不会自动续跑/);
  assert.match(nodes.get("#status-text").textContent, /正在检查是否恢复/);
  state.snapshot = { ...state.snapshot, running: false, checking: false, check_succeeded: true, status: "incomplete",
    request_policy: { paused: false }, message: "原失败操作检查通过，可以继续本批或开始新任务。" };
  context.showSnapshot(state.snapshot);
  assert.equal(nodes.get("#btn-start").disabled, false);
  assert.equal(nodes.get("#request-policy").hidden, true);
  assert.equal(nodes.get("#run-msg").className, "form-msg ok");
  state.recheckResponse = response({ detail: "平台仍返回 HTTP 412" }, false);
  state.snapshot = paused;
  await nodes.get("#btn-recheck").listeners.click();
  assert.match(nodes.get("#run-msg").textContent, /HTTP 412/);
  assert.equal(nodes.get("#btn-recheck").disabled, true);
  console.log("ok - independent recovery works without pending items, explains failures and unlocks new tasks after success");

  state.snapshot = paused;
  context.showSnapshot(paused);
  assert.equal(nodes.get("#btn-cancel-cooldown").disabled, false);
  let finishOldSnapshot;
  state.nextTasks.push({ ok: true, json: () => new Promise(resolve => { finishOldSnapshot = resolve; }) });
  const oldSnapshot = context.syncTask();
  await new Promise(setImmediate);
  const beforeCancel = state.calls.length;
  const cancellation = nodes.get("#btn-cancel-cooldown").listeners.click();
  await new Promise(setImmediate);
  finishOldSnapshot(paused);
  await oldSnapshot;
  await cancellation;
  assert.equal(nodes.get("#btn-recheck").disabled, false);
  assert.equal(nodes.get("#btn-start").disabled, true);
  assert.equal(nodes.get("#btn-cancel-cooldown").disabled, true);
  assert.match(nodes.get("#run-msg").textContent, /本地冷却已取消/);
  assert.match(nodes.get("#request-policy-detail").textContent, /HTTP 412/);
  assert.ok(!state.calls.slice(beforeCancel).some(url => ["/api/tasks/start", "/api/tasks/recheck", "/api/tasks/resume"].includes(url)));
  await context.syncTask();
  assert.equal(nodes.get("#btn-recheck").disabled, false);
  context.showSnapshot({ ...paused, status: "running", running: true, checking: true });
  assert.equal(nodes.get("#btn-cancel-cooldown").disabled, true);
  const busyCalls = state.calls.length;
  await nodes.get("#btn-cancel-cooldown").listeners.click();
  assert.equal(state.calls.length, busyCalls);
  for (const failure of [response({ detail: "任务运行中" }, false), new Error("network disconnected")]) {
    state.snapshot = paused;
    context.showSnapshot(paused);
    state.cancelResponse = failure;
    await nodes.get("#btn-cancel-cooldown").listeners.click();
    assert.equal(nodes.get("#btn-recheck").disabled, true);
    assert.equal(nodes.get("#run-msg").className, "form-msg warn");
    assert.doesNotMatch(nodes.get("#run-msg").textContent, /已取消/);
  }
  state.cancelResponse = null;
  console.log("ok - manual cooldown cancellation keeps pause, survives refresh and never starts platform work");

  const waiting = { run_id: "wait-run", status: "running", running: true, stage: "wait",
    current_video: "BV1aaaaaaaaa", wait_seconds: 75, wait_until: Date.now() / 1000 + 75,
    request_policy: { paused: false }, counts: { success: 0, skipped: 2 } };
  context.showSnapshot(waiting);
  assert.equal(nodes.get("#status-text").textContent, "任务间隔等待中…");
  assert.match(nodes.get("#task-progress").textContent, /本次等待 75 秒/);
  assert.match(nodes.get("#task-progress").textContent, /可立即停止/);
  assert.equal(nodes.get("#btn-stop").textContent, "停止等待");
  assert.equal(nodes.get("#btn-stop").disabled, false);
  context.showSnapshot({ ...waiting, status: "stopping" });
  assert.equal(nodes.get("#status-text").textContent, "正在停止等待…");
  context.showSnapshot({ ...waiting, status: "stopped", running: false, stage: "", wait_until: null });
  assert.equal(nodes.get("#btn-stop").textContent, "停止");
  assert.doesNotMatch(nodes.get("#task-progress").textContent, /预计/);
  console.log("ok - randomized video waiting is explicit, refreshable and immediately stoppable");

  const listWaiting = { ...waiting, stage: "list_wait", current_video: "", wait_seconds: 120 };
  context.showSnapshot(listWaiting);
  assert.equal(nodes.get("#status-text").textContent, "清单请求间隔等待中…");
  assert.match(nodes.get("#task-progress").textContent, /随机等待下一次清单请求/);
  assert.match(nodes.get("#task-progress").textContent, /本次等待 120 秒/);
  assert.doesNotMatch(nodes.get("#task-progress").textContent, /BV1|下一视频/);
  assert.equal(nodes.get("#btn-stop").textContent, "停止等待");
  assert.equal(nodes.get("#btn-stop").disabled, false);
  context.showSnapshot(listWaiting, true);
  assert.match(nodes.get("#task-progress").textContent, /本次等待 120 秒/);
  context.showSnapshot({ ...listWaiting, status: "stopping" });
  assert.equal(nodes.get("#status-text").textContent, "正在停止等待…");
  context.showSnapshot({ ...listWaiting, stage: "list", wait_seconds: null, wait_until: null });
  assert.equal(nodes.get("#btn-stop").textContent, "停止");
  assert.doesNotMatch(nodes.get("#task-progress").textContent, /预计|本次等待/);
  context.showSnapshot({ ...listWaiting, checking: true });
  assert.equal(nodes.get("#btn-stop").disabled, true);
  assert.doesNotMatch(nodes.get("#task-progress").textContent, /可立即停止/);
  assert.match(html, /第一页可在 60 秒内复用一次/);
  console.log("ok - list waiting survives refresh, stops clearly and keeps manual recovery separate");

  const settings = await fixture();
  const platformSections = ["bilibili", "douyin", "youtube", "xiaoetong"];
  const sharedSections = ["model", "source", "quality", "distill", "output"];
  assert.deepEqual(settings.configSections.map(panel => panel.dataset.configSection).sort(), [...platformSections, ...sharedSections].sort());
  assert.deepEqual(settings.configLinks.map(button => button.dataset.openConfig).sort(), platformSections.slice().sort());
  const draftModel = settings.nodes.get("#f-lang");
  draftModel.value = "en";
  for (const link of settings.configLinks) {
    const key = link.dataset.openConfig;
    link.listeners.click();
    assert.equal(settings.nodes.get("#tab-config").hidden, false);
    assert.equal(settings.state.focused, "config-section-" + key);
    assert.deepEqual(settings.configSections.filter(panel => !panel.hidden).map(panel => panel.dataset.configSection), [key]);
    assert.deepEqual(settings.configTargets.filter(button => button["aria-current"] === "true").map(button => button.dataset.configTarget), [key]);
  }
  settings.nodes.get("#config-xiaoetong-open").listeners.click();
  assert.equal(settings.nodes.get("#tab-xiaoetong").hidden, false);
  assert.equal(settings.state.focused, "xe-browser");
  settings.configLinks.find(button => button.dataset.openConfig === "bilibili").listeners.click();
  const sourceNav = settings.configTargets.find(button => button.dataset.configTarget === "source");
  sourceNav.listeners.click();
  assert.equal(settings.nodes.get("#config-section-source").hidden, false);
  assert.equal(draftModel.value, "en");
  assert.doesNotMatch(html, /name="youtube_cookie"/);
  assert.match(html, /data-clear="youtube_cookie"/);
  assert.match(html, /name="douyin_proxy"/);
  for (const name of ["request_sleep", "prefer_subtitle"]) {
    assert.equal([...html.matchAll(new RegExp(`name="${name}"`, "g"))].length, 1);
  }
  console.log("ok - platform settings shortcuts open the matching section, shared fields stay unique and drafts survive navigation");

  const login = await fixture();
  const originalFetch = login.context.fetch;
  let finishTest, sent, target;
  login.context.fetch = (url, options) => {
    if (!url.startsWith("/api/config/test?target=")) return originalFetch(url, options);
    target = new URLSearchParams(url.split("?")[1]).get("target");
    sent = JSON.parse(options.body);
    return new Promise(resolve => { finishTest = resolve; });
  };
  const testButton = login.nodes.get("#btn-test"), message = login.nodes.get("#config-test-message");
  login.context.showTab("config");
  assert.equal(testButton.hidden, true);
  login.context.showConfigSection("bilibili");
  login.nodes.get("#f-mid").value = "invalid and irrelevant";
  login.nodes.get("#f-sessdata").value = "synthetic-session";
  login.nodes.get("#f-test-bvid").value = "BV1aaaaaaaaa";
  login.nodes.get("#f-quality-enabled").checked = true;
  login.nodes.get("#f-quality-base").value = "https://quality.example/v1";
  login.nodes.get("#f-quality-model").value = "draft-model";
  login.nodes.get("#f-quality-key").value = "synthetic-key";
  const checking = testButton.listeners.click();
  assert.equal(testButton.disabled, true);
  assert.equal(target, "bilibili");
  assert.match(message.textContent, /正在测试当前分区/);
  assert.equal(sent.mid, undefined);
  assert.equal(sent.sessdata, "synthetic-session");
  assert.equal(sent.test_bvid, "BV1aaaaaaaaa");
  assert.equal(sent.quality_api_key, undefined);
  const checks = {
    login_check: { status: "failed", message: "已退出，请更新 SESSDATA。" },
    video_check: { status: "ok", message: "BV1aaaaaaaaa 可访问。" },
    cached: true, checked_at: 1234,
  };
  finishTest(login.response(checks));
  await checking;
  assert.equal(testButton.disabled, false);
  assert.match(message.textContent, /登录 · 失败.*更新 SESSDATA/);
  assert.match(message.textContent, /视频信息 · 通过.*BV1aaaaaaaaa/);
  assert.doesNotMatch(message.textContent, /在线模型/);
  assert.equal(message.className, "form-msg err");
  assert.equal(login.nodes.get("#config-nav-bilibili").dataset.state, "invalid");
  assert.equal(login.nodes.get("#config-status-bilibili").textContent, "需检查");
  assert.equal(login.nodes.get("#config-nav-quality").dataset.state, "");
  login.context.showSnapshot(paused);
  login.context.showConfigSection("quality");
  const qualityCheck = testButton.listeners.click();
  assert.equal(target, "summary");
  assert.deepEqual(sent, { quality_api_base: "https://quality.example/v1", quality_model: "draft-model",
    quality_api_key: "synthetic-key", quality_context_tokens: 0, quality_max_output_tokens: 0 });
  finishTest(login.response({ model_check: { status: "ok", model: "draft-model", message: "模型响应成功。",
    checks: [{label: "生成简介", reasoning_effort: "max", output_budget_tokens: 4096, usage: {total_tokens: 100}}] } }));
  await qualityCheck;
  assert.match(message.textContent, /响应成功/);
  assert.match(login.nodes.get("#config-results-list").textContent, /模型 draft-model.*思考 max.*4096.*100/s);
  assert.equal(login.nodes.get("#config-nav-bilibili").dataset.state, "invalid");
  assert.equal(login.nodes.get("#config-nav-quality").dataset.state, "ok");
  const stale = testButton.listeners.click();
  login.nodes.get("#f-quality-model").value = "different";
  finishTest(login.response(checks));
  await stale;
  assert.match(message.textContent, /测试期间当前配置已修改/);
  assert.equal(login.nodes.get("#config-nav-quality").dataset.state, "");
  console.log("ok - per-section tests isolate credentials, outcomes and stale responses");

  const batch = await fixture();
  const setting = id => batch.nodes.get("#" + id);
  const order = [];
  let finishFirst;
  batch.context.fetch = async url => {
    order.push(url.split("=")[1]);
    if (url.endsWith("=douyin")) return new Promise(resolve => { finishFirst = resolve; });
    return batch.response({ connection_check: {status: "ok", message: "连通"} });
  };
  batch.context.showTab("config");
  for (const name of ["douyin", "youtube"]) {
    const input = setting("config-pick-" + name);
    input.checked = true;
    input.listeners.change();
  }
  const runningBatch = setting("config-test-selected").listeners.click();
  assert.deepEqual(order, ["douyin"]);
  assert.equal(setting("config-results").hidden, false);
  assert.match(setting("config-results-list").textContent, /测试中.*等待测试/s);
  setting("config-results-close").listeners.click();
  assert.equal(setting("config-results").hidden, true);
  finishFirst(batch.response({ detail: "代理不可用" }, false));
  await runningBatch;
  assert.deepEqual(order, ["douyin", "youtube"]);
  assert.equal(setting("config-results").hidden, true);
  assert.match(setting("config-results-progress").textContent, /2 \/ 2/);
  assert.equal(setting("config-nav-douyin").dataset.state, "invalid");
  assert.equal(setting("config-nav-youtube").dataset.state, "ok");
  assert.equal(setting("config-nav-bilibili").dataset.state, "");
  const firstResult = setting("config-results-list").children[0];
  firstResult.children[0].children[0].listeners.click();
  assert.equal(setting("config-section-douyin").hidden, false);
  setting("config-results-toggle").listeners.click();
  assert.equal(setting("config-results").hidden, false);
  assert.match(firstResult.textContent, /代理不可用/);
  order.length = 0;
  const editedBatch = batch.context.runConfigTests(["douyin", "youtube"]);
  setting("f-yproxy").value = "http://127.0.0.1:7897";
  finishFirst(batch.response({ connection_check: {status: "ok", message: "环境通过"} }));
  await editedBatch;
  assert.deepEqual(order, ["douyin"]);
  assert.match(setting("config-results-list").textContent, /跳过.*等待期间配置已修改/s);
  assert.match(setting("config-results-progress").textContent, /2 \/ 2/);
  for (const name of ["douyin", "youtube"]) setting("config-pick-" + name).checked = false;
  setting("config-pick-model").checked = true;
  setting("f-model").value = "__local__";
  setting("f-model-local").value = "C:\\models\\tiny";
  setting("f-distill-key").value = "distill-key";
  const probes = [];
  batch.context.fetch = async (url, options) => {
    probes.push([url.split("=")[1], JSON.parse(options.body)]);
    return batch.response({ model_check: {status: "ok", message: "通过"} });
  };
  await setting("config-test-selected").listeners.click();
  assert.deepEqual(probes.map(([name]) => name), ["model", "summary", "distill"]);
  assert.equal(probes[0][1].asr_model, "C:\\models\\tiny");
  assert.equal(probes[1][1].distill_api_key, undefined);
  assert.equal(probes[2][1].distill_api_key, "distill-key");
  assert.equal(probes[2][1].quality_api_key, undefined);
  assert.equal(setting("config-nav-model").dataset.state, "ok");
  console.log("ok - settings batch runs only checked targets and keeps failures after closing");

  const modelUi = await fixture();
  const modelNode = (name) => modelUi.nodes.get("#" + name);
  let finishModels, modelBody;
  modelUi.context.fetch = (url, options) => {
    assert.equal(url, "/api/config/models");
    modelBody = JSON.parse(options.body);
    return new Promise(resolve => { finishModels = resolve; });
  };
  modelNode("f-quality-model").value = "remote";
  modelNode("f-quality-base").value = "https://quality.example/v1";
  const available = { models: [
    { id: "remote", name: "<script>literal name</script>", context_window: 1048576, max_output_tokens: 393216 },
    { id: "unknown", name: "Unknown", context_window: null, max_output_tokens: null }] };
  const readingModels = modelNode("btn-models").listeners.click();
  assert.equal(modelNode("btn-models").disabled, true);
  assert.equal(modelBody.sessdata, undefined, "model discovery only submits its own credentials");
  finishModels(modelUi.response(available));
  await readingModels;
  assert.equal(Number(modelNode("f-quality-context").value), 1048576);
  assert.equal(Number(modelNode("f-quality-output").value), 393216);
  assert.match(modelNode("quality-model-options").textContent, /<script>literal name<\/script>/);
  assert.match(modelNode("quality-model-limits").textContent, /已读取 2 个模型/);
  const missingLimits = modelNode("btn-models").listeners.click();
  finishModels(modelUi.response({ models: [{ id: "remote", name: "Remote", context_window: null, max_output_tokens: null }] }));
  await missingLimits;
  assert.equal(Number(modelNode("f-quality-context").value), 1048576, "same-model unknown metadata must preserve saved limits");
  assert.equal(Number(modelNode("f-quality-output").value), 393216);
  modelNode("f-quality-model").value = "unknown";
  modelNode("f-quality-model").listeners.input();
  assert.equal(modelNode("f-quality-context").value, "");
  assert.equal(modelNode("quality-model-limits").textContent, "");
  const staleModels = modelNode("btn-models").listeners.click();
  modelNode("f-quality-base").value = "https://changed.example/v1";
  modelNode("f-quality-base").listeners.input();
  finishModels(modelUi.response(available));
  await staleModels;
  assert.equal(modelNode("quality-model-options").children.length, 0);
  assert.match(modelNode("quality-model-limits").textContent, /配置已修改/);
  modelNode("f-quality-context").value = "64000";
  const failedModels = modelNode("btn-models").listeners.click();
  finishModels(modelUi.response({ detail: "读取失败" }, false));
  await failedModels;
  assert.equal(modelNode("f-quality-context").value, "64000");
  assert.equal(modelNode("btn-models").disabled, false);
  for (const value of ["", "0", "129", "1048576"]) assert.equal(modelUi.read(`RULES["context-tokens"](${JSON.stringify(value)})`), true);
  for (const value of ["128", "true", "12.5", "1e6", "9007199254740992"]) assert.equal(modelUi.read(`RULES["context-tokens"](${JSON.stringify(value)})`), false);
  console.log("ok - model discovery fills limits safely, clears switched identities and rejects stale responses");

  state.library = [{ bvid: "BV1qrstuvwxy", title: "existing article", up: "author", chars: 12, created: 0, source: "asr:medium" }];
  nodes.get("#lib-search").value = "no match";
  await context.refreshLibrary();
  assert.match(nodes.get("#cards").textContent, /没有匹配的稿件/);
  assert.doesNotMatch(nodes.get("#cards").textContent, /还没有转写产物/);
  nodes.get("#lib-search").value = "";
  await context.refreshLibrary();
  assert.equal(nodes.get("#cards").children.length, 0);
  assert.equal(nodes.get("#up-groups").children[0].tagName, "BUTTON");
  nodes.get("#up-groups").children[0].onclick();
  assert.equal(nodes.get("#cards").children[0].children[0].children[0].tagName, "BUTTON");
  console.log("ok - empty search is distinct from empty library; articles and groups use keyboard controls");

  const importing = await fixture();
  const file = (name, text) => {
    const bytes = new TextEncoder().encode(text);
    return { name, size: bytes.length, arrayBuffer: async () => bytes.buffer };
  };
  const picker = importing.nodes.get("#import-files");
  const importButton = importing.nodes.get("#btn-import");
  picker.files = [file("podcast.md", "# 完整稿件\n<script>literal text</script>")];
  picker.listeners.change();
  assert.equal(importButton.disabled, false);
  importing.state.importResponse = importing.response({ counts: { imported: 1, skipped: 1, failed: 1 },
    items: [{ name: "<img>.txt", status: "failed", reason: "<script>无效内容</script>" }] });
  await importButton.listeners.click();
  assert.equal(importing.state.importBody.files[0].text, "# 完整稿件\n<script>literal text</script>");
  assert.match(importing.nodes.get("#import-msg").textContent, /导入 1 · 重复跳过 1 · 失败 1/);
  assert.equal(importing.nodes.get("#import-errors").firstElementChild.textContent, "<img>.txt：<script>无效内容</script>");
  assert.ok(importing.state.calls.slice(-2).includes("/api/library"));
  assert.ok(importing.state.calls.slice(-2).includes("/api/meta"));

  const postCount = () => importing.state.calls.filter((url) => url === "/api/library/import").length;
  const beforeInvalid = postCount();
  for (const selection of [
    [file("wrong.pdf", "valid text")],
    [{ name: "large.txt", size: 2 * 1024 * 1024 + 1 }],
    [{ name: "invalid.txt", size: 1, arrayBuffer: async () => new Uint8Array([255]).buffer }],
    Array.from({ length: 101 }, () => file("many.txt", "text")),
    Array.from({ length: 6 }, () => ({ name: "total.txt", size: 2 * 1024 * 1024 })),
  ]) {
    picker.files = selection;
    await importButton.listeners.click();
    assert.equal(postCount(), beforeInvalid, "invalid attachments must fail before a request or partial import");
    assert.equal(importing.nodes.get("#import-msg").className, "form-msg err");
  }
  picker.files = [file("podcast.md", "already imported")];
  importing.state.importResponse = new Error("connection lost after submission");
  await importButton.listeners.click();
  assert.match(importing.nodes.get("#import-msg").textContent, /未能确认导入结果/);
  assert.equal(importButton.disabled, false);
  importing.state.importResponse = importing.response({ counts: { imported: 0, skipped: 1, failed: 0 }, items: [] });
  await importButton.listeners.click();
  assert.match(importing.nodes.get("#import-msg").textContent, /重复跳过 1/);
  importing.context.setTaskStatus("running");
  assert.equal(importButton.disabled, true);
  const beforeBusy = postCount();
  await importButton.listeners.click();
  assert.equal(postCount(), beforeBusy);
  console.log("ok - attachment import validates bounded UTF-8 input, reports partial results and retries uncertain submissions");

  importing.state.article = { id: "grok_sample", platform: "grok", source_url: "", md: "<script>literal</script>", txt: "literal", srt: "" };
  await importing.context.openReader({ id: "grok_sample", platform: "grok", title: "podcast", up: "Grok Bot", date: "", source: "grok-import", chars: 7 });
  assert.match(importing.nodes.get("#reader-meta").textContent, /Grok Bot.*附件导入/);
  assert.doesNotMatch(importing.nodes.get("#reader-meta").textContent, /本地转写/);
  assert.equal(importing.nodes.get("#reader-source").hidden, true);
  assert.equal(importing.views.find((view) => view.dataset.view === "srt").hidden, true);
  importing.state.article = { bvid: "BV1qrstuvwxy", source_url: "https://www.bilibili.com/video/BV1qrstuvwxy", md: "video", srt: "字幕" };
  await importing.context.openReader({ bvid: "BV1qrstuvwxy", title: "video", up: "author", date: "", source: "subtitle:zh", chars: 7 });
  assert.equal(importing.nodes.get("#reader-source").hidden, false);
  assert.equal(importing.views.find((view) => view.dataset.view === "srt").hidden, false);
  console.log("ok - imported text is labeled honestly and has no invented video link or subtitle tab");

  const browser = await fixture();
  const bnodes = browser.nodes, bstate = browser.state, bcontext = browser.context;
  const startBrowser = bnodes.get("#btn-browser-list").listeners.click;
  const applyBrowser = bnodes.get("#btn-browser-apply").listeners.click;
  const collected = [{ bvid: "BV1aaaaaaaaa", title: "<script>literal title</script>" }, { bvid: "BV1bbbbbbbbb", title: "页面投稿" }];
  const browserPosts = () => bstate.calls.filter(url => url === "/api/tasks/browser-list").length;
  await startBrowser();
  assert.equal(browserPosts(), 0);
  assert.match(bnodes.get("#browser-list-msg").textContent, /请先粘贴/);
  bnodes.get("#r-browser-url").value = " https://space.bilibili.com/123456 ";
  bnodes.get("#r-bvids").value = "BV1aaaaaaaaa";
  bnodes.get("#r-urls").value = "https://www.bilibili.com/video/BV1ccccccccc";
  bstate.snapshot = { ...bstate.snapshot, pending_count: 7, resumable: true };
  await startBrowser();
  assert.deepEqual(bstate.browserBody, { url: "https://space.bilibili.com/123456", scope: "all" });
  for (const id of ["#btn-browser-list", "#btn-browser-apply", "#btn-start", "#btn-save", "#btn-preview", "#btn-import"]) assert.equal(bnodes.get(id).disabled, true);
  assert.equal(bnodes.get("#btn-browser-stop").disabled, false);
  assert.equal(bnodes.get("#r-bvids").value, "BV1aaaaaaaaa");
  assert.match(bnodes.get("#task-pending").textContent, /已知未处理 7/);
  assert.match(bnodes.get("#task-progress").textContent, /未启动转写/);
  assert.doesNotMatch(bnodes.get("#task-progress").textContent, /本轮成功/);
  await startBrowser();
  assert.equal(browserPosts(), 1, "running browser collection cannot be submitted twice");
  bstate.snapshot.browser_list = { ...bstate.snapshot.browser_list, phase: "waiting", message: "请在 Edge 完成登录", items: collected };
  bstate.snapshot.checking = true;
  await bcontext.syncTask();
  assert.match(bnodes.get("#browser-list-status").textContent, /请在 Edge 完成登录/);
  assert.equal(bnodes.get("#btn-browser-stop").disabled, false, "browser recheck remains stoppable");
  assert.equal(bnodes.get("#browser-list-items").children.length, 2);
  assert.equal(bnodes.get("#browser-list-items").firstElementChild.textContent, "BV1aaaaaaaaa · <script>literal title</script>");
  assert.equal(bnodes.get("#r-bvids").value, "BV1aaaaaaaaa", "collecting results must not overwrite input");
  await bnodes.get("#btn-browser-stop").listeners.click();
  assert.match(bnodes.get("#browser-list-summary").textContent, /已停止.*保留/);
  assert.equal(bnodes.get("#btn-browser-apply").disabled, false);
  assert.match(bnodes.get("#task-progress").textContent, /已获取 2 条/);
  bnodes.get("#r-mid").value = "42";
  await applyBrowser();
  assert.equal(bnodes.get("#r-mid").value, "42");
  assert.equal(bnodes.get("#r-bvids").value, "BV1aaaaaaaaa");
  assert.match(bnodes.get("#browser-list-msg").textContent, /请先清空/);
  bnodes.get("#r-mid").value = "";
  await applyBrowser();
  await applyBrowser();
  assert.equal(bnodes.get("#r-bvids").value, "BV1aaaaaaaaa\nBV1bbbbbbbbb");
  assert.equal(bnodes.get("#r-urls").value, "https://www.bilibili.com/video/BV1ccccccccc");
  assert.match(bnodes.get("#browser-list-msg").textContent, /尚未开始转写/);
  assert.ok(!bstate.calls.includes("/api/tasks/start"));
  console.log("ok - browser collection starts once, preserves input and pending work, supports login/recheck stop and safely applies results");

  const fullPage = { ...bstate.snapshot, checking: false, status: "done", message: "当前页获取完成",
    browser_list: { ...bstate.snapshot.browser_list, phase: "done", stopped: false, limit_reached: true,
      items: Array.from({ length: 100 }, (_, i) => ({ bvid: "BV" + String(i).padStart(10, "0"), title: "投稿 " + i })) } };
  bstate.snapshot = fullPage;
  bcontext.showSnapshot(fullPage);
  assert.equal(bnodes.get("#run-msg").className, "form-msg ok");
  assert.match(bnodes.get("#browser-list-summary").textContent, /尚未确认完整清单.*每批最多 100 条/);
  const originalBvs = bnodes.get("#r-bvids").value;
  await applyBrowser();
  assert.equal(bnodes.get("#r-bvids").value, originalBvs);
  assert.equal(bnodes.get("#browser-list-items").children.length, 100);
  assert.match(bnodes.get("#browser-list-msg").textContent, /超过 100 条/);
  const restored = await fixture();
  restored.context.showSnapshot(fullPage, true);
  assert.equal(restored.nodes.get("#browser-list-items").children.length, 100);
  assert.equal(restored.nodes.get("#r-browser-url").value, "https://space.bilibili.com/123456");
  assert.equal(restored.nodes.get("#r-bvids").value, "", "refresh restores results without silently applying them");
  restored.context.showSnapshot({ ...fullPage, stage: "export", counts: { success: 3 } });
  assert.match(restored.nodes.get("#task-progress").textContent, /本轮成功 3/);
  assert.doesNotMatch(restored.nodes.get("#status-text").textContent, /BV 获取/);
  bstate.snapshot = { ...fullPage, status: "paused", request_policy: { paused: true, retry_at: 0 },
    browser_list: { ...fullPage.browser_list, phase: "paused", items: collected, limit_reached: false, message: "平台返回 HTTP 412" } };
  bcontext.showSnapshot(bstate.snapshot);
  assert.equal(bnodes.get("#btn-browser-list").disabled, true);
  assert.equal(bnodes.get("#btn-browser-apply").disabled, false, "paused policy does not prevent local use of collected results");
  assert.match(bnodes.get("#browser-list-status").textContent, /HTTP 412/);
  await startBrowser();
  assert.equal(browserPosts(), 1);
  console.log("ok - browser results survive refresh, show page/limit boundaries and cannot bypass paused requests");

  bstate.snapshot = { ...fullPage, status: "error", message: "Edge 窗口已关闭", request_policy: { paused: false },
    browser_list: { ...fullPage.browser_list, phase: "error", items: collected, message: "Edge 窗口已关闭" } };
  bcontext.showSnapshot(bstate.snapshot);
  assert.match(bnodes.get("#browser-list-status").textContent, /Edge 窗口已关闭/);
  assert.equal(bnodes.get("#btn-browser-list").disabled, false);
  for (const failure of [browser.response({ detail: "链接仅支持 UP 主主页或投稿首页" }, false), new Error("connection lost")]) {
    bstate.browserResponse = failure;
    await startBrowser();
    assert.equal(bnodes.get("#btn-browser-list").disabled, false);
    assert.equal(bnodes.get("#browser-list-items").children.length, 2);
    assert.equal(bnodes.get("#r-bvids").value, originalBvs);
    assert.equal(bnodes.get("#browser-list-msg").className, "form-msg warn");
  }
  assert.match(bnodes.get("#browser-list-msg").textContent, /未能确认获取是否启动/);
  bstate.streams.at(-1).onerror();
  const beforeDisconnected = browserPosts();
  await startBrowser();
  assert.equal(browserPosts(), beforeDisconnected, "unknown task state must not launch a new browser");
  await bcontext.syncTask();
  assert.equal(bnodes.get("#btn-browser-list").disabled, false);
  bstate.snapshot = { ...fullPage, browser_list: { ...fullPage.browser_list, phase: "error", items: [], message: "未找到当前页投稿" } };
  bcontext.showSnapshot(bstate.snapshot);
  assert.equal(bnodes.get("#browser-list-result").hidden, true);
  assert.equal(bnodes.get("#btn-browser-apply").disabled, true);
  console.log("ok - closed browser, rejected URLs, network loss and empty pages remain visible and recoverable without losing input");

  const paginated = await fixture();
  const pnodes = paginated.nodes;
  const manyItems = Array.from({length: 240}, (_, i) => ({bvid: "BV" + String(i).padStart(10, "0"),
    title: i % 3 === 0 ? "付费课程 " + i : "充电专属入门教程（普通视频）", charge_only: i % 3 === 0}));
  const allPages = {...fullPage, browser_list: {...fullPage.browser_list, items: manyItems, pages: 6, complete: true}};
  paginated.context.showSnapshot(allPages);
  assert.equal(pnodes.get("#r-browser-batch").children.length, 3);
  assert.equal(pnodes.get("#browser-list-items").children.length, 100);
  assert.match(pnodes.get("#browser-list-summary").textContent, /已确认 6 页.*已获取 240 条.*已到最后一页.*共 3 批/);
  pnodes.get("#r-browser-batch").value = "2";
  await pnodes.get("#r-browser-batch").listeners.change();
  paginated.context.showSnapshot(allPages);
  assert.equal(pnodes.get("#r-browser-batch").value, "2", "SSE must retain the selected batch");
  assert.equal(pnodes.get("#browser-list-items").children.length, 40);
  await pnodes.get("#btn-browser-apply").listeners.click();
  assert.equal(pnodes.get("#r-bvids").value.split("\n").length, 40);
  assert.equal(pnodes.get("#r-bvids").value.split("\n")[0], manyItems[200].bvid);
  pnodes.get("#r-bvids").value += "\nBV9aaaaaaaaa";
  const kept = pnodes.get("#r-bvids").value;
  pnodes.get("#r-browser-batch").value = "0";
  await pnodes.get("#r-browser-batch").listeners.change();
  await pnodes.get("#btn-browser-apply").listeners.click();
  assert.equal(pnodes.get("#r-bvids").value, kept, "Overflow must not replace existing input");
  assert.match(pnodes.get("#browser-list-msg").textContent, /超过 100 条.*全部采集结果均保留/);
  pnodes.get("#r-browser-scope").value = "charge";
  await pnodes.get("#r-browser-scope").listeners.change();
  assert.equal(pnodes.get("#r-browser-batch").value, "0");
  assert.equal(pnodes.get("#browser-list-items").children.length, 80);
  assert.doesNotMatch(pnodes.get("#browser-list-items").textContent, /入门教程/);
  pnodes.get("#r-bvids").value = "";
  await pnodes.get("#btn-browser-apply").listeners.click();
  assert.equal(pnodes.get("#r-bvids").value.split("\n").length, 80);
  pnodes.get("#r-browser-scope").value = "all";
  await pnodes.get("#r-browser-scope").listeners.change();
  assert.equal(pnodes.get("#r-bvids").value.split("\n").length, 100, "switching scope should update unedited prefilled input");
  pnodes.get("#r-browser-scope").value = "charge";
  await pnodes.get("#r-browser-scope").listeners.change();
  assert.equal(pnodes.get("#r-bvids").value.split("\n").length, 80);
  assert.ok(!paginated.state.calls.includes("/api/tasks/start"));
  paginated.context.showSnapshot({...allPages, status: "running", running: true, browser_collecting: true,
    browser_list: {...allPages.browser_list, phase: "paging", complete: false, pages: 2}});
  assert.match(pnodes.get("#browser-list-status").textContent, /翻页/);
  assert.match(pnodes.get("#browser-list-summary").textContent, /尚未确认完整清单/);
  assert.equal(pnodes.get("#btn-browser-apply").disabled, true);
  paginated.context.showSnapshot({...allPages, status: "error", browser_list: {...allPages.browser_list,
    phase: "error", complete: false, items: [{bvid: manyItems[0].bvid, title: "充电专属教程", charge_only: false},
      {bvid: manyItems[1].bvid, title: "充电专属教程", charge_only: "true"}]}});
  assert.equal(pnodes.get("#browser-list-result").hidden, false);
  assert.equal(pnodes.get("#browser-list-items").children.length, 0);
  assert.equal(pnodes.get("#btn-browser-apply").disabled, true);
  assert.match(pnodes.get("#browser-list-summary").textContent, /没有页面明确标记/);
  console.log("ok - multi-page BV results batch all 240 items, preserve inputs and select only explicit charging badges");

  const season = await fixture(), sn = season.nodes;
  const seasonUrl = "https://space.bilibili.com/123456/lists/654321?type=season";
  sn.get("#r-browser-url").value = seasonUrl;
  await sn.get("#btn-browser-list").listeners.click();
  assert.deepEqual(season.state.browserBody, { url: seasonUrl, scope: "all" });
  const partial = { url: seasonUrl, phase: "incomplete", items: collected, pages: 1, complete: false };
  season.context.showSnapshot({ status: "incomplete", stage: "browser_list", browser_list: partial, message: "未确认末页" });
  assert.match(sn.get("#browser-list-summary").textContent, /合集 654321.*已获取 2 条.*尚未确认完整清单/);
  assert.match(sn.get("#browser-list-status").textContent, /采集未完成/);
  assert.equal(sn.get("#run-msg").className, "form-msg warn");
  await sn.get("#btn-browser-apply").listeners.click();
  assert.equal(sn.get("#r-bvids").value, collected.map(i => i.bvid).join("\n"));
  const seasonRecord = season.state.records[0];
  await season.context.loadTaskRecord("");
  await season.context.loadTaskRecord(seasonRecord.id);
  assert.equal(sn.get("#r-browser-url").value, seasonUrl);
  assert.match(sn.get("#source-summary").textContent, /合集 654321.*已获取范围/);
  assert.match(sn.get("#browser-list-status").textContent, /采集未完成/);
  assert.equal(sn.get("#btn-whole-season").disabled, true);
  await sn.get("#btn-whole-season").listeners.click();
  assert.ok(!season.state.calls.includes("/api/tasks/start"));
  console.log("ok - season detail collection retains its URL, order and incomplete status through batch import and restore");

  seasonRecord.browser_list.complete = true;
  seasonRecord.browser_list.items = manyItems;
  await season.context.loadTaskRecord(seasonRecord.id);
  sn.get("#r-browser-scope").value = "charge";
  sn.get("#r-bvids").value = "保留手填输入";
  sn.get("#r-model").value = "small";
  assert.equal(sn.get("#btn-whole-season").disabled, false);
  assert.match(sn.get("#whole-season-help").textContent, /全部 240 条视频及各自全部分 P/);
  await sn.get("#btn-whole-season").listeners.click();
  assert.deepEqual(season.state.startBody, { task_record_id: seasonRecord.id, whole_season: true,
    model: "small", language: null, force: false, no_subtitle: false });
  assert.equal(sn.get("#r-bvids").value, "保留手填输入");
  season.context.showSnapshot({ status: "running", running: true, stage: "transcribe", current_video: "BV1aaaaaaaaa",
    whole_season_total: 240, current_part: 2, part_total: 3, part_title: "第二节",
    failed_items: [{ bvid: "BV1bbbbbbbbb", stage: "download", current_part: 2, reason: "合成失败" }] });
  assert.match(sn.get("#execution-summary").textContent, /正在处理整个合集 · 共 240 条视频/);
  assert.match(sn.get("#task-progress").textContent, /^整合集 240 条/);
  assert.match(sn.get("#task-progress").textContent, /本地转写 · BV1aaaaaaaaa · 分 P 2 \/ 3 · 第二节/);
  assert.match(sn.get("#task-failures").textContent, /BV1bbbbbbbbb · P2 · 下载音频/);
  assert.equal(sn.get("#btn-whole-season").disabled, true);
  console.log("ok - complete season start keeps manual input and exposes per-part progress and failures");

  const history = await fixture();
  const saved = { id: "a".repeat(32), created_at: 1793510000, updated_at: 1793510000,
    scope: "all", batch_index: 1, browser_list: { url: "https://space.bilibili.com/123456", items: manyItems, pages: 6, complete: true },
    config: { asr_model: "small", device: "cpu", compute_type: "int8", language: "zh", out_dir: "out" },
    run_options: { model: null, language: null, force: false, no_subtitle: false }, inputs: { bvids: "", urls: "" },
    batches: { "all:0": { status: "done" } } };
  history.state.records.push(saved);
  await history.context.loadTaskRecord(saved.id);
  assert.equal(history.nodes.get("#r-browser-batch").value, "1");
  assert.equal(history.nodes.get("#r-bvids").value.split("\n")[0], manyItems[100].bvid);
  assert.match(history.nodes.get("#browser-list-items").textContent, new RegExp(manyItems[100].bvid));
  assert.match(history.nodes.get("#batch-position").textContent, /第 2 \/ 3 批/);
  await history.nodes.get("#btn-next-batch").listeners.click();
  assert.equal(history.nodes.get("#r-bvids").value.split("\n").length, 40);
  assert.equal(history.state.records[0].batch_index, 2);
  assert.equal(history.state.records[0].inputs.bvids.split("\n")[0], manyItems[200].bvid);
  history.context.showSnapshot({ status: "idle", browser_list: { ...allPages.browser_list, record_id: "b".repeat(32) } });
  assert.equal(history.nodes.get("#r-bvids").value.split("\n")[0], manyItems[200].bvid, "unrelated task snapshots must not replace selected history");
  await history.context.loadTaskRecord("");
  history.context.showSnapshot({ status: "idle", browser_list: allPages.browser_list });
  assert.equal(history.nodes.get("#r-bvids").value, "");
  assert.equal(history.nodes.get("#browser-list-result").hidden, true, "new task must not resurrect a previous collection");
  const foreign = {...saved, id: "b".repeat(32), platform: "youtube"};
  history.state.records.push(foreign);
  await history.context.loadTaskRecord(foreign.id);
  assert.equal(history.nodes.get("#r-bvids").value, "");
  assert.match(history.nodes.get("#task-record-msg").textContent, /YouTube/);
  history.context.selectRunPlatform("youtube");
  history.context.showSnapshot({status: "running", running: true});
  history.nodes.get("#btn-view-running-task").listeners.click();
  assert.equal(history.nodes.get("#tab-run").hidden, false, "another window's running B站 task remains reachable");
  history.context.selectRunPlatform("bilibili");
  assert.equal(history.nodes.get("#btn-stop").disabled, false);
  const logs = history.nodes.get("#log-box");
  logs.scrollTop = 42;
  logs.scrollHeight = 900;
  history.nodes.get("#log-follow").checked = false;
  history.context.appendLog("new log\n");
  assert.equal(logs.scrollTop, 42);
  history.nodes.get("#log-follow").checked = true;
  history.nodes.get("#log-follow").listeners.change();
  assert.equal(logs.scrollTop, 900);
  console.log("ok - history restores selected batch, advances durable inputs, resists unrelated snapshots and honors log follow choice");

  const quality = await fixture();
  const article = { bvid: "BV1aaaaaaaaa", platform: "bilibili", title: "视频标题", up: "作者", chars: 15 };
  assert.equal(quality.nodes.get("#f-quality-enabled").checked, false);
  assert.equal(quality.nodes.get("#config-status-quality").textContent, "未验证");
  for (const [status, label] of [["match", "基本一致"], ["mismatch", "回未处理队列"], ["uncertain", "待重新校验"], ["error", "待重试"]]) {
    quality.state.article = { md: "原始正文", summary: "<script>简介按原文显示</script>",
      quality: { status, reason: "<img>合成校验理由" }, publication_path: "作者[123]/视频标题.md" };
    await quality.context.openReader(article);
    const review = quality.nodes.get("#reader-body").firstElementChild;
    assert.equal(review.tagName, "SECTION");
    assert.match(review.textContent, new RegExp(label));
    assert.ok(review.textContent.includes("<script>简介按原文显示</script>"));
    assert.ok(review.textContent.includes("作者[123]/视频标题.md"));
  }
  quality.state.article.last_failure = { reason: "新稿跑题，旧稿保留", summary: "不应冒充当前稿简介" };
  quality.state.article.rerun_failed = true;
  await quality.context.openReader(article);
  assert.match(quality.nodes.get("#reader-body").textContent, /当前显示保留稿件/);
  assert.doesNotMatch(quality.nodes.get("#reader-body").firstElementChild.textContent, /不应冒充当前稿简介/);
  quality.state.library = [{ ...article, status: "pending", source: "asr:medium", quality: { status: "mismatch" } }];
  await quality.context.refreshLibrary();
  quality.nodes.get("#up-groups").children[0].onclick();
  assert.match(quality.nodes.get("#cards").textContent, /内容不匹配.*未处理队列/);
  quality.context.showSnapshot({ status: "running", running: true, stage: "quality", counts: {} });
  assert.match(quality.nodes.get("#task-progress").textContent, /生成简介并校验内容/);
  console.log("ok - quality configuration, safe summary display and pending/mismatch states remain distinct from original text");

  const dated = await fixture();
  const datedArticle = { ...article, created: 999, published_at: 100, published_date: "2026-10-31 04:30:00 UTC+08:00", source: "subtitle:zh" };
  dated.state.article = { md: "原始正文", published_at: 100, published_date: datedArticle.published_date };
  await dated.context.openReader({ ...datedArticle, published_date: "stale" });
  assert.match(dated.nodes.get("#reader-meta").textContent, /视频发布：2026-10-31 04:30:00 UTC\+08:00/);
  dated.state.library = [
    { ...datedArticle, title: "unknown", published_at: 0, published_date: "未知（未获取）" },
    { ...datedArticle, title: "known", created: 1 },
  ];
  await dated.context.refreshLibrary();
  dated.nodes.get("#up-groups").children[0].onclick();
  assert.match(dated.nodes.get("#cards").textContent, /known.*视频发布：2026-10-31 04:30:00 UTC\+08:00.*unknown.*视频发布：未知（未获取）/s);
  assert.equal(dated.read("articleTimestamp({created:42})"), 42);
  assert.equal(dated.read("articleTimestamp({created:42,published_at:0})"), 0);
  assert.equal(dated.read("articleTimestamp({platform:'grok',created:42,published_at:100})"), 42);
  dated.state.article = { md: "附件正文", published_at: 0, published_date: "" };
  await dated.context.openReader({ ...datedArticle, id: "grok_sample", platform: "grok", date: "2026-10-30 09:00", source: "grok-import" });
  assert.match(dated.nodes.get("#reader-meta").textContent, /导入时间：2026-10-30 09:00/);
  assert.doesNotMatch(dated.nodes.get("#reader-meta").textContent, /视频发布/);
  console.log("ok - publication timestamps label cards/readers, sort unknown last and keep attachment import dates distinct");

  const polished = await fixture();
  const node = (id) => polished.nodes.get(id);
  assert.equal(polished.read("platformName({bvid:'BV1qrstuvwxy'})"), "B站");
  assert.equal(polished.read("platformName({id:'unrecognized'})"), "未知平台");
  assert.equal(polished.read("platformName({platform:'constructor'})"), "未知平台");
  assert.equal(polished.read("platformName({platform:'future-platform',bvid:'BV1qrstuvwxy'})"), "未知平台");
  assert.equal(polished.read("sourceName({source:'future-method'})"), "处理方式未知");
  assert.notEqual(polished.read("authorKey({platform:'youtube',author_id:'42'})"), polished.read("authorKey({platform:'douyin',author_id:'42'})"));
  polished.state.library = [
    { bvid: "BV1qrstuvwxy", title: "旧 BV 稿件", up: "同名作者", chars: 20, source: "asr:medium" },
    { id: "youtube_sample", platform: "youtube", title: "YouTube 稿件", up: "同名作者", chars: 20, source: "subtitle:en" },
    { id: "unknown_sample", title: "未知来源稿件" },
  ];
  await polished.context.refreshLibrary();
  assert.equal(node("#cards").children.length, 0);
  assert.equal(node("#up-groups").children.length, 3);
  node("#lib-platform").value = "youtube";
  node("#lib-platform").listeners.change();
  assert.equal(node("#up-groups").children.length, 1);
  assert.doesNotMatch(node("#up-groups").textContent, /B站/);
  node("#up-groups").children[0].onclick();
  assert.match(node("#cards").textContent, /YouTube 稿件/);
  node("#lib-platform").value = "unknown";
  node("#lib-platform").listeners.change();
  node("#up-groups").children[0].onclick();
  assert.match(node("#cards").textContent, /未知来源稿件/);
  const previousCards = node("#cards").textContent;
  const fetchArticle = polished.context.fetch;
  polished.context.fetch = async () => { throw new Error("offline"); };
  await assert.rejects(polished.context.refreshLibrary(), /offline/);
  assert.equal(node("#cards").textContent, previousCards);
  assert.match(node("#library-msg").textContent, /已显示的稿件保留/);
  await node("#lib-refresh").listeners.click();
  assert.equal(node("#lib-refresh").disabled, false);
  await polished.context.openReader({ id: "youtube_sample" });
  assert.equal(node("#reader").open, undefined);
  assert.match(node("#library-msg").textContent, /稿件打开失败.*重新打开/);
  polished.context.fetch = fetchArticle;
  await polished.context.refreshLibrary();
  assert.equal(node("#library-msg").textContent, "");
  console.log("ok - library platform isolation and recoverable reads preserve known articles");

  const structuredArticle = { id: "youtube_sample", platform: "youtube", title: "合成稿件", up: "同名作者", chars: 20, source: "subtitle:en" };
  const originalMarkdown = "# 一级标题\n\n正文 <script>alert(1)</script>\n仍是同一段\n\n## 二级标题\n\n```html\n<img src=x onerror=alert(1)>\n# 代码内标题\n```\n\n**[01:02]**\n\n**[01:02:03]**";
  polished.state.article = { md: originalMarkdown, txt: originalMarkdown, source_url: "javascript:alert(1)", summary: "安全简介 <img>", quality: { status: "mismatch", reason: "校验理由 <script>" } };
  node("#reader-details").open = true;
  node("#reader-body").scrollTop = 120;
  await polished.context.openReader(structuredArticle);
  assert.equal(node("#reader-body").scrollTop, 0, "opening a different article starts at its beginning");
  assert.equal(node("#reader").open, true);
  assert.equal(node("#reader-details").open, false);
  assert.equal(node("#reader-source").hidden, true);
  assert.equal(polished.views[1].hidden, true, "missing SRT stays unavailable for every platform");
  const review = node("#reader-body").firstElementChild;
  assert.equal(review.tagName, "SECTION");
  assert.equal(review.firstElementChild.tagName, "DETAILS");
  assert.match(review.firstElementChild.firstElementChild.textContent, /内容不匹配/);
  assert.match(review.textContent, /安全简介 <img>/);
  const prose = node("#reader-body").children.at(-1);
  assert.deepEqual(prose.children.map((child) => child.tagName), ["H1", "P", "H2", "PRE", "DIV", "DIV"]);
  assert.equal(prose.children[1].textContent, "正文 <script>alert(1)</script>\n仍是同一段");
  assert.match(prose.children[3].textContent, /<img src=x onerror=alert\(1\)>\n# 代码内标题/);
  assert.match(prose.textContent, /01:02:03/);
  node("#reader-body").scrollTop = 42;
  polished.views[2].listeners.click();
  assert.equal(node("#reader-body").scrollTop, 42, "switching views does not explicitly reset the current article position");
  assert.equal(node("#reader-body").children.at(-1).textContent, originalMarkdown, "plain text remains unmodified");
  polished.state.article = { md: "正文", source_url: "https://www.youtube.com/watch?v=12345678901", rerun_failed: true };
  await polished.context.openReader(structuredArticle);
  assert.equal(node("#reader-body").scrollTop, 0, "opening the reader again starts at the beginning");
  assert.equal(node("#reader-source").hidden, false);
  assert.match(node("#reader-body").textContent, /当前显示保留稿件/);
  assert.equal(node("#reader-body").firstElementChild.firstElementChild.tagName, "P", "empty quality details do not create an empty disclosure");
  node("#reader-body").scrollTop = 42;
  await polished.context.openReader({ ...structuredArticle, id: "youtube_other" });
  assert.equal(node("#reader-body").scrollTop, 0, "the previous article offset must not carry into another article");
  console.log("ok - safe structured Markdown, compact quality details and plain text views retain original content");

  const multipart = await fixture();
  const multiArticle = { ...article, source: "mixed", parts: [{ page: 1, title: "开始", offset: 0 }, { page: 2, title: "第二节", offset: 45 }] };
  const srt = "1\n00:00:03,500 --> 00:00:06,000\n第一节\n\n2\n00:00:50,001 --> 00:00:52,500\n第二节 <script>按文字展示</script>\n";
  multipart.state.article = { parts: multiArticle.parts, md: "### P2 · 第二节\n\n**[00:00:05]**\n\n正文", srt };
  await multipart.context.openReader(multiArticle);
  const partsList = multipart.nodes.get("#reader-parts");
  assert.equal(partsList.hidden, false);
  assert.match(multipart.nodes.get("#reader-meta").textContent, /分 P 来源不同.*2 个分 P/);
  assert.equal(partsList.children[1].firstElementChild.href, "https://www.bilibili.com/video/BV1aaaaaaaaa?p=2");
  multipart.views[1].listeners.click();
  const cues = multipart.nodes.get("#reader-body").children.at(-1);
  assert.equal(cues.textContent, srt);
  assert.deepEqual(cues.children.filter(child => child.tagName === "A").map(link => link.href),
    ["https://www.bilibili.com/video/BV1aaaaaaaaa?p=1&t=3", "https://www.bilibili.com/video/BV1aaaaaaaaa?p=2&t=5"]);
  multipart.state.article = { legacy_first_part: true, md: "旧稿", srt: "旧字幕" };
  await multipart.context.openReader(article);
  assert.equal(partsList.hidden, true);
  assert.match(multipart.nodes.get("#reader-meta").textContent, /旧稿 · 首 P/);
  assert.equal(multipart.nodes.get("#reader-body").children.at(-1).textContent, "旧字幕");
  console.log("ok - multipart reader links each cue to its original part and preserves the copied SRT");

  const analysis = await fixture(), ui = id => analysis.nodes.get("#" + id), submit = { preventDefault() {} };
  const source = { id: "a", title: "第一课", platform: "bilibili", up: "甲", author_id: "42", analysis_eligible: true, analysis_author: "42" };
  analysis.state.library = [source, { ...source, id: "b", title: "第二课", author_id: "43", analysis_author: "43" }, { ...source, id: "c", analysis_eligible: false }];
  await analysis.context.refreshLibrary();
  analysis.read('reviewLibraryKeys = new Set(["a", "b"]); renderLibrary()');
  assert.deepEqual(ui("analysis-author").children.slice(1).map(option => option.textContent), ["甲 · B站 · 账号 42 · 1 篇", "甲 · B站 · 账号 43 · 1 篇"]);
  let job = null, submittedAnalysis, supportsCleanup = false, supportsFocus = false, evidenceProtocol;
  const method = { id: "m", kind: "methodology", title: "甲 · 选型", topic: "选型", created_at: 123456,
    sources: [{ key: "a", title: "第一课", up: "甲" }], notes: [{ key: "a", title: "第一课", cleanup_id: "n", content: "步骤依据" }], content: "# 适用边界\n\n<原文>",
    coverage: { segments: 1, no_evidence_segments: 0, evidence: 2, cited: 1, boundaries: 0, unreferenced: 1, unlinked_blocks: 0, rejected: 1 } };
  const cleanup = { ...method, id: "n", kind: "cleanup", title: source.title, topic: "", notes: [], coverage: undefined,
    groups: [{ start: 0, end: 28 }], content: "### 正文字符 [0,28) · 无时间戳\n\n样本少时先复核。", prompt: "保留讲者口吻" };
  const historical = { ...cleanup, id: "s", kind: "summary", content: "原有视频总结" };
  const fetchDefault = analysis.context.fetch;
  analysis.context.fetch = async () => ({ ...response({ detail: "Not Found" }, false), status: 404 });
  await analysis.context.syncAnalysisJob();
  assert.match(ui("analysis-job").textContent, /没有文稿分析接口.*重启本项目的工作台.*刷新页面/);
  assert.equal(ui("analysis-run").disabled, true);
  await assert.rejects(analysis.context.analysisRequest("results/missing"), /Not Found/);
  analysis.context.fetch = async () => ({ ...response({ detail: "服务暂不可用" }, false), status: 503 });
  await analysis.context.syncAnalysisJob();
  assert.match(ui("analysis-job").textContent, /服务暂不可用/);
  analysis.context.fetch = async (url, options) => {
    const payload = options?.body && JSON.parse(options.body);
    if (url === "/api/analysis/job") return response(supportsCleanup
      ? { job, supports_cleanup: true, supports_classification_focus: supportsFocus || undefined, evidence_protocol: evidenceProtocol, resumable: [] } : { job });
    if (url === "/api/analysis/enhance") return response({ prompt: payload.prompt + "；注明依据" });
    if (url === "/api/analysis/jobs") {
      submittedAnalysis = payload;
      job = { id: "job", kind: payload.kind, title: payload.topic || "整理", status: "running", completed: 0, total: 2 };
      return response(job);
    }
    if (url.startsWith("/api/analysis/jobs?kind=")) return response({ jobs: [], next_before: null });
    if (url === "/api/analysis/results") return response({ results: [method, { ...method, id: "k", kind: "knowledge", topic: "不同主题" }, cleanup, historical] });
    if (url === "/api/analysis/results/m") return response(method);
    if (url === "/api/analysis/results/m/skill") return response({ files: { "SKILL.md": "# 示例" } });
    if (url === "/api/analysis/results/n") return response(cleanup);
    if (url === "/api/analysis/results/s") return response(historical);
    if (url === "/api/analysis/results/m/apply") return response({ answer: payload.question + " → 分析结论" });
    return fetchDefault(url, options);
  };
  await analysis.context.syncAnalysisJob();
  ui("analysis-cleanup").onclick();
  assert.equal(ui("analysis-version-hint").hidden, false, "stale backend explains why cleanup is unavailable");
  assert.equal(ui("analysis-cleanup-fields").hidden, false);
  assert.match(ui("analysis-instructions").textContent, /每篇整理稿单独保存/);
  ui("lib-search").value = "第一课";
  analysis.context.renderLibrary();
  ui("analysis-select-visible").onclick();
  ui("lib-search").value = "";
  analysis.context.renderLibrary();
  assert.equal(analysis.read("analysisSelection.size"), 1, "filtered selection survives filter change");
  ui("analysis-select-visible").onclick();
  ui("analysis-prompt").value = "保留讲者口吻";
  ui("analysis-prompt").oninput();
  assert.match(ui("analysis-model-hint").textContent, /文稿总结模型.*API 基础地址、模型名称、API Key/);
  assert.equal(ui("analysis-run").disabled, true);
  assert.equal(ui("analysis-enhance").disabled, true);
  await ui("analysis-form").onsubmit(submit);
  assert.equal(submittedAnalysis, undefined);
  const modelConfig = { quality_enabled: false, quality_api_base: "https://analysis.example/v1",
    quality_model: "saved-model", quality_api_key_set: true, distill_api_base: "https://distill.example/v1",
    distill_model: "distill-model", distill_api_key_set: true };
  analysis.state.config = modelConfig;
  await analysis.context.loadConfig();
  ui("f-quality-model").value = "unsaved-model";
  analysis.context.updateAnalysisControls();
  assert.match(ui("analysis-model-hint").textContent, /saved-model/);
  assert.doesNotMatch(ui("analysis-model-hint").textContent, /unsaved-model/);
  assert.equal(ui("analysis-run").disabled, true);
  assert.equal(ui("analysis-enhance").disabled, true);
  await ui("analysis-form").onsubmit(submit);
  assert.equal(submittedAnalysis, undefined, "old backend never receives a cleanup request");
  supportsCleanup = true;
  await analysis.context.syncAnalysisJob();
  assert.equal(ui("analysis-version-hint").hidden, false);
  assert.match(ui("analysis-version-hint").textContent, /当前后台.*逐字核对.*重启/);
  assert.equal(ui("analysis-run").disabled, false, "old distillation rules do not block supported cleanup");
  evidenceProtocol = "clean-paragraphs-v1";
  await analysis.context.syncAnalysisJob();
  assert.equal(ui("analysis-version-hint").hidden, true);
  assert.equal(ui("analysis-run").disabled, false);
  assert.equal(ui("analysis-enhance").disabled, false);
  await ui("analysis-enhance").onclick();
  assert.equal(ui("analysis-prompt").value, "保留讲者口吻；注明依据");
  ui("analysis-restore").onclick();
  await ui("analysis-form").onsubmit(submit);
  assert.deepEqual(submittedAnalysis, { kind: "cleanup", keys: ["a", "b"], prompt: "保留讲者口吻" });
  assert.equal(ui("analysis-run").disabled, true);
  assert.match(ui("analysis-job").textContent, /整理稿/);
  job = { ...job, status: "partial", completed: 1, errors: [{ key: "b", message: "模型超时" }] };
  await analysis.context.syncAnalysisJob();
  assert.match(ui("analysis-errors").textContent, /b.*模型超时/);
  ui("analysis-prompt").value = "";
  ui("analysis-prompt").oninput();
  assert.equal(ui("analysis-enhance").disabled, true);
  assert.equal(ui("analysis-run").disabled, false, "default rules need no prompt");
  await ui("analysis-form").onsubmit(submit);
  assert.deepEqual(submittedAnalysis, { kind: "cleanup", keys: ["a", "b"], prompt: "" });
  job = null;
  await analysis.context.syncAnalysisJob();
  await analysis.context.showTab("library");
  ui("analysis-methodology").onclick();
  ui("analysis-scope").value = "author";
  ui("analysis-scope").onchange();
  assert.match(ui("analysis-instructions").textContent, /自动整理.*整理稿段落的含义.*依据不足/);
  ui("analysis-topic").value = "选型";
  ui("analysis-author").value = "42";
  ui("analysis-author").onchange();
  await ui("analysis-form").onsubmit(submit);
  assert.deepEqual(submittedAnalysis, { kind: "methodology", author: "42", topic: "选型" });
  assert.equal(ui("tab-distill-tasks").hidden, false);
  assert.equal(ui("distill-jobs-methodology")["aria-pressed"], "true");
  assert.match(ui("distill-jobs-rows").textContent, /选型.*运行中.*0 \/ 2/s);
  assert.equal(ui("analysis-job").textContent, "");
  job = null;
  await analysis.context.showTab("library");
  ui("analysis-knowledge").onclick();
  ui("analysis-scope").value = "selected";
  ui("analysis-scope").onchange();
  assert.match(ui("analysis-instructions").textContent, /整理稿段落的含义/);
  ui("analysis-small").checked = true;
  await ui("analysis-form").onsubmit(submit);
  assert.deepEqual(submittedAnalysis, { kind: "knowledge", keys: ["a", "b"], topic: "选型", small_batches: true });
  assert.equal(ui("distill-jobs-knowledge")["aria-pressed"], "true");
  await ui("analysis-results").onclick();
  assert.equal(ui("tab-distillation").hidden, false);
  assert.equal(ui("distill-sections").children.length, 2);
  await ui("distill-sections").children[0].children[1].children[0].onclick();
  assert.equal(ui("analysis-dialog").open, true);
  assert.match(ui("analysis-content").textContent, /<原文>/);
  assert.match(ui("analysis-coverage").textContent, /整理稿段落依据.*依据不足 1 条/);
  ui("analysis-result-topic").value = "选型";
  ui("analysis-result-topic").onchange();
  assert.match(ui("distill-sections").textContent, /甲 · 选型/);
  assert.doesNotMatch(ui("distill-sections").textContent, /不同主题/);
  assert.match(ui("skill-download").href, /\/m\/skill\.zip$/);
  await ui("skill-build").onclick();
  assert.equal(ui("skill-text").textContent, "# 示例");
  await ui("skill-build").onclick();
  assert.equal(ui("skill-preview").hidden, true);
  const savedNote = ui("analysis-sources").children.at(-2);
  savedNote.open = true;
  savedNote.ontoggle();
  assert.match(ui("analysis-sources").textContent, /第一课.*步骤依据/);
  const referencedCleanup = ui("analysis-sources").children.at(-1);
  referencedCleanup.open = true;
  const analysisFetch = analysis.context.fetch;
  analysis.context.fetch = async () => response({ detail: "暂时无法读取" }, false);
  await referencedCleanup.ontoggle();
  assert.match(referencedCleanup.textContent, /暂时无法读取.*重试/);
  analysis.context.fetch = analysisFetch;
  await referencedCleanup.ontoggle();
  assert.match(referencedCleanup.textContent, /查看本次整理稿.*整理稿第 1 段.*样本少时先复核/);
  assert.equal(ui("analysis-apply").hidden, false);
  ui("analysis-question").value = "怎么选？";
  ui("analysis-question").oninput({ target: ui("analysis-question") });
  analysis.state.config = { ...modelConfig, distill_api_key_set: false };
  await analysis.context.loadConfig();
  assert.match(ui("analysis-apply-model-hint").textContent, /蒸馏模型.*补全并保存API Key/);
  assert.doesNotMatch(ui("analysis-apply-model-hint").textContent, /API 基础地址|模型名称/);
  assert.equal(ui("analysis-ask").disabled, true);
  assert.equal(ui("analysis-detail").hidden, false, "saved results remain readable");
  analysis.state.config = modelConfig;
  await analysis.context.loadConfig();
  assert.equal(ui("analysis-ask").disabled, false);
  await ui("analysis-apply").onsubmit(submit);
  assert.match(ui("analysis-answer").textContent, /怎么选？ → 分析结论/);
  delete method.coverage.rejected;
  await analysis.context.loadAnalysisResult("m");
  assert.match(ui("analysis-coverage").textContent, /原文证据/);
  assert.doesNotMatch(ui("analysis-coverage").textContent, /整理稿段落依据/);
  for (const result of [cleanup, historical]) {
    ui("analysis-result-kind").value = result.kind;
    ui("analysis-result-kind").onchange();
    assert.equal(ui("analysis-result-topic").hidden, true);
    await ui("distill-sections").children[0].children[1].children[0].onclick();
    assert.match(ui("analysis-meta").textContent, result === cleanup ? /整理稿/ : /历史视频总结/);
    if (result === cleanup) assert.match(ui("analysis-content").textContent, /整理稿第 1 段 · 正文字符 \[0,28\).*样本少时先复核/);
    else assert.equal(ui("analysis-content").textContent, result.content);
    assert.equal(ui("analysis-apply").hidden, true);
    assert.equal(ui("analysis-skill").hidden, true);
  }
  job = null;
  supportsFocus = true;
  await analysis.context.showTab("library");
  await analysis.context.syncAnalysisJob();
  ui("analysis-cleanup").onclick();
  assert.equal(ui("analysis-cleanup-focus-field").hidden, false);
  ui("analysis-cleanup-focus").value = "  复盘  ";
  await ui("analysis-form").onsubmit(submit);
  assert.deepEqual(submittedAnalysis, { kind: "cleanup", keys: ["a", "b"], prompt: "", focus: "复盘" });

  job = null;
  await analysis.context.syncAnalysisJob();
  ui("analysis-methodology").onclick();
  ui("analysis-scope").value = "author";
  ui("analysis-scope").onchange();
  assert.equal(ui("analysis-topic-field").hidden, true);
  assert.equal(ui("analysis-method-focus-field").hidden, false);
  assert.equal(ui("analysis-method-topic-field").hidden, false);
  assert.equal(ui("analysis-run").disabled, false);
  await ui("analysis-form").onsubmit(submit);
  assert.deepEqual(submittedAnalysis, { kind: "methodology", author: "42" });

  job = null;
  await analysis.context.showTab("library");
  analysis.read('analysisSelection.delete("b")');
  ui("analysis-scope").value = "selected";
  ui("analysis-scope").onchange();
  ui("analysis-method-focus").value = "  判断依据  ";
  ui("analysis-method-topic").value = "  选型  ";
  await ui("analysis-form").onsubmit(submit);
  assert.deepEqual(submittedAnalysis, { kind: "methodology", keys: ["a"], topic: "选型", focus: "判断依据" });

  job = null;
  await analysis.context.showTab("library");
  ui("analysis-knowledge").onclick();
  assert.equal(ui("analysis-method-focus-field").hidden, true);
  assert.equal(ui("analysis-method-topic-field").hidden, true);
  ui("analysis-topic").value = "";
  ui("analysis-topic").oninput();
  assert.equal(ui("analysis-run").disabled, true);
  ui("analysis-topic").value = "判断方法";
  ui("analysis-topic").oninput();
  await ui("analysis-form").onsubmit(submit);
  assert.deepEqual(submittedAnalysis, { kind: "knowledge", keys: ["a"], topic: "判断方法", small_batches: true });

  job = { id: "retry", kind: "cleanup", status: "interrupted", title: "合成话题", segments: 7, total: 3, completed: 1, reused: 2 };
  let stopped = false;
  analysis.context.fetch = async (url) => {
    if (url === "/api/analysis/job") return response({ job, supports_cleanup: true, resumable: job.status === "interrupted" ? [job] : [] });
    if (url === "/api/analysis/jobs/retry/resume") { job.status = "running"; return response(job); }
    if (url === "/api/analysis/jobs/retry/stop") { stopped = true; job.stopping = true; return response({ ok: true }); }
    throw Error("未预期请求：" + url);
  };
  await analysis.context.syncAnalysisJob();
  assert.equal(ui("analysis-resume-job").value, "retry");
  assert.match(ui("analysis-job").textContent, /已处理 7 段/);
  await ui("analysis-resume").onclick();
  assert.equal(ui("analysis-stop").hidden, false);
  await ui("analysis-stop").onclick();
  assert.ok(stopped);
  assert.match(ui("analysis-job").textContent, /将.*暂停/);
  job = { ...job, stopping: false, settling: true };
  await analysis.context.syncAnalysisJob();
  assert.match(ui("analysis-job").textContent, /正在收尾/);
  assert.equal(ui("analysis-stop").hidden, true);
  assert.equal(ui("analysis-stop").disabled, true);
  assert.equal(ui("analysis-resume").disabled, true);
  assert.equal(ui("analysis-run").disabled, true);
  job = { id: "retry", kind: "methodology", status: "interrupted", title: "方法任务", total: 3, completed: 1 };
  stopped = false;
  const historyFetch = analysis.context.fetch;
  analysis.context.fetch = async (url, options) => {
    if (url.startsWith("/api/analysis/jobs?kind=")) {
      const query = new URLSearchParams(url.split("?")[1]), kind = query.get("kind");
      const older = query.has("before");
      const task = { id: kind + older, kind, status: "done", title: older ? "较早记录" : "完成记录", completed: 2, total: 2 };
      return response({ jobs: [task], next_before: kind === "methodology" && !older ? 39 : null });
    }
    return historyFetch(url, options);
  };
  await analysis.context.showTab("distill-tasks");
  await ui("distill-jobs-methodology").onclick();
  const firstJobAction = () => ui("distill-jobs-rows").children[0].children[4].firstElementChild.firstElementChild;
  assert.equal(firstJobAction().textContent, "继续");
  assert.equal(firstJobAction().disabled, false);
  assert.equal(ui("analysis-resume-block").hidden, true);
  await firstJobAction().onclick();
  assert.match(ui("distill-jobs-rows").textContent, /方法任务.*运行中/);
  assert.equal(firstJobAction().textContent, "暂停");
  await firstJobAction().onclick();
  assert.ok(stopped);
  assert.match(ui("distill-jobs-rows").textContent, /正在暂停/);
  await ui("distill-jobs-more").onclick();
  assert.match(ui("distill-jobs-rows").textContent, /完成记录.*较早记录/s);
  await ui("distill-jobs-knowledge").onclick();
  assert.doesNotMatch(ui("distill-jobs-rows").textContent, /方法任务|较早记录/);
  assert.equal(ui("distill-running-methodology").hidden, false);
  const detailFetch = analysis.context.fetch;
  let oldDetail;
  analysis.context.fetch = async (url, options) => {
    if (url === "/api/analysis/jobs/knowledgefalse") return new Promise(resolve => { oldDetail = resolve; });
    if (url === "/api/analysis/jobs/methodologyfalse") return response({
      id: "methodologyfalse", kind: "methodology", title: "方法详情", status: "failed", total: 2, completed: 1,
      scope: "author", sources: [{ id: "doc", title: "<原稿标题>", up: "合成作者" }],
      errors: [{ key: "doc", message: "模型超时" }],
    });
    return detailFetch(url, options);
  };
  const openRow = id => ui("distill-jobs-rows").children.find(row => row.dataset.jobId === id)
    .firstElementChild.firstElementChild.onclick();
  const earlierClick = openRow("knowledgefalse");
  assert.equal(ui("distill-detail-dialog").open, true);
  ui("distill-detail-close").onclick();
  ui("distill-detail-dialog").listeners.close();
  await ui("distill-jobs-methodology").onclick();
  await openRow("methodologyfalse");
  oldDetail(response({ id: "knowledgefalse", title: "迟到的详情", sources: [] }));
  await earlierClick;
  assert.equal(ui("distill-detail-title").textContent, "方法详情");
  assert.match(ui("distill-detail-overview").textContent, /方法论蒸馏.*失败.*1 \/ 2/);
  assert.match(ui("distill-detail-sources").textContent, /<原稿标题> · 合成作者/);
  assert.match(ui("distill-detail-error-list").textContent, /<原稿标题> · 模型超时/);
  assert.equal(ui("distill-detail-result").hidden, true);
  console.log("ok - cleanup with optional prompts, legacy results, distillation scopes, topic filters and saved method application");

  const research = await fixture(), r = id => research.nodes.get("#" + id);
  const named = { ...source, id: "yt-a", title: "另一平台异名", platform: "youtube", author_id: "UC42", up: "别名" };
  const collision = { ...source, id: "collision", title: "同名异人", author_id: "43" };
  const researchData = {
    people: [{ id: "p", name: "甲本人" }], domains: [{ id: "d", name: "组织管理", scope: "研究决策边界" }],
    accounts: [{ id: "a1", person_id: "p", account_key: "bilibili:id:42" }, { id: "a2", person_id: "p", account_key: "youtube:id:UC42" }],
    assignments: [{ id: "as", person_id: "p", key: "a", status: "本人发言", cleanup_id: "n", start: 1, end: 1 }],
    domain_sources: [{ id: "d1", domain_id: "d", key: "a" }, { id: "d2", domain_id: "d", key: "collision" }],
    origins: [],
  };
  const evidence = { id: "ev", claim_id: "claim", relation: "supports", claim: "保留充足信息", quote: "<原话>",
    source: { key: "a", title: "第一课" }, source_version: "n", location: "整理稿第 1 段 · 正文字符 [0,28)" };
  const links = [{ section: "可用规则", method: true, text: "规则条款", evidence: [evidence] }];
  const knowledgeLinks = [{ section: "概念框架", text: "知识条款", claim_ids: ["claim"], evidence: [evidence] }];
  const evidenceResult = { results: [{ result_id: "k", title: "知识成果", section: "概念框架", text: "知识条款", claim_id: "claim" }] };
  let submittedResearch;
  const researchDefault = research.context.fetch;
  research.context.fetch = async (url, options) => {
    if (url === "/api/research") return response(researchData);
    if (url === "/api/research/evidence/ev" || url === "/api/research/claims/claim") return response(evidenceResult);
    if (url === "/api/analysis/job") return response({ job: null, supports_cleanup: true, supports_classification_focus: true, evidence_protocol: "clean-paragraphs-v1", resumable: [] });
    if (url === "/api/analysis/jobs") {
      submittedResearch = JSON.parse(options.body);
      return response({ id: "research-job", kind: submittedResearch.kind, title: "研究", status: "done", total: 1, completed: 1 });
    }
    if (url.startsWith("/api/analysis/jobs?kind=")) return response({ jobs: [], next_before: null });
    if (url === "/api/analysis/results/m") return response({ ...method, links });
    if (url === "/api/analysis/results/k") return response({ ...method, id: "k", title: "知识成果", kind: "knowledge", links: knowledgeLinks });
    return researchDefault(url, options);
  };
  research.state.library = [source, named, collision];
  research.state.config = modelConfig;
  await research.context.loadConfig();
  await research.context.refreshLibrary();
  await r("menu-research").onclick();
  assert.equal(r("research-materials").textContent, "");
  assert.equal(r("research-cards").children.length, 2);
  r("research-cards").children[0].onclick();
  assert.match(r("research-materials").textContent, /第一课.*本人发言.*另一平台异名/);
  assert.doesNotMatch(r("research-materials").textContent, /同名异人/);
  r("research-domain").value = "d";
  r("research-domain").onchange();
  assert.match(r("research-selected-domain-scope").textContent, /研究决策边界/);
  assert.match(r("research-materials").textContent, /第一课/);
  assert.doesNotMatch(r("research-materials").textContent, /另一平台异名|同名异人/);
  research.read('activeUp = ""; reviewLibraryKeys = null');
  await research.context.syncAnalysisJob();
  r("research-methodology").onclick();
  assert.equal(r("analysis-method-focus-field").hidden, true);
  assert.equal(r("analysis-method-topic-field").hidden, true);
  r("analysis-method-focus").value = "常规方法重点";
  r("analysis-method-topic").value = "常规方法领域";
  assert.equal(r("analysis-run").disabled, true);
  r("analysis-topic").value = "授权边界";
  r("analysis-topic").oninput();
  assert.equal(r("library-analysis").hidden, false);
  await r("analysis-form").onsubmit(submit);
  assert.deepEqual(submittedResearch, { kind: "methodology", topic: "授权边界", research: { person_id: "p", domain_id: "d" } });
  await r("menu-research").onclick();
  r("research-cards").children[1].onclick();
  r("research-knowledge").onclick();
  r("analysis-small").checked = false;
  await r("analysis-form").onsubmit(submit);
  assert.deepEqual(submittedResearch, { kind: "knowledge", topic: "授权边界", small_batches: false, research: { domain_id: "d" } });
  await research.context.loadAnalysisResult("m");
  const rule = r("analysis-research-links").children[0];
  assert.match(rule.textContent, /可用规则.*观点 · 保留充足信息.*整理稿第 1 段.*<原话>/);
  const evidenceRow = rule.children.at(-1);
  await evidenceRow.children.find(node => node.textContent === "反查引用此证据的成果").onclick();
  await evidenceRow.children.at(-1).children[0].children[0].onclick();
  assert.equal(r("analysis-detail-title").textContent, "知识成果");
  assert.equal(r("analysis-research").open, true);
  assert.equal(r("analysis-research-links").children[0].open, true);
  assert.match(r("analysis-research-links").textContent, /概念框架.*知识条款/);
  await research.context.loadAnalysisResult("m");
  const claimRow = r("analysis-research-links").children[0].children.at(-1);
  const viewClaim = claimRow.children.find(node => node.textContent === "查看引用此观点的成果");
  await viewClaim.onclick();
  await claimRow.children[claimRow.children.indexOf(viewClaim) + 1].children[0].children[0].onclick();
  assert.equal(r("analysis-research-links").children[0].open, true);
  console.log("PASS research intersection, same-name isolation, both submissions and exact cross-result claim/evidence tracing");

}

main().catch((error) => { console.error(error); process.exitCode = 1; });
