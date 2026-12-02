"""Package a saved method graph and its citations as a self-contained document."""
import json
from pathlib import Path


TITLE = "方法论星空图"
_STATIC = Path(__file__).with_name("static")
_READER = """
const data = JSON.parse(document.getElementById("graph-data").textContent);
document.title = data.title + " · " + document.title;
document.getElementById("result-title").textContent = data.title;
const topics = new Map(data.topics.map(row => [row.id, {
  ...row, download_available: false,
  evidence: new Map(row.evidence.map(item => [item.id, item])),
}]));
const sources = new Map(data.sources.map(([key, rows]) =>
  [key, new Map(rows.map(row => [row.ordinal, row]))]));
async function requestTopics(path) {
  if (path === "/result/graph") return data.graph;
  const parts = path.split("/").slice(3).map(decodeURIComponent);
  const topic = topics.get(parts[0]);
  if (!topic) throw new Error("找不到这个主题");
  if (parts.length === 1) return topic;
  const item = parts[1] === "evidence" && topic.evidence.get(parts[2]);
  if (!item) throw new Error("找不到这条出处");
  const paragraphs = sources.get(item.source);
  const context = [];
  for (let ordinal = item.ordinal - 2; ordinal <= item.ordinal + 2; ordinal++) {
    const paragraph = paragraphs?.get(ordinal);
    if (paragraph) context.push(paragraph);
  }
  return {...item, context};
}
renderTopicResults(document.getElementById("result"), {
  kind: "methodology", graph_available: true, graph_download_available: false,
  topics: data.topics, timelines: [],
}, "/result", requestTopics);
"""


def _payload(db, result_id, graph):
    topics = {tid: dict(id=tid, title=title, summary=summary, methods=json.loads(methods),
                        rejected=rejected, review_over_budget=over_budget, evidence=[])
              for tid, title, summary, methods, rejected, over_budget in db.execute("""
        SELECT theme,title,summary,methods,rejected,review_over_budget
        FROM topic_sections WHERE result_id=? ORDER BY ordinal
    """, (result_id,))}
    for tid, evidence, ordinal, title in db.execute("""
        SELECT q.theme,q.evidence,p.ordinal,s.title FROM topic_quotes q
        JOIN topic_paragraphs p USING(result_id,source,idx) JOIN topic_sources s USING(result_id,source)
        WHERE q.result_id=? ORDER BY q.theme,q.ref
    """, (result_id,)):
        topics[tid]["evidence"].append(dict(json.loads(evidence), ordinal=ordinal, title=title))
    sources = {}
    for key, idx, ordinal, timestamp, text in db.execute("""
        WITH cited AS (
            SELECT DISTINCT p.result_id,p.source,p.ordinal
            FROM topic_quotes q JOIN topic_paragraphs p USING(result_id,source,idx) WHERE q.result_id=?
        )
        SELECT DISTINCT p.source,p.idx,p.ordinal,p.stamp,p.text FROM cited c JOIN topic_paragraphs p
        ON p.result_id=c.result_id AND p.source=c.source AND p.ordinal BETWEEN c.ordinal-2 AND c.ordinal+2
        ORDER BY p.source,p.ordinal
    """, (result_id,)):
        sources.setdefault(key, []).append(dict(index=idx, ordinal=ordinal, timestamp=timestamp, text=text))
    title, = db.execute("SELECT json_extract(metadata,'$.title') FROM results WHERE id=?", (result_id,)).fetchone()
    return dict(title=title, graph=graph, topics=list(topics.values()), sources=list(sources.items()))


def document(db, result_id, graph):
    data = json.dumps(_payload(db, result_id, graph), ensure_ascii=False, separators=(",", ":"))
    # Prevent HTML's raw-text parser from interpreting a saved paragraph as markup.
    data = data.replace("<", "\\u003c")
    css = (_STATIC / "analysis_topics.css").read_text(encoding="utf-8")
    renderer = (_STATIC / "analysis_graph.js").read_text(encoding="utf-8")
    topics = (_STATIC / "analysis_topics.js").read_text(encoding="utf-8")
    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<title>{TITLE}</title><style>
body {{ max-width: 90rem; margin: auto; padding: clamp(.5rem, 2vw, 1rem); font: 1rem/1.6 system-ui, sans-serif; }}
#result-title {{ margin: .3em 0 .65em; font-size: clamp(1.3rem, 3vw, 2rem); line-height: 1.3; overflow-wrap: anywhere; }}
#result p {{ white-space: pre-wrap; overflow-wrap: anywhere; }}
{css}</style></head><body><main>
<h1 id="result-title">{TITLE}</h1><div id="result"></div>
</main><script type="application/json" id="graph-data">{data}</script>
<script>{renderer}
{topics}
{_READER}</script></body></html>
"""
