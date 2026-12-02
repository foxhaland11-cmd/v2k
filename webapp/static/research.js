"use strict";

let researchData = null;
let researchPage = false, researchManaging = false, researchCard = null;
let researchLoad = 0;
const researchSelected = new Map();
const researchRoles = ["待确认", "本人发言", "转述", "仅提及"];

function researchScope() {
  const person_id = $("#research-person").value, domain_id = $("#research-domain").value;
  return { ...(person_id && { person_id }), ...(domain_id && { domain_id }) };
}

function researchScopeText(scope) {
  return [scope?.person?.name || scope?.person_id, scope?.domain?.name || scope?.domain_id].filter(Boolean).join(" × ");
}

async function researchRequest(path = "", method = "GET", data) {
  const response = await fetch("/api/research" + path, {
    method,
    ...(data && { headers: { "Content-Type": "application/json" }, body: JSON.stringify(data) }),
  });
  const result = response.status === 204 ? null : await response.json();
  if (!response.ok) throw new Error(errorText(result?.detail, "研究请求失败"));
  return result;
}

function researchOptions(select, values, placeholder, previous = select.value) {
  const option = (value, label) => Object.assign(el("option", "", label), { value });
  select.replaceChildren(option("", placeholder), ...values.map(([id, name]) => option(id, name)));
  select.value = values.some(([id]) => id === previous) ? previous : "";
}

async function loadResearch() {
  const request = ++researchLoad;
  try {
    const data = await researchRequest();
    if (request !== researchLoad) return;
    researchData = data;
    $("#research-refresh").hidden = true;
    renderResearch();
  } catch (error) {
    if (request !== researchLoad) return;
    $("#research-refresh").hidden = false;
    throw error;
  }
}

async function researchAction(action, control) {
  if (control) control.disabled = true;
  analysisMessage("#research-message", "正在处理…");
  try {
    await action();
    analysisMessage("#research-message", "");
  } catch (error) {
    analysisMessage("#research-message", error.message, "err");
  } finally {
    if (control) control.disabled = false;
    updateResearchActions();
  }
}

function researchButton(label, action) {
  const button = el("button", "mini", label);
  button.type = "button";
  button.onclick = () => researchAction(action, button);
  return button;
}

function researchReadButton(article, label) {
  const button = el("button", "mini", label);
  button.type = "button";
  button.onclick = () => {
    analysisMessage("#research-message", "");
    return openReader(article, "#research-message");
  };
  return button;
}

async function changeResearch(collection, payload, remove = false) {
  await researchRequest("/" + collection + (remove ? "/" + encodeURIComponent(payload.id) : ""),
    remove ? "DELETE" : "POST", remove ? undefined : payload);
  await loadResearch();
}

function researchAccountKey(article) {
  return article.author_id ? mediaPlatform(article) + ":id:" + article.author_id : "";
}

function researchMembers(data, scope, article) {
  const key = mediaKey(article);
  const assignments = data.assignments.filter(row => row.key === key && row.person_id === scope.person_id);
  const account = researchAccountKey(article);
  const candidate = data.accounts.some(row =>
    row.person_id === scope.person_id && row.account_key === (account || article.library_author));
  const inDomain = data.domain_sources.some(row => row.key === key && row.domain_id === scope.domain_id);
  return { assignments, candidate, inDomain, included: (!scope.person_id || !!candidate || assignments.length > 0) && (!scope.domain_id || inDomain) };
}

function resetResearchDetail() {
  researchCard = null;
  $("#analysis-research-option").hidden = true;
  $("#research-person").value = $("#research-domain").value = "";
  $("#research-search").value = $("#research-article").value = "";
  if ($("#analysis-scope").value === "research") {
    $("#analysis-scope").value = "author";
    analysisKind = "";
    $("#library-analysis").open = false;
  }
}

function showLibraryPage(research, collection = false) {
  researchPage = research;
  resetResearchDetail();
  researchManaging = false;
  researchSelected.clear();
  $("#menu-manuscripts").setAttribute("aria-current", research ? "false" : "page");
  $("#menu-research").setAttribute("aria-current", research ? "page" : "false");
  $("#library-research").hidden = !research;
  $("#library-all").hidden = $("#library-manuscripts").hidden = research;
  $("#research-materials").hidden = true;
  if (!collection) {
    activeUp = null;
    reviewLibraryKeys = null;
    $("#review-library-scope").hidden = true;
  }
  renderLibrary();
  if (research) {
    renderResearch();
    return researchAction(loadResearch);
  }
}

function updateResearchSelection() {
  const count = researchSelected.size;
  $("#research-count").textContent = "已选 " + count + " 项";
  $("#research-rename").disabled = count !== 1;
  $("#research-delete").disabled = !count;
}

function renderResearchCards() {
  const grid = $("#research-cards");
  grid.replaceChildren();
  $("#research-manage").textContent = researchManaging ? "完成" : "编辑";
  $("#research-manage").setAttribute("aria-pressed", String(researchManaging));
  $("#research-add").hidden = researchManaging;
  $("#research-bulk").hidden = !researchManaging;
  const available = new Set();
  for (const collection of ["people", "domains"]) {
    const person = collection === "people";
    for (const row of researchData?.[collection] || []) {
      const key = collection + "/" + row.id;
      available.add(key);
      const accounts = new Set(person ? researchData.accounts.filter(a => a.person_id === row.id).map(a => a.account_key) : []);
      const keys = new Set((person ? researchData.assignments : researchData.domain_sources)
        .filter(a => (person ? a.person_id : a.domain_id) === row.id).map(a => a.key));
      const count = articles.filter(a => keys.has(mediaKey(a)) || accounts.has(researchAccountKey(a) || a.library_author)).length;
      const card = el(researchManaging ? "label" : "button", "collection-card research-card");
      card.dataset.key = key;
      card.append(el("strong", "", row.name),
        el("span", "muted", (person ? "人物" : "领域") + " · " + count + " 篇"));
      if (researchManaging) {
        const check = el("input");
        check.type = "checkbox";
        check.checked = researchSelected.has(key);
        check.setAttribute("aria-label", "选择" + (person ? "人物" : "领域") + "「" + row.name + "」");
        check.onchange = () => {
          if (check.checked) researchSelected.set(key, { collection, id: row.id });
          else researchSelected.delete(key);
          updateResearchSelection();
        };
        card.append(check);
      } else {
        card.type = "button";
        card.onclick = () => {
          researchCard = { collection, id: row.id };
          renderResearch();
          $("#research-back").focus();
        };
      }
      grid.append(card);
    }
  }
  for (const key of researchSelected.keys()) if (!available.has(key)) researchSelected.delete(key);
  if (researchData && !available.size) grid.append(el("p", "hint", "暂无人物或领域"));
  updateResearchSelection();
}

function updateResearchActions() {
  const scope = researchScope();
  for (const kind of distillationKinds) $("#research-" + kind).disabled = !researchData || (!scope.person_id && !scope.domain_id);
  updateAnalysisControls();
}

function renderResearch() {
  const person = researchCard?.collection === "people";
  const row = researchData?.[researchCard?.collection]?.find(item => item.id === researchCard.id);
  if (researchCard && !row) resetResearchDetail();
  $("#research-title").textContent = row?.name || "人物和领域";
  $("#research-toolbar").hidden = $("#research-cards").hidden = !!row;
  $("#research-detail").hidden = $("#research-materials").hidden = $("#research-back").hidden = !row;
  $("#analysis-research-option").hidden = !row;
  if (!row) {
    $("#research-materials").replaceChildren();
    renderResearchCards();
    $("#library-analysis").hidden = !analysisPanelVisible();
    updateResearchActions();
    return;
  }
  $("#research-person-field").hidden = person;
  $("#research-domain-field").hidden = !person;
  const { people, domains } = researchData;
  researchOptions($("#research-person"), people.map(row => [row.id, row.name]), "全部人物", person ? row.id : $("#research-person").value);
  researchOptions($("#research-domain"), domains.map(row => [row.id, row.name]), "全部领域", person ? $("#research-domain").value : row.id);
  const scope = researchScope();
  $("#research-account-detail").hidden = !scope.person_id;
  $("#research-selected-domain-scope").textContent = domains.find(row => row.id === scope.domain_id)?.scope || "";
  const accountLabels = new Map(articles.filter(row => row.author_id).map(row => [
    researchAccountKey(row), [platformName(row), row.up, "账号 " + row.author_id].filter(Boolean).join(" · "),
  ]));
  const linked = researchData.accounts.filter(row => row.person_id === scope.person_id);
  const accounts = [...accountLabels].filter(([key]) => !linked.some(row => row.account_key === key));
  researchOptions($("#research-account"), accounts, "选择平台账号");
  $("#research-account-form").hidden = !scope.person_id || !accounts.length;
  $("#research-accounts").replaceChildren(...linked.map(row => {
    const affected = articles.filter(article => (researchAccountKey(article) || article.library_author) === row.account_key);
    const details = el("details"), item = el("li");
    details.append(el("summary", "", [accountLabels.get(row.account_key) || row.account_key, affected.length + " 篇候选稿"].join(" · ")),
      el("p", "hint", affected.map(article => article.title || mediaKey(article)).join("、")),
      researchButton("解除账号关联", () => changeResearch("accounts", row, true)));
    item.append(details);
    return item;
  }));
  const materials = $("#research-materials");
  const rows = [];
  if (scope.person_id || scope.domain_id) for (const article of articles) {
    const { assignments, candidate, included } = researchMembers(researchData, scope, article);
    if (!included) continue;
    const visibleAssignments = scope.person_id ? assignments : researchData.assignments.filter(row => row.key === mediaKey(article));
    const item = el("li");
    item.append(researchReadButton(article, article.title || mediaKey(article)),
      el("span", "", " " + [platformName(article), article.up, mediaKey(article),
        candidate && (article.author_id ? "本人账号候选稿" : "昵称匹配候选稿"),
        ...visibleAssignments.map(row => [
          !scope.person_id && people.find(person => person.id === row.person_id)?.name,
          row.status + (row.cleanup_id ? "（第 " + row.start + "–" + row.end + " 段）" : ""),
        ].filter(Boolean).join(" ")),
        !candidate && assignments.length > 0 && "其他来源",
      ].filter(Boolean).join(" · ")));
    const source = researchSourceLink(article.source_url);
    if (source) item.append(source);
    const origin = researchData.origins.find(row => row.key === mediaKey(article));
    if (origin) item.append(el("span", "", " · 同源组 " + origin.source_group));
    rows.push(item);
  }
  materials.replaceChildren(...rows);
  if ((scope.person_id || scope.domain_id) && !rows.length) materials.append(el("li", "hint", "当前范围没有相关材料。"));
  renderResearchPicker();
  updateResearchActions();
}

function researchSourceLink(url) {
  if (!/^https?:\/\//i.test(url || "")) return null;
  const link = el("a", "mini", "打开来源");
  link.href = url;
  link.target = "_blank";
  link.rel = "noopener noreferrer";
  return link;
}

function renderResearchPicker() {
  const search = $("#research-search").value.trim().toLowerCase();
  const matches = articles.filter(row => [row.title, row.up, mediaKey(row)].some(text => text?.toLowerCase().includes(search)));
  researchOptions($("#research-article"), matches.map(row =>
    [mediaKey(row), [row.title || mediaKey(row), platformName(row), row.up, mediaKey(row)].filter(Boolean).join(" · ")]), "选择稿件");
  renderResearchEditor();
}

function researchInput(parent, label, input) {
  const field = el("label", "field", label);
  field.append(input);
  parent.append(field);
  return input;
}

function renderResearchEditor() {
  const editor = $("#research-editor");
  editor.replaceChildren();
  const key = $("#research-article").value, scope = researchScope();
  const article = articles.find(row => mediaKey(row) === key);
  if (!article || !researchData) return;
  const { assignments, inDomain } = researchMembers(researchData, scope, article);
  editor.append(researchReadButton(article, "打开稿件与出处"));
  if (scope.domain_id) {
    const row = researchData.domain_sources.find(item => item.key === key && item.domain_id === scope.domain_id);
    editor.append(researchButton(inDomain ? "移出所选领域" : "加入所选领域",
      () => changeResearch("domain-sources", row || { key, domain_id: scope.domain_id }, inDomain)));
  }
  for (const row of assignments) {
    const line = el("div", "analysis-source", row.status + (row.cleanup_id ? " · 第 " + row.start + "–" + row.end + " 段" : " · 整稿"));
    if (row.cleanup_id) line.append(cleanupDisclosure(row.cleanup_id));
    line.append(researchButton("撤销此归属", () => changeResearch("assignments", row, true)));
    editor.append(line);
  }
  if (scope.person_id) {
    const state = researchInput(editor, "人物归属", el("select"));
    researchOptions(state, researchRoles.map(role => [role, role]), "选择归属");
    const paragraphs = researchInput(editor, "整理稿版本", el("select"));
    researchOptions(paragraphs, [], "整稿");
    const range = el("div", "field");
    range.hidden = true;
    const start = researchInput(range, "起始段号", Object.assign(el("input"), { type: "number", min: 1, step: 1 }));
    const end = researchInput(range, "结束段号（含）", Object.assign(el("input"), { type: "number", min: 1, step: 1 }));
    const preview = el("div");
    paragraphs.onchange = () => {
      range.hidden = !paragraphs.value;
      preview.replaceChildren(...(paragraphs.value ? [cleanupDisclosure(paragraphs.value)] : []));
    };
    editor.append(range, preview);
    const load = researchButton("载入可选整理稿", async () => {
      const versions = await researchRequest("/cleanups?key=" + encodeURIComponent(key));
      researchOptions(paragraphs, versions.map(row => [row.id, [row.title, row.id, row.paragraph_count + " 段"].filter(Boolean).join(" · ")]), "整稿");
      paragraphs.onchange();
      if (!versions.length) preview.textContent = "该稿件尚无可选整理稿。";
    });
    editor.append(load, researchButton("保存归属", () => {
      if (!state.value) throw new Error("请先选择人物归属。");
      if (paragraphs.value && (!Number.isInteger(Number(start.value)) || !Number.isInteger(Number(end.value))
          || Number(start.value) < 1 || Number(end.value) < Number(start.value))) throw new Error("请输入有效的起止段号。");
      return changeResearch("assignments", { key, person_id: scope.person_id, status: state.value,
        ...(paragraphs.value && { cleanup_id: paragraphs.value, start: Number(start.value), end: Number(end.value) }),
      });
    }));
  }
  const origin = researchData.origins.find(row => row.key === key);
  const group = researchInput(editor, "同源组（同一原始来源填写相同名称）",
    Object.assign(el("input"), { value: origin?.source_group || "", maxLength: 300 }));
  editor.append(researchButton("保存同源组", () => {
    if (!group.value.trim()) throw new Error("请输入同源组名称。");
    return changeResearch("origins", { key, source_group: group.value.trim() });
  }));
  if (origin) {
    editor.append(researchButton("移出同源组", () => changeResearch("origins", origin, true)));
    const related = researchData.origins.filter(row => row.source_group === origin.source_group && row.key !== key);
    for (const row of related) {
      const other = articles.find(item => mediaKey(item) === row.key);
      editor.append(other ? researchReadButton(other, "查看同源稿 " + (other.title || row.key))
        : el("p", "hint", row.key + " · 稿件已不可用"));
    }
  }
}

function initResearch() {
  updateResearchActions();
  $("#menu-manuscripts").onclick = () => showLibraryPage(false);
  $("#menu-research").onclick = () => showLibraryPage(true);
  $("#research-back").onclick = () => {
    const key = researchCard.collection + "/" + researchCard.id;
    resetResearchDetail();
    renderResearch();
    Array.from($("#research-cards").children).find(card => card.dataset.key === key)?.focus();
  };
  $("#research-refresh").onclick = () => researchAction(loadResearch, $("#research-refresh"));
  for (const field of ["person", "domain"]) $("#research-" + field).onchange = renderResearch;
  $("#research-search").oninput = renderResearchPicker;
  $("#research-article").onchange = renderResearchEditor;
  $("#research-entity").onchange = () => {
    $("#research-domain-scope-field").hidden = $("#research-entity").value !== "domains";
  };
  $("#research-manage").onclick = () => {
    researchManaging = !researchManaging;
    researchSelected.clear();
    renderResearchCards();
  };
  const dialog = $("#research-dialog"), type = $("#research-entity"), save = $("#research-save");
  function editEntity(ref) {
    const row = ref && researchData[ref.collection].find(item => item.id === ref.id);
    dialog.dataset.entityId = row?.id || "";
    type.disabled = !!row;
    type.value = ref?.collection || "people";
    type.onchange();
    $("#research-form-title").textContent = row ? "编辑" + (type.value === "people" ? "人物" : "领域") : "新增人物或领域";
    $("#research-name").value = row?.name || "";
    $("#research-domain-scope").value = row?.scope || "";
    $("#research-form-error").textContent = "";
    dialog.showModal();
    $("#research-name").focus();
  }
  $("#research-add").onclick = () => editEntity();
  $("#research-rename").onclick = () => {
    if (researchSelected.size === 1) editEntity(researchSelected.values().next().value);
  };
  $("#research-cancel").onclick = () => dialog.close();
  dialog.oncancel = event => { if (save.disabled) event.preventDefault(); };
  $("#research-entity-form").onsubmit = async event => {
    event.preventDefault();
    if (save.disabled) return;
    save.disabled = $("#research-cancel").disabled = true;
    const collection = type.value, id = dialog.dataset.entityId;
    try {
      const name = $("#research-name").value.trim();
      if (!name) throw new Error("请填写名称。");
      await researchRequest("/" + collection, "POST", { name, ...(id && { id }),
        ...(collection === "domains" && { scope: $("#research-domain-scope").value.trim() }) });
      dialog.close();
      await researchAction(loadResearch);
    } catch (error) {
      $("#research-form-error").textContent = error.message;
    } finally {
      save.disabled = $("#research-cancel").disabled = false;
    }
  };
  $("#research-delete").onclick = async () => {
    const items = [...researchSelected.values()];
    if (!items.length || !window.confirm("删除所选 " + items.length + " 张卡片及其关联？原始稿件、已有任务和蒸馏成果将保留。")) return;
    $("#research-bulk").inert = $("#research-cards").inert = true;
    try {
      await researchAction(async () => {
        await researchRequest("/entities/delete", "POST", { items });
        researchSelected.clear();
        researchData = null;
        renderResearch();
        await loadResearch();
      });
    } finally {
      $("#research-bulk").inert = $("#research-cards").inert = false;
    }
  };
  $("#research-account-form").onsubmit = event => {
    event.preventDefault();
    const account_key = $("#research-account").value;
    if (account_key) return researchAction(() => changeResearch("accounts", { account_key, person_id: researchScope().person_id }));
  };
  for (const kind of distillationKinds) $("#research-" + kind).onclick = () => {
    $("#analysis-scope").value = "research";
    $("#library-analysis").hidden = false;
    $("#library-analysis").open = true;
    if (analysisKind !== kind) selectAnalysisMode(kind);
    else updateAnalysisControls();
    $("#analysis-topic").focus();
  };
}

function researchTrace(label, path, matches) {
  const trace = el("div", "hint"), button = el("button", "mini", label);
  trace.setAttribute("aria-live", "polite");
  button.onclick = async () => {
    button.disabled = true;
    trace.textContent = "正在反查…";
    try {
      const { results } = await researchRequest(path);
      trace.replaceChildren(...results.map(entry => {
        const destination = el("button", "mini", [entry.title, entry.section, entry.text].filter(Boolean).join(" · "));
        destination.onclick = async () => {
          await loadAnalysisResult(entry.result_id);
          const target = [...$("#analysis-research-links").children].find(item =>
            item.dataset.section === entry.section && item.dataset.text === entry.text && matches(item.dataset));
          if (target) {
            $("#analysis-research").open = target.open = true;
            target.firstElementChild.focus();
          }
        };
        const item = el("p");
        item.append(destination);
        return item;
      }));
      if (!results.length) trace.textContent = "没有已保存的引用。";
    } catch (error) {
      trace.textContent = error.message;
    } finally {
      button.disabled = false;
    }
  };
  return [button, trace];
}

function renderResearchLinks(links) {
  const panel = $("#analysis-research"), container = $("#analysis-research-links");
  panel.open = false;
  panel.hidden = !links?.length;
  container.replaceChildren();
  if (panel.hidden) return;
  for (const link of links) {
    const section = el("details");
    section.append(el("summary", "", [link.section, link.text].filter(Boolean).join(" · ")));
    if (link.method) section.append(el("p", "hint", "方法规则"));
    for (const evidence of link.evidence || []) {
      const row = el("div", "field");
      const relation = { supports: "支持", limits: "适用限制", refutes: "反驳" }[evidence.relation] || evidence.relation;
      const attribution = { explicit: "本人表达", inferred: "研究归纳", unknown: "归属待确认" }[evidence.attribution] || evidence.attribution;
      if (evidence.claim) row.append(el("p", "", "观点 · " + evidence.claim));
      row.append(el("p", "hint", [relation, evidence.person_name, attribution, evidence.source?.title, evidence.source?.key,
        evidence.source_version && "整理版本 " + evidence.source_version, evidence.location, evidence.source_status,
      ].filter(Boolean).join(" · ")));
      if (evidence.extracts?.length) {
        for (const extract of evidence.extracts) {
          row.append(el("p", "hint", ["整理稿第 " + extract.id + " 段", extract.location].filter(Boolean).join(" · ")),
            el("blockquote", "", extract.text));
        }
      } else {
        row.append(el("blockquote", "", evidence.quote || evidence.basis || ""));
      }
      if (evidence.reason) row.append(el("p", "hint", evidence.reason));
      const source = researchSourceLink(evidence.source?.source_url || evidence.source?.url);
      if (source) row.append(source);
      if (evidence.cleanup_id) row.append(cleanupDisclosure(evidence.cleanup_id));
      if (evidence.claim_id) row.append(...researchTrace("查看引用此观点的成果", "/claims/" + encodeURIComponent(evidence.claim_id),
        data => data.claims.split(" ").includes(evidence.claim_id)));
      row.append(...researchTrace("反查引用此证据的成果", "/evidence/" + encodeURIComponent(evidence.id),
        data => data.evidence.split(" ").includes(evidence.id)));
      section.append(row);
    }
    section.dataset.section = link.section;
    section.dataset.text = link.text;
    section.dataset.claims = (link.claim_ids || []).join(" ");
    section.dataset.evidence = (link.evidence || []).map(item => item.id).join(" ");
    container.append(section);
  }
}
