/* The index, one selected topic, and individually opened citations. */
"use strict";

function renderTopicResults(root, index, resultPath, requestTopics, downloadUrl = path => "/api/analysis/" + path) {
  const make = (tag, value) => {
    const node = document.createElement(tag);
    if (value != null) node.textContent = value;
    return node;
  };
  const download = (label, path, filename) => {
    const link = make("a", label);
    link.href = downloadUrl(path);
    link.download = filename;
    return link;
  };
  const status = () => {
    const node = make("p");
    node.setAttribute("role", "status");
    return node;
  };
  const evidence = (path, id, number) => {
    const card = make("details");
    card.append(make("summary", "证据 " + number + " · 出处与前后文"));
    const body = make("div");
    card.append(body);
    let pending = false, loaded = false;
    card.ontoggle = async () => {
      if (!card.open || pending || loaded) return;
      pending = true;
      const message = status();
      message.textContent = "正在读取出处…";
      body.replaceChildren(message);
      try {
        const citation = await requestTopics(path + "/evidence/" + encodeURIComponent(id));
        if (!card.isConnected) return;
        body.replaceChildren(
          make("p", [citation.title || citation.source, citation.timestamp,
            citation.index == null ? "" : "第 " + citation.index + " 段", citation.speaker].filter(Boolean).join(" · ")),
          make("blockquote", citation.quote),
        );
        if (citation.context?.length) {
          body.append(make("h5", "整理稿前后文"));
          for (const paragraph of citation.context) {
            const row = make("p");
            if (paragraph.index === citation.index) row.className = "topic-cited";
            row.append(make("strong", ["第 " + paragraph.index + " 段", paragraph.timestamp].filter(Boolean).join(" · ")),
              document.createTextNode("　" + paragraph.text));
            body.append(row);
          }
        }
        loaded = true;
      } catch (error) {
        message.textContent = "读取证据失败 · " + error.message + "。折叠后重新展开可重试。";
      } finally {
        pending = false;
      }
    };
    return card;
  };

  const passages = path => {
    const card = make("details");
    const rows = make("ol");
    const message = status();
    const more = make("button", "加载更多关联段落");
    more.type = "button";
    more.hidden = true;
    card.append(make("summary", "阅读主题关联文稿"), rows, message, more);
    let next = 0, started = false;
    const load = async () => {
      more.disabled = true;
      message.textContent = "正在读取关联段落…";
      try {
        const page = await requestTopics(path + "/passages?offset=" + encodeURIComponent(next) + "&limit=20");
        if (!card.isConnected) return;
        for (const paragraph of page.items) {
          const row = make("li");
          row.append(make("strong", [paragraph.title || paragraph.source,
            "第 " + paragraph.index + " 段", paragraph.timestamp].filter(Boolean).join(" · ")),
          make("p", paragraph.text));
          rows.append(row);
        }
        next = page.next_offset;
        more.textContent = "加载更多关联段落";
        more.hidden = next == null;
        message.textContent = rows.childNodes.length ? "" : "暂无关联段落。";
      } catch (error) {
        message.textContent = "读取关联段落失败 · " + error.message;
        more.textContent = "重试读取关联段落";
        more.hidden = false;
      } finally {
        more.disabled = false;
      }
    };
    more.onclick = load;
    card.ontoggle = () => {
      if (!card.open || started) return;
      started = true;
      load();
    };
    return card;
  };

  const grid = make("div");
  grid.className = "topic-reader";
  const nav = make("nav");
  nav.setAttribute("aria-label", "成果主题");
  nav.append(make("h3", "主题"));
  const list = make("ul");
  const picker = make("select");
  picker.className = "topic-picker";
  picker.setAttribute("aria-label", "选择主题");
  const placeholder = make("option", "选择要阅读的主题");
  placeholder.value = "";
  placeholder.disabled = true;
  placeholder.selected = true;
  picker.append(placeholder);
  const details = make("section");
  details.setAttribute("aria-label", "主题详情");
  let active = null, revision = 0;
  const openTopic = new Map();
  for (const topic of index.topics) {
    const item = make("li");
    const button = make("button", topic.title);
    button.type = "button";
    button.setAttribute("aria-current", "false");
    item.append(button);
    list.append(item);
    const option = make("option", topic.title);
    option.value = String(topic.id);
    picker.append(option);
    const loadTopic = async ({methodIndex, openEvidence, focus = false} = {}) => {
      const current = ++revision;
      const path = resultPath + "/topics/" + encodeURIComponent(topic.id);
      active?.setAttribute("aria-current", "false");
      active = button;
      button.setAttribute("aria-current", "true");
      picker.value = String(topic.id);
      const message = status();
      message.textContent = "正在读取主题…";
      details.replaceChildren(message);
      try {
        const topicDetail = await requestTopics(path);
        if (current !== revision || !details.isConnected) return;
        details.replaceChildren(make("h3", topicDetail.title));
        const topicHeading = details.firstElementChild;
        if (topicDetail.summary) details.append(make("p", topicDetail.summary));
        if (topicDetail.download_available !== false) {
          details.append(download("下载主题关联文稿", path + "/download", "主题关联文稿.md"), passages(path));
        }
        if (index.kind !== "cleanup" && !topicDetail.methods?.length) {
          details.append(make("p", "这个主题暂无通过核对的方法。"));
        }
        if (topicDetail.rejected > 0 || topicDetail.review_over_budget > 0) {
          const rejected = topicDetail.rejected > 0 ? topicDetail.rejected + " 条候选未通过核对。" : "";
          const overBudget = topicDetail.review_over_budget > 0
            ? (rejected ? "其中 " : "") + topicDetail.review_over_budget + " 条候选的完整终审超出模型预算。"
            : "";
          details.append(make("p", "核对结果 · " + rejected + overBudget));
        }
        let target = topicHeading;
        for (const [methodOffset, method] of (topicDetail.methods || []).entries()) {
          const article = make("article");
          article.append(make("h4", method.title));
          if (method.status) article.append(make("p", method.status));
          if (method.description) article.append(make("p", method.description));
          const fields = make("dl");
          for (const [label, value] of [["对比参照", method.comparison], ["适用条件与边界", method.conditions]]) {
            if (value) fields.append(make("dt", label), make("dd", value));
          }
          if (fields.childNodes.length) article.append(fields);
          (method.evidence_ids || []).forEach((id, offset) => article.append(evidence(path, id, offset + 1)));
          details.append(article);
          if (methodOffset === methodIndex) {
            target = article.firstElementChild;
            const citation = openEvidence && article.querySelector("details");
            if (citation) citation.open = true;
          }
        }
        if (focus) {
          target.tabIndex = -1;
          target.focus({preventScroll: true});
          target.scrollIntoView({block: "nearest"});
        }
      } catch (error) {
        if (current === revision) message.textContent = "读取主题失败 · " + error.message + "。再次选择此主题可重试。";
      }
    };
    button.onclick = () => loadTopic();
    openTopic.set(String(topic.id), loadTopic);
  }
  if (!index.topics.length) nav.append(make("p", "暂无归并主题。"));
  else {
    picker.onchange = () => openTopic.get(picker.value)?.();
    nav.append(picker, list);
    details.append(make("p", index.kind === "cleanup" ? "选择主题阅读或下载关联文稿。" : "选择主题查看方法、适用条件和出处。"));
  }
  grid.append(nav, details);
  root.replaceChildren(grid);
  if (index.graph_available) {
    const views = make("div");
    views.className = "method-result-views";
    const skyButton = make("button", "方法论星空图");
    const listButton = make("button", "主题列表");
    const sky = make("section");
    sky.setAttribute("aria-label", "方法论星空图");
    views.append(skyButton, listButton);
    if (index.graph_download_available !== false) {
      views.append(download("下载星图", resultPath + "/graph/download", "方法论星空图.html"));
    }
    root.prepend(views, sky);
    let loading = false, loaded = false;
    const showList = () => {
      sky.hidden = true;
      grid.hidden = false;
      skyButton.setAttribute("aria-pressed", "false");
      listButton.setAttribute("aria-pressed", "true");
    };
    const showSky = async () => {
      sky.hidden = false;
      grid.hidden = true;
      skyButton.setAttribute("aria-pressed", "true");
      listButton.setAttribute("aria-pressed", "false");
      if (loading || loaded) return;
      loading = true;
      const message = status();
      message.textContent = "正在读取方法论星空图…";
      sky.replaceChildren(message);
      try {
        const graph = await requestTopics(resultPath + "/graph");
        if (!sky.isConnected) return;
        renderMethodGraph(sky, graph, {onReference(ref, {openEvidence}) {
          const loadTopic = openTopic.get(String(ref.topic_id));
          if (!loadTopic) return;
          showList();
          loadTopic({methodIndex: ref.method_index, openEvidence, focus: true});
        }});
        loaded = true;
      } catch (error) {
        message.textContent = "读取星空图失败 · " + error.message + "。再次选择星空图可重试。";
        sky.replaceChildren(message);
      } finally {
        loading = false;
      }
    };
    skyButton.onclick = showSky;
    listButton.onclick = showList;
    showSky();
  }
  if (index.timelines?.length) {
    const files = make("details");
    files.className = "topic-timelines";
    files.append(make("summary", "逐篇时间线整理字幕（" + index.timelines.length + " 篇）"));
    files.ontoggle = () => {
      if (!files.open) return;
      const links = make("ul");
      for (const row of index.timelines) {
        const item = make("li");
        const title = row.title || row.key;
        const path = resultPath + "/timelines/" + encodeURIComponent(row.index);
        const actions = make("div");
        actions.append(download("Markdown 时间线稿", path + "/download", title + ".md"));
        if (row.has_srt === true) {
          actions.append(download("SRT 字幕", path + "/subtitles.srt", title + ".srt"));
        }
        item.append(make("span", title), actions);
        links.append(item);
      }
      files.append(links);
      files.ontoggle = null;
    };
    root.append(files);
  }
}

function renderLegacyResult(root, index, resultPath, requestPage, sourceActions) {
  const make = (tag, text) => {
    const node = document.createElement(tag);
    if (text != null) node.textContent = text;
    return node;
  };
  const button = (text, action) => {
    const node = make("button", text);
    node.type = "button";
    node.onclick = action;
    return node;
  };
  const pager = (path, allowCleanup) => {
    const host = make("div");
    let currentPage = 0;
    const load = async page => {
      const message = make("p", "正在读取…");
      message.setAttribute("role", "status");
      host.replaceChildren(message);
      try {
        const data = await requestPage(path + "?page=" + page);
        if (!host.isConnected) return;
        currentPage = data.page;
        const text = make("div");
        text.className = "reader-markdown";
        if (data.content) sourceActions.markdown(text, data.content);
        else text.append(make("p", "此处暂无已保存正文。"));
        host.replaceChildren(text);
        if (allowCleanup && data.cleanup_id) host.append(sourceActions.cleanup(data.cleanup_id));
        if (data.pages > 1) {
          const controls = make("div");
          controls.className = "topic-page-controls";
          const previous = button("上一页", () => load(currentPage - 1));
          previous.disabled = currentPage === 0;
          const next = button("下一页", () => load(currentPage + 1));
          next.disabled = currentPage + 1 >= data.pages;
          const jump = make("form");
          const label = make("label", "跳到第 ");
          const pageInput = make("input");
          pageInput.type = "number";
          pageInput.setAttribute("aria-label", "跳到页码");
          pageInput.min = "1";
          pageInput.max = String(data.pages);
          pageInput.required = true;
          pageInput.value = String(currentPage + 1);
          label.append(pageInput, document.createTextNode(" 页"));
          const submit = make("button", "跳转");
          submit.type = "submit";
          jump.append(label, submit);
          jump.onsubmit = event => {
            event.preventDefault();
            const target = pageInput.valueAsNumber - 1;
            if (Number.isInteger(target) && target >= 0 && target < data.pages && target !== currentPage) {
              load(target);
            }
          };
          controls.append(previous, make("span", "第 " + (currentPage + 1) + " / " + data.pages + " 页"), next, jump);
          host.append(controls);
        }
      } catch (error) {
        message.textContent = "读取失败 · " + error.message;
        host.append(button("重试", () => load(page)));
      }
    };
    return { host, load };
  };
  const grid = make("div");
  grid.className = "topic-reader";
  const navigation = make("nav");
  navigation.setAttribute("aria-label", "历史成果栏目");
  const list = make("ul");
  navigation.append(make("h3", "原成果栏目"), list);
  const reading = make("section");
  reading.setAttribute("aria-label", "栏目正文");
  reading.append(make("p", "选择原有栏目阅读。"));
  let active = null;
  for (const section of index.sections) {
    const node = button(section.title, () => {
      active?.setAttribute("aria-current", "false");
      node.setAttribute("aria-current", "true");
      active = node;
      const view = pager(resultPath + "/sections/" + encodeURIComponent(section.index), false);
      reading.replaceChildren(make("h3", section.title), view.host);
      view.load(0);
    });
    const item = make("li");
    item.append(node);
    list.append(item);
  }
  grid.append(navigation, reading);
  root.replaceChildren(grid);
  if (!index.sources?.length) return;
  const sources = make("details");
  sources.className = "topic-timelines";
  sources.append(make("summary", "原稿来源与逐篇笔记（" + index.sources.length + " 篇）"));
  sources.ontoggle = () => {
    if (!sources.open) return;
    index.sources.forEach((source, i) => {
      const item = make("div");
      item.append(make("h4", [source.title || source.key, source.up].filter(Boolean).join(" · ")));
      const original = sourceActions.original(source);
      if (original) item.append(original);
      const notes = make("details");
      const view = pager(resultPath + "/source-notes/" + encodeURIComponent(source.index ?? i), true);
      notes.append(make("summary", "读取逐篇笔记"), view.host);
      notes.ontoggle = () => {
        if (!notes.open) return;
        notes.ontoggle = null;
        view.load(0);
      };
      item.append(notes);
      sources.append(item);
    });
    sources.ontoggle = null;
  };
  root.append(sources);
}
