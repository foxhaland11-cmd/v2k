"use strict";

function renderMethodGraph(root, graph, { onReference } = {}) {
  const make = (tag, value) => {
    const element = document.createElement(tag);
    element.textContent = value || "";
    return element;
  };
  const button = (label, action) => {
    const element = make("button", label);
    element.type = "button";
    element.onclick = action;
    return element;
  };
  const labels = {domain: "领域", topic: "主题", method: "方法"};
  const nodes = new Map(graph.nodes.map(node => [node.id, node]));
  const neighbors = new Map([...nodes.keys()].map(id => [id, new Set()]));
  const edges = graph.edges.filter(edge => nodes.has(edge.source) && nodes.has(edge.target));
  for (const {source, target} of edges) {
    neighbors.get(source).add(target);
    neighbors.get(target).add(source);
  }
  const connected = (node, kind) => [...neighbors.get(node.id)]
    .map(id => nodes.get(id)).filter(neighbor => neighbor.kind === kind);
  const domains = [...nodes.values()].filter(node => node.kind === "domain");

  root.classList.add("method-sky");
  const tools = make("div");
  tools.className = "method-sky-tools";
  const search = make("input");
  search.type = "search";
  search.placeholder = "搜索领域、主题或方法";
  search.setAttribute("aria-label", search.placeholder);
  const matches = make("select");
  matches.setAttribute("aria-label", "搜索结果");
  const locate = button("在图中定位", () => {
    const node = nodes.get(matches.value);
    if (node) select(node, true);
  });
  const reset = button("显示全图", () => {
    selected = null;
    search.value = "";
    updateSearch();
    paint();
    inspect.replaceChildren();
    inspectJump.hidden = true;
    viewport.scrollTo(0, 0);
    search.focus();
  });
  const inspectJump = button("跳到节点详情", () => inspect.firstElementChild?.focus());
  inspectJump.hidden = true;
  tools.append(search, matches, locate, reset, inspectJump);
  const viewport = make("div");
  viewport.className = "method-sky-viewport";
  viewport.tabIndex = 0;
  viewport.setAttribute("role", "region");
  viewport.setAttribute("aria-label", "方法论星空图，可滚动查看");
  const plot = make("div");
  plot.className = "method-sky-plot";
  viewport.append(plot);
  const inspect = make("section");
  inspect.className = "method-sky-inspect";
  inspect.setAttribute("aria-label", "星图选中的节点");
  const legend = make("p", "领域 · 主题 · 方法");
  legend.className = "method-sky-legend";
  legend.replaceChildren(...Object.entries(labels).map(([kind, label]) => {
    const key = make("span", label);
    key.className = kind;
    return key;
  }));
  const help = make("p");
  help.className = "method-sky-legend";
  root.replaceChildren(tools, legend, help, viewport, inspect);

  let selected = null;
  let plotted = new Map();
  function updateSearch() {
    const query = search.value.trim().toLocaleLowerCase();
    const found = [...nodes.values()].filter(node => node.label.toLocaleLowerCase().includes(query));
    matches.replaceChildren(...found.map(node => {
      const option = make("option", labels[node.kind] + " · " + node.label);
      option.value = node.id;
      return option;
    }));
    if (!found.length) matches.append(make("option", "没有匹配节点"));
    locate.hidden = matches.hidden = !query;
    locate.disabled = matches.disabled = !found.length;
  }

  function select(node, focus) {
    selected = node.id;
    paint();
    const heading = make("h4", labels[node.kind] + " · " + node.label);
    heading.tabIndex = -1;
    inspect.replaceChildren(heading);
    inspectJump.hidden = false;
    const related = [...neighbors.get(node.id)].map(id => nodes.get(id));
    if (node.kind === "method") {
      const areas = new Set(related.flatMap(topic => connected(topic, "domain")));
      for (const area of areas) if (!related.includes(area)) related.push(area);
    }
    const refs = node.refs || (node.kind === "topic" ? [{topic_id: node.id}] : []);
    if (refs.length && onReference) {
      const grouped = new Map();
      for (const ref of refs) {
        if (!grouped.has(ref.topic_id)) grouped.set(ref.topic_id, []);
        grouped.get(ref.topic_id).push(ref);
      }
      const sources = make("details");
      sources.className = "method-sky-sources";
      sources.open = true;
      sources.append(make("summary", node.kind === "method" ? "关联主题与出处（" + grouped.size + "）" : "主题详情"));
      const rows = make("ul");
      for (const [topicId, topicRefs] of grouped) {
        const row = make("li");
        const label = nodes.get(topicId)?.label || topicId;
        const name = make("strong", label);
        row.append(name);
        for (const ref of topicRefs) {
          const title = ref.method_index == null ? "查看主题" : "查看方法与出处";
          const action = button(topicRefs.length > 1 ? title + " " + (ref.method_index + 1) : title,
            () => onReference(ref, { openEvidence: ref.method_index != null }));
          action.setAttribute("aria-label", action.textContent + " · " + label);
          row.append(action);
        }
        rows.append(row);
      }
      sources.append(rows);
      inspect.append(sources);
    }
    if (related.length) {
      const connections = make("details");
      connections.open = node.kind !== "method" && related.length <= 5;
      connections.append(make("summary", "图中关联节点（" + related.length + "）"));
      const rows = make("ul");
      for (const neighbor of related) {
        const row = make("li");
        row.append(button(labels[neighbor.kind] + " · " + neighbor.label, () => select(neighbor, true)));
        rows.append(row);
      }
      connections.append(rows);
      inspect.append(connections);
    }
    const target = plotted.get(node.id);
    if (focus && target) {
      target.focus({ preventScroll: true });
      target.scrollIntoView({ block: "nearest", inline: "nearest" });
    }
  }

  function paint() {
    const current = nodes.get(selected);
    const visible = new Set(nodes.values());
    if (current) {
      visible.clear();
      visible.add(current);
      for (const id of neighbors.get(current.id)) visible.add(nodes.get(id));
      for (const node of [...visible]) {
        if (node.kind === "topic") for (const area of connected(node, "domain")) visible.add(area);
      }
    }
    const columns = [
      domains.filter(node => visible.has(node)),
      [...new Set(domains.flatMap(domain => connected(domain, "topic"))
        .concat([...visible].filter(node => node.kind === "topic")))].filter(node => visible.has(node)),
      [...visible].filter(node => node.kind === "method"),
    ];
    reset.hidden = !current;
    help.textContent = current ? labels[current.kind] + " · " + current.label
      : "全图 · " + columns.map((column, index) => column.length + " " + Object.values(labels)[index]).join(" · ");
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    svg.setAttribute("aria-hidden", "true");
    const points = new Map();
    plotted = new Map();
    plot.replaceChildren(svg);
    plot.classList.toggle("method-sky-detailed", Boolean(current));
    const compact = viewport.clientWidth < 650;
    function place(node, x, y) {
      points.set(node.id, [x, y]);
      const star = button("", () => select(node, true));
      star.append(make("span", node.label));
      star.className = "method-sky-star " + node.kind;
      star.style.left = x + "%";
      star.style.top = y + "px";
      star.setAttribute("aria-pressed", String(node.id === selected));
      star.title = labels[node.kind] + " · " + node.label;
      if (!current) {
        const hint = () => { help.textContent = star.title; };
        star.onfocus = hint;
        star.onpointerenter = hint;
      }
      plot.append(star);
      plotted.set(node.id, star);
    }
    let height = 128;
    if (current) {
      const width = compact ? 1 : columns.length;
      let offset = 6;
      columns.forEach((column, index) => {
        column.forEach((node, row) => place(node, (index % width + .5) * 100 / width, offset + 37 + row * 74));
        if (compact) offset += column.length * 74;
      });
      height = Math.max(height, (compact ? visible.size : Math.max(...columns.map(column => column.length))) * 74 + 12);
    } else {
      const clusters = new Map(domains.map(domain => [domain, [domain]]));
      const assigned = new Map();
      for (const topic of columns[1]) {
        const domain = connected(topic, "domain")[0];
        assigned.set(topic, domain);
        if (!clusters.has(domain)) clusters.set(domain, []);
        clusters.get(domain).push(topic);
      }
      for (const method of columns[2]) {
        const domain = assigned.get(connected(method, "topic")[0]);
        if (!clusters.has(domain)) clusters.set(domain, []);
        clusters.get(domain).push(method);
      }
      const groups = [...clusters.values()];
      const across = Math.min(compact ? (viewport.clientWidth < 300 ? 1 : 2) : Math.min(5, Math.floor(viewport.clientWidth / 160)),
        Math.max(1, groups.length));
      const rowCount = Math.ceil(groups.length / across);
      const minimumBand = compact ? 98 : Math.min(238, Math.max(170, (window.innerHeight - 390) / Math.max(2, rowCount)));
      let top = 4;
      for (let start = 0; start < groups.length; start += across) {
        const row = groups.slice(start, start + across);
        const band = Math.max(minimumBand, 58 + Math.max(...row.map(group =>
          Math.ceil(group.filter(node => node.kind !== "domain").length / 5))) * 26);
        row.forEach((group, column) => {
          const items = group.filter(node => node.kind !== "domain");
          group.filter(node => node.kind === "domain").forEach(node => place(node, (column + .5) * 100 / across, top + 26));
          items.forEach((node, index) => {
            const count = Math.min(5, items.length - Math.floor(index / 5) * 5);
            const x = (column + .05 + (index % 5 + .5) * .9 / count) * 100 / across;
            const tracks = Math.ceil(items.length / 5);
            const gap = (band - 58) / tracks;
            const y = top + 52 + (Math.floor(index / 5) + .5) * gap;
            place(node, x, y);
          });
        });
        top += band;
      }
      height = Math.max(height, top + 4);
    }
    plot.classList.toggle("method-sky-narrow", compact);
    plot.style.height = height + "px";
    for (const edge of edges) {
      const start = points.get(edge.source);
      const end = points.get(edge.target);
      if (!start || !end) continue;
      const line = document.createElementNS(svg.namespaceURI, "line");
      line.setAttribute("x1", start[0] + "%");
      line.setAttribute("y1", start[1]);
      line.setAttribute("x2", end[0] + "%");
      line.setAttribute("y2", end[1]);
      svg.append(line);
    }
  }

  search.oninput = updateSearch;
  search.onkeydown = event => {
    if (event.key === "Enter") locate.click();
  };
  updateSearch();
  paint();
  let lastWidth = viewport.clientWidth;
  const resize = new ResizeObserver(() => {
    const width = viewport.clientWidth;
    if (!width || width === lastWidth) return;
    lastWidth = width;
    const active = document.activeElement;
    const focused = [...plotted].find(([, star]) => star === active)?.[0];
    paint();
    if (focused) plotted.get(focused)?.focus({ preventScroll: true });
  });
  resize.observe(viewport);
  if (!nodes.size) inspect.append(make("p", "暂无可绘制的节点。"));
}
