/* 液体火箭发动机试验知识问答助手 —— 前端交互
   四视图共用一套 fetch 与状态；问答走 POST SSE（EventSource 只支持 GET，所以手写流解析）。 */

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

const state = {
  health: null,
  docs: [],
  wiki: [],
  currentWiki: null,
  graphTouched: false,
  history: [],
  sending: false,
  controller: null,
  pollTimer: null,
  citations: [],
};

/* ---------------------------------------------------------------- 工具 */

function esc(s) {
  return String(s ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function toast(msg, ms = 2600) {
  const el = $("#toast");
  el.textContent = msg;
  el.hidden = false;
  clearTimeout(el._t);
  el._t = setTimeout(() => (el.hidden = true), ms);
}

async function api(path, opts = {}) {
  const resp = await fetch(path, opts);
  const type = resp.headers.get("content-type") || "";
  const data = type.includes("application/json") ? await resp.json() : await resp.text();
  if (!resp.ok) {
    const detail = data && data.detail ? data.detail : data;
    throw new Error(typeof detail === "string" ? detail : JSON.stringify(detail));
  }
  return data;
}

/* 极简 Markdown：标题、列表、粗体、行内代码、代码块、引用、表格、[n] 引用角标 */
function md(src) {
  const lines = esc(src || "").split("\n");
  let html = "";
  let inCode = false;
  let list = null; // "ul" | "ol"
  const inline = (t) =>
    t
      .replace(/`([^`]+)`/g, (_, c) => `<code>${c}</code>`)
      .replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>")
      .replace(/(^|[\s（(])\*([^*\n]+)\*/g, "$1<em>$2</em>")
      .replace(/\[([^\]]+)\]\(([^)]+)\)/g, '<a href="$2" target="_blank" rel="noopener">$1</a>')
      .replace(/\[(\d{1,2})\]/g, (m, n) => `<span class="cite" data-n="${n}">${n}</span>`);

  const closeList = () => {
    if (list) {
      html += `</${list}>`;
      list = null;
    }
  };

  for (const raw of lines) {
    const line = raw.replace(/\s+$/, "");
    if (/^```/.test(line)) {
      if (inCode) {
        html += "</code></pre>";
        inCode = false;
      } else {
        closeList();
        html += "<pre><code>";
        inCode = true;
      }
      continue;
    }
    if (inCode) {
      html += raw + "\n";
      continue;
    }
    if (!line.trim()) {
      closeList();
      continue;
    }
    const h = line.match(/^(#{1,6})\s+(.*)$/);
    if (h) {
      closeList();
      const lv = Math.min(h[1].length + 1, 4);
      html += `<h${lv}>${inline(h[2])}</h${lv}>`;
      continue;
    }
    if (/^(-{3,}|\*{3,})$/.test(line.trim())) {
      closeList();
      html += "<hr />";
      continue;
    }
    if (/^>\s?/.test(line)) {
      closeList();
      html += `<blockquote>${inline(line.replace(/^>\s?/, ""))}</blockquote>`;
      continue;
    }
    const ul = line.match(/^\s*[-*•]\s+(.*)$/);
    const ol = line.match(/^\s*\d+[.)]\s+(.*)$/);
    if (ul || ol) {
      const want = ul ? "ul" : "ol";
      if (list !== want) {
        closeList();
        html += `<${want}>`;
        list = want;
      }
      html += `<li>${inline((ul || ol)[1])}</li>`;
      continue;
    }
    if (/^\|.*\|$/.test(line.trim())) {
      closeList();
      const cells = line.trim().replace(/^\||\|$/g, "").split("|").map((c) => c.trim());
      if (cells.every((c) => /^:?-{2,}:?$/.test(c))) continue;
      html += `<table><tr>${cells.map((c) => `<td>${inline(c)}</td>`).join("")}</tr></table>`;
      continue;
    }
    closeList();
    html += `<p>${inline(line)}</p>`;
  }
  if (inCode) html += "</code></pre>";
  closeList();
  return html;
}

/* ---------------------------------------------------------------- 顶部状态灯 */

const LIGHT_KEYS = ["llm", "embedding", "rerank", "mineru", "lightrag"];

function paintLights(h) {
  const map = {
    llm: h.models?.llm,
    embedding: h.models?.embedding,
    rerank: h.models?.rerank,
    mineru: h.services?.mineru,
    lightrag: h.services?.lightrag,
  };
  for (const key of LIGHT_KEYS) {
    const el = $(`.light[data-key="${key}"]`);
    if (!el) continue;
    const info = map[key] || {};
    el.classList.remove("ok", "bad", "unknown");
    el.classList.add(info.ok ? "ok" : "bad");
    const err = info.error || (info.ok ? `${info.model || info.url || ""}` : "不可用");
    el.title = `${key}：${err}`;
  }

  const mineru = h.services?.mineru || {};
  const badge = $("#parseBadge");
  badge.className = "badge " + (mineru.ok ? "ok" : "bad");
  badge.textContent = mineru.ok
    ? `解析：${mineru.tier || "?"} · CPU${mineru.version ? " · " + mineru.version : ""}`
    : "解析：未启动";

  const graph = $("#graphBadge");
  graph.className = "badge " + (h.services?.lightrag?.ok ? "ok" : "bad");
  graph.textContent = h.services?.lightrag?.ok ? "图谱：已连接" : "图谱：未启动";

  const drop = $("#dropzone");
  if (drop) drop.classList.toggle("disabled", !mineru.ok);

  const graphRadio = $('input[name="mode"][value="graph"]');
  if (graphRadio) {
    graphRadio.disabled = !h.services?.lightrag?.ok;
    if (graphRadio.disabled && graphRadio.checked) {
      $('input[name="mode"][value="vector"]').checked = true;
    }
  }
  const wikiRadio = $('input[name="mode"][value="wiki"]');
  if (wikiRadio) {
    wikiRadio.disabled = false;
    wikiRadio.title = h.wiki_pages ? "" : "当前没有 Wiki 页面，入库完成后即可检索";
  }

  const modelsOk = ["llm", "embedding", "rerank"].every((k) => map[k]?.ok);
  $("#sendBtn").disabled = !modelsOk;
  $("#sendBtn").title = modelsOk ? "" : "有大模型/嵌入/重排未连通，见顶部状态灯";
}

async function refreshHealth() {
  try {
    state.health = await api("/api/system/health");
    paintLights(state.health);
  } catch (e) {
    for (const key of LIGHT_KEYS) {
      const el = $(`.light[data-key="${key}"]`);
      if (el) el.className = "light bad";
    }
  }
}

/* ---------------------------------------------------------------- 视图切换 */

function switchView(name) {
  $$(".tab").forEach((t) => t.classList.toggle("active", t.dataset.view === name));
  $$(".view").forEach((v) => v.classList.toggle("active", v.id === `view-${name}`));
  if (name === "library") loadDocs();
  if (name === "wiki") loadWiki();
  if (name === "graph") loadGraphLabels();
}

/* 深链：#/wiki/<slug> 直接打开某个词条，前端的引用链接靠它落地 */
function handleHash() {
  const hash = location.hash || "";
  const wiki = hash.match(/^#\/wiki\/(.+)$/);
  if (wiki) {
    switchView("wiki");
    loadWiki().then(() => openWiki(decodeURIComponent(wiki[1])));
    return;
  }
  const view = hash.match(/^#\/(chat|library|graph|wiki)$/);
  if (view) switchView(view[1]);
}

/* ---------------------------------------------------------------- 问答 */

function addMessage(role, text) {
  const wrap = document.createElement("div");
  wrap.className = `msg ${role}`;
  wrap.innerHTML = `<div class="who">${role === "user" ? "我" : "知识库助手"}</div>
    <div class="bubble"></div><div class="meta"></div>`;
  $(".bubble", wrap).innerHTML = role === "user" ? `<p>${esc(text)}</p>` : md(text);
  $("#messages").appendChild(wrap);
  scrollBottom();
  return wrap;
}

function scrollBottom() {
  const box = $("#messages");
  box.scrollTop = box.scrollHeight;
}

function traceClear() {
  $("#traceBody").innerHTML = "";
}

function traceStep(kind, title, detail = "", list = []) {
  const el = document.createElement("div");
  el.className = `trace-step ${kind}`;
  el.innerHTML = `<div class="t">${esc(title)}</div>${detail ? `<div class="d">${detail}</div>` : ""}` +
    (list.length ? `<ul>${list.map((x) => `<li>${x}</li>`).join("")}</ul>` : "");
  $("#traceBody").appendChild(el);
  $("#traceBody").scrollTop = $("#traceBody").scrollHeight;
  return el;
}

function currentMode() {
  const checked = $('input[name="mode"]:checked');
  return checked ? checked.value : "vector";
}

async function ask(question) {
  if (state.sending) return;
  question = (question || "").trim();
  if (!question) return;

  state.sending = true;
  $("#sendBtn").disabled = true;
  $("#stopBtn").hidden = false;
  $("#question").value = "";
  autoGrow($("#question"));

  addMessage("user", question);
  const box = addMessage("assistant", "");
  const bubble = $(".bubble", box);
  const meta = $(".meta", box);

  traceClear();
  state.citations = [];
  let answer = "";
  let lastPaint = 0;
  let raf = null;

  const paint = () => {
    bubble.innerHTML = md(answer) || '<span class="muted">正在检索…</span>';
    scrollBottom();
  };

  const ctrl = new AbortController();
  state.controller = ctrl;

  try {
    const resp = await fetch("/api/chat", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        question,
        mode: currentMode(),
        history: state.history.slice(-12),
        doc_filter: [],
      }),
      signal: ctrl.signal,
    });
    if (!resp.ok) {
      const err = await resp.json().catch(() => ({}));
      throw new Error(err.detail || `HTTP ${resp.status}`);
    }

    const reader = resp.body.getReader();
    const decoder = new TextDecoder();
    let buf = "";
    let stopped = false;

    while (!stopped) {
      const { done, value } = await reader.read();
      if (done) break;
      buf += decoder.decode(value, { stream: true });
      let idx;
      while ((idx = buf.indexOf("\n\n")) >= 0) {
        const block = buf.slice(0, idx).trim();
        buf = buf.slice(idx + 2);
        if (!block) continue;
        const lines = block.split("\n");
        const evLine = lines.find((l) => l.startsWith("event:"));
        const dataLine = lines.find((l) => l.startsWith("data:"));
        if (!evLine) continue;
        const ev = evLine.slice(6).trim();
        let data = {};
        try {
          data = dataLine ? JSON.parse(dataLine.slice(5).trim()) : {};
        } catch {
          data = {};
        }
        handleEvent(ev, data);
      }
    }

    function handleEvent(ev, data) {
      if (ev === "route") {
        traceStep("ok", "路由", `检索方式 <code>${esc(data.mode)}</code> · 召回上限 <code>${data.top_k}</code>` +
          (data.search_query && data.search_query !== data.question ? `<br/>补全后的问题：${esc(data.search_query)}` : ""));
      } else if (ev === "guard") {
        const ok = !data.missing || !data.missing.length;
        traceStep(ok ? "ok" : "bad", "编号校验",
          ok ? `问句提到 ${data.doc_nos.join("、")}，在库中` : `库里没有 ${data.missing.join("、")}`);
      } else if (ev === "retrieval") {
        const list = (data.preview || []).map(
          (p) => `${esc(p.doc_no)} ${p.page ? "p" + p.page : ""}｜${esc(p.title)}`
        );
        traceStep("ok", "召回完成", `命中 <code>${data.hits}</code> 条，用时 <code>${data.cost_ms} ms</code>`, list);
        if (data.triples && data.triples.length) {
          traceStep("ok", "图谱三元组", "",
            data.triples.slice(0, 6).map((t) => `${esc(t.head)} —${esc(t.relation)}→ ${esc(t.tail)}`));
        }
      } else if (ev === "rerank") {
        const note = data.degraded ? "重排不可用，已按召回顺序兜底" : `最高分 <code>${data.top_score}</code>，滤掉 <code>${data.dropped}</code> 条`;
        traceStep(data.out ? "ok" : "warn", "重排完成", `进 <code>${data.in}</code> → 出 <code>${data.out}</code> · ${note}`);
      } else if (ev === "reject") {
        answer = data.message || "知识库中没有找到相关内容。";
        paint();
        traceStep("warn", "未找到依据", `<code>${esc(data.code)}</code>`);
      } else if (ev === "delta") {
        answer += data.text || "";
        const now = performance.now();
        if (now - lastPaint > 70) {
          lastPaint = now;
          if (raf) cancelAnimationFrame(raf);
          raf = requestAnimationFrame(paint);
        }
      } else if (ev === "done") {
        state.citations = data.citations || [];
        paint();
        const secs = (data.cost_ms / 1000).toFixed(1);
        meta.innerHTML = `<span>用时 ${secs} s</span><span>${data.grounded ? "有出处" : "无出处"}</span>` +
          (state.citations.length ? `<span>${state.citations.length} 条引用</span>` : "");
        if (data.grounded === false && !answer) {
          answer = "知识库中没有找到能支撑回答的内容。";
          paint();
        }
        if (state.citations.length) {
          traceStep("ok", "引用", "", state.citations.map(
            (c) => `[${c.n}] ${esc(c.label)} <code>${esc(c.chunk_id)}</code>` +
              (c.page_url ? ` <a href="${esc(c.page_url)}">打开页面</a>` : "")
          ));
        }
        state.history.push({ role: "user", content: question });
        state.history.push({ role: "assistant", content: answer.slice(0, 1200) });
      } else if (ev === "error") {
        traceStep("bad", "出错", esc(data.message || data.code));
        if (!answer) {
          answer = `出错：${data.message || data.code}`;
          paint();
        }
      }
    }
  } catch (e) {
    if (e.name === "AbortError") {
      answer += "\n\n（已中断）";
      paint();
    } else {
      answer = `出错：${e.message}`;
      bubble.innerHTML = md(answer);
      traceStep("bad", "请求失败", esc(e.message));
    }
  } finally {
    state.sending = false;
    state.controller = null;
    $("#stopBtn").hidden = true;
    $("#sendBtn").disabled = false;
  }
}

function autoGrow(el) {
  el.style.height = "auto";
  el.style.height = Math.min(el.scrollHeight, 160) + "px";
}

function hideWikiCitation() {
  const pop = $("#wikiCitePopover");
  if (pop) pop.hidden = true;
}

function showWikiCitation(cite, citation) {
  let pop = $("#wikiCitePopover");
  if (!pop) {
    pop = document.createElement("div");
    pop.id = "wikiCitePopover";
    pop.className = "wiki-cite-popover";
    document.body.appendChild(pop);
  }
  const place = [citation.doc_no, citation.page ? `第 ${citation.page} 页` : ""]
    .filter(Boolean)
    .join(" · ");
  pop.innerHTML = `
    <div class="wiki-cite-head">
      <span>引用 [${citation.n}]</span>
      <button type="button" class="ghost small" data-close-wiki-cite>关闭</button>
    </div>
    <div class="wiki-cite-meta">${esc(place || "Wiki 来源")} · <code>${esc(citation.chunk_id)}</code></div>
    <div class="wiki-cite-text">${esc(citation.snippet || "未找到原文摘录")}</div>`;
  pop.hidden = false;

  requestAnimationFrame(() => {
    const pad = 16;
    const gap = 8;
    const rect = cite.getBoundingClientRect();
    const left = Math.min(
      Math.max(pad, rect.left),
      Math.max(pad, window.innerWidth - pop.offsetWidth - pad)
    );
    let top = rect.bottom + gap;
    if (top + pop.offsetHeight > window.innerHeight - pad) {
      top = Math.max(pad, rect.top - pop.offsetHeight - gap);
    }
    pop.style.left = `${left}px`;
    pop.style.top = `${top}px`;
  });
}

/* 引用角标点击：问答显示检索条目，Wiki 显示真实原文片段 */
document.addEventListener("click", (e) => {
  if (e.target.closest("[data-close-wiki-cite]")) {
    hideWikiCitation();
    return;
  }
  const cite = e.target.closest(".cite");
  if (!cite) {
    if (!e.target.closest("#wikiCitePopover")) hideWikiCitation();
    return;
  }
  const n = cite.dataset.n;
  if (cite.closest("#wikiBody")) {
    const citation = state.currentWiki?.citations?.find((x) => String(x.n) === String(n));
    if (!citation) {
      toast(`未找到引用 [${n}] 的来源`);
      return;
    }
    showWikiCitation(cite, citation);
    return;
  }
  hideWikiCitation();
  const c = state.citations.find((x) => String(x.n) === String(n));
  if (!c) return;
  const panel = $("#tracePanel");
  panel.classList.remove("collapsed");
  const el = document.createElement("div");
  el.className = "trace-step ok";
  el.innerHTML = `<div class="t">引用 [${c.n}] ${esc(c.label)}</div>
    <div class="d">${esc(c.snippet || "")}</div>
    <div class="d"><code>${esc(c.chunk_id)}</code></div>`;
  $("#traceBody").appendChild(el);
  el.scrollIntoView({ behavior: "smooth", block: "nearest" });
});

/* ---------------------------------------------------------------- 资料库 */

async function loadDocs() {
  try {
    const data = await api("/api/documents?size=100");
    state.docs = data.items || [];
    renderDocs();
    schedulePoll();
  } catch (e) {
    toast(`读取文档列表失败：${e.message}`);
  }
}

function renderDocs() {
  const tbody = $("#docsTable tbody");
  if (!state.docs.length) {
    tbody.innerHTML = `<tr><td colspan="8" class="muted">还没有文档。先上传一份试验报告试试。</td></tr>`;
    return;
  }
  tbody.innerHTML = state.docs
    .map((d) => {
      const running = d.status !== "ready" && d.status !== "failed" && d.progress < 100;
      const progressCell =
        d.status === "ready"
          ? `<span class="pill ok">完成</span>`
          : d.status === "failed"
          ? `<span class="pill bad">失败</span><div class="muted" style="font-size:11px">${esc(trim(d.error || "见日志", 40))}</div>`
          : `<div class="bar"><i style="width:${d.progress || 0}%"></i></div>
             <div class="muted" style="font-size:11px">${esc(d.message || statusText(d.status))}</div>`;
      const graphPill = d.graph_status === "processed" ? "ok" : d.graph_status === "failed" ? "bad" : "warn";
      const idx = `<span class="pill ${d.status === "ready" ? "ok" : d.status === "failed" ? "bad" : "warn"}">向量 ${d.status === "ready" ? "✓" : "…"}</span>
        <span class="pill ${graphPill}">图谱 ${d.graph_status === "processed" ? "✓" : d.graph_status === "failed" ? "✕" : "…"}</span>`;
      return `<tr data-doc="${d.doc_id}">
        <td class="mono">${esc(d.doc_no || d.doc_id)}</td>
        <td title="${esc(d.file_name)}">${esc(trim(d.file_name, 34))}</td>
        <td>${d.page_count ?? "-"}</td>
        <td>${d.chunk_count ?? "-"}</td>
        <td>${idx}</td>
        <td style="min-width:150px">${progressCell}</td>
        <td class="muted" style="font-size:12px">${esc((d.updated_at || "").replace("T", " ").slice(0, 16))}</td>
        <td>
          <div class="row-actions">
            ${d.status === "failed" ? `<button class="ghost" data-act="retry">重试</button>` : ""}
            ${d.status === "ready" && d.graph_status !== "processed" ? `<button class="ghost" data-act="regraph">补建图谱</button>` : ""}
            <button class="ghost" data-act="delete">删除</button>
          </div>
        </td>
      </tr>`;
    })
    .join("");
}

function trim(s, n) {
  s = s || "";
  return s.length > n ? s.slice(0, n - 1) + "…" : s;
}

function statusText(s) {
  return { uploaded: "已上传", parsing: "解析中", chunking: "切块中", indexing: "建索引", ready: "就绪", failed: "失败" }[s] || s;
}

function schedulePoll() {
  const running = state.docs.some((d) => d.progress > 0 && d.progress < 100 && d.status !== "failed");
  clearTimeout(state.pollTimer);
  if (running) state.pollTimer = setTimeout(loadDocs, 2500);
}

async function uploadFiles(files) {
  if (!files || !files.length) return;
  const fd = new FormData();
  for (const f of files) fd.append("files", f);
  fd.append("build_graph", $("#buildGraph").checked ? "true" : "false");
  try {
    toast(`正在上传 ${files.length} 个文件…`);
    const data = await api("/api/ingest/upload", { method: "POST", body: fd });
    const dup = (data.results || []).filter((r) => r.status === "duplicated");
    if (dup.length) toast(`有 ${dup.length} 份文档已在库中，未重复入库`);
    if (data.graph_skipped === "lightrag_unavailable") {
      toast("图谱服务未启动，本次只建向量与 Wiki 索引，稍后可在列表里补建");
    }
    loadDocs();
  } catch (e) {
    toast(`上传失败：${e.message}`, 4200);
  }
}

async function docAction(docId, act, btn) {
  try {
    if (act === "delete") {
      if (!confirm("删除这份文档？三路索引与原始文件都会一起删掉。")) return;
      btn.disabled = true;
      const r = await api(`/api/documents/${docId}`, { method: "DELETE" });
      toast(`已删除：${r.vector}｜${r.graph}｜${r.wiki}`);
      state.currentWiki = null;
      await Promise.all([loadDocs(), loadWiki(), refreshHealth()]);
    } else if (act === "regraph") {
      btn.disabled = true;
      btn.textContent = "已提交";
      await api(`/api/documents/${docId}/reindex?steps=graph`, { method: "POST" });
      toast("已提交建图任务，进度见图谱列");
      setTimeout(loadDocs, 3000);
    } else if (act === "retry") {
      btn.disabled = true;
      await api(`/api/documents/${docId}/retry`, { method: "POST" });
      toast("已重新排队");
      loadDocs();
    }
  } catch (e) {
    toast(`操作失败：${e.message}`, 4200);
    btn.disabled = false;
  }
}

/* ---------------------------------------------------------------- 图谱 */

async function loadGraphLabels() {
  try {
    const data = await api("/api/browse/graph/labels");
    const box = $("#graphLabels");
    const labels = (data.labels || []).slice(0, 24);
    box.innerHTML = labels.map((l) => `<button class="chip">${esc(l)}</button>`).join("");
    box.onclick = (e) => {
      const chip = e.target.closest(".chip");
      if (!chip) return;
      $("#graphQ").value = chip.textContent;
      searchGraph(chip.textContent);
    };
    // 首次进入图谱页，直接画第一个实体，别让人对着空框猜
    if (!state.graphTouched && labels.length) {
      $("#graphQ").value = labels[0];
      searchGraph(labels[0]);
    }
  } catch (e) {
    $("#graphLabels").innerHTML = `<span class="muted">${esc(e.message)}</span>`;
  }
}

async function searchGraph(q) {
  const box = $("#graphResult");
  box.innerHTML = `<p class="muted">查询中…</p>`;
  state.graphTouched = true;
  try {
    const data = await api(`/api/browse/graph?q=${encodeURIComponent(q)}`);
    if (!data.count) {
      box.innerHTML = `<p class="empty">没有找到「${esc(q)}」的关联。<br/>可能这个实体还没建出来，换个词，或先在资料库补建图谱。</p>`;
      return;
    }
    box.innerHTML = `
      <div class="graph-toolbar">
        <span class="muted">命中实体 <b class="ent">${esc(data.matched_entity)}</b>
          · <b>${data.count}</b> 条关系 · <b>${(data.nodes || []).length}</b> 个实体</span>
        <span class="grow"></span>
        <button class="ghost small" id="graphResetBtn">重新布局</button>
      </div>
      <div class="graph-canvas" id="graphCanvas"></div>
      <div class="graph-legend">
        <span><i class="dot seed"></i>当前实体</span>
        <span><i class="dot"></i>关联实体</span>
        <span><i class="line"></i>关系（箭头由头指向尾）</span>
        <span class="muted">拖动节点 · 滚轮缩放 · 拖空白平移 · 点实体继续下钻</span>
      </div>
      <div class="triples">${data.triples
        .map(
          (t) => `<div class="triple">
            <span class="h">${esc(t.head)}</span>
            <span class="r">${esc(t.relation)}</span>
            <span class="t">${esc(t.tail)}</span>
            <span class="src">${esc((t.sources || []).join(" · "))}</span>
          </div>`
        )
        .join("")}</div>`;

    if (window.renderGraph) {
      window.renderGraph($("#graphCanvas"), data, {
        seed: data.matched_entity,
        onPick: (id) => {
          $("#graphQ").value = id;
          searchGraph(id);
        },
      });
      $("#graphResetBtn").addEventListener("click", () => window.graphReset && window.graphReset());
    }
  } catch (e) {
    box.innerHTML = `<p class="empty">${esc(e.message)}</p>`;
  }
}

/* ---------------------------------------------------------------- Wiki */

function resetWiki() {
  state.currentWiki = null;
  $$(".wiki-item").forEach((el) => el.classList.remove("active"));
  $("#wikiTitle").textContent = "还没有页面";
  $("#wikiBody").innerHTML = `<p class="muted">入库完成后会自动生成 Wiki 页面。</p>`;
  $("#wikiBody").hidden = false;
  $("#wikiEditor").value = "";
  $("#wikiEditor").hidden = true;
  $("#wikiEdit").hidden = true;
  $("#wikiEdit").textContent = "编辑";
  $("#wikiSave").hidden = true;
  $("#wikiSources").innerHTML = "";
  hideWikiCitation();
}

async function loadWiki() {
  try {
    const data = await api("/api/browse/wiki/pages");
    state.wiki = data.items || [];
    const box = $("#wikiList");
    if (!state.wiki.length) {
      box.innerHTML = `<p class="muted">还没有页面。入库完成后会自动生成。</p>`;
      resetWiki();
      return state.wiki;
    }
    box.innerHTML = state.wiki
      .map((p) => `<div class="wiki-item" data-slug="${esc(p.slug)}"><b>${esc(p.title)}</b></div>`)
      .join("");
    const currentExists = state.wiki.some((page) => page.slug === state.currentWiki?.slug);
    if (!currentExists) state.currentWiki = null;
    if (!state.currentWiki) await openWiki(state.wiki[0].slug);
  } catch (e) {
    toast(`读取 Wiki 失败：${e.message}`);
  }
  return state.wiki;
}

async function openWiki(slug) {
  try {
    const page = await api(`/api/browse/wiki/pages/${encodeURIComponent(slug)}`);
    state.currentWiki = page;
    $$(".wiki-item").forEach((el) => el.classList.toggle("active", el.dataset.slug === slug));
    $("#wikiTitle").textContent = page.title;
    $("#wikiBody").innerHTML = md(page.markdown);
    $$(".cite", $("#wikiBody")).forEach((el) => {
      el.title = `查看引用 [${el.dataset.n}] 的原文`;
    });
    $("#wikiBody").hidden = false;
    $("#wikiEditor").hidden = true;
    $("#wikiSave").hidden = true;
    $("#wikiEdit").hidden = false;
    $("#wikiEdit").textContent = page.edited_by_human ? "编辑（已人工修改）" : "编辑";
    $("#wikiSources").innerHTML = page.sources && page.sources.length
      ? `<b>来源</b>：` + page.sources.map((s) => `[${esc(s.n)}] ${esc(s.doc_no)} 第 ${s.page} 页 <code>${esc(s.chunk_id)}</code>`).join("；")
      : "";
    hideWikiCitation();
  } catch (e) {
    toast(`打开页面失败：${e.message}`);
  }
}

/* ---------------------------------------------------------------- 初始化 */

function bind() {
  $("#tabs").addEventListener("click", (e) => {
    const tab = e.target.closest(".tab");
    if (tab) switchView(tab.dataset.view);
  });

  $("#askForm").addEventListener("submit", (e) => {
    e.preventDefault();
    ask($("#question").value);
  });

  $("#question").addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      ask($("#question").value);
    }
  });
  $("#question").addEventListener("input", (e) => autoGrow(e.target));

  $("#stopBtn").addEventListener("click", () => {
    if (state.controller) state.controller.abort();
  });

  $("#traceToggle").addEventListener("click", () => {
    const panel = $("#tracePanel");
    const collapsed = panel.classList.toggle("collapsed");
    $("#traceToggle").textContent = collapsed ? "展开" : "收起";
  });

  // 资料库
  const drop = $("#dropzone");
  drop.addEventListener("click", () => $("#fileInput").click());
  $("#fileInput").addEventListener("change", (e) => uploadFiles(e.target.files));
  ["dragenter", "dragover"].forEach((ev) =>
    drop.addEventListener(ev, (e) => {
      e.preventDefault();
      drop.classList.add("over");
    })
  );
  ["dragleave", "drop"].forEach((ev) =>
    drop.addEventListener(ev, (e) => {
      e.preventDefault();
      drop.classList.remove("over");
    })
  );
  drop.addEventListener("drop", (e) => uploadFiles(e.dataTransfer.files));
  $("#refreshDocs").addEventListener("click", loadDocs);
  $("#docsTable").addEventListener("click", (e) => {
    const btn = e.target.closest("button[data-act]");
    if (!btn) return;
    const tr = btn.closest("tr");
    docAction(tr.dataset.doc, btn.dataset.act, btn);
  });

  // 图谱
  $("#graphForm").addEventListener("submit", (e) => {
    e.preventDefault();
    const q = $("#graphQ").value.trim();
    if (q) searchGraph(q);
  });

  // Wiki
  $("#wikiList").addEventListener("click", (e) => {
    const item = e.target.closest(".wiki-item");
    if (item) openWiki(item.dataset.slug);
  });
  $("#wikiEdit").addEventListener("click", () => {
    if (!state.currentWiki) return;
    $("#wikiEditor").value = state.currentWiki.markdown;
    $("#wikiEditor").hidden = false;
    $("#wikiBody").hidden = true;
    $("#wikiSave").hidden = false;
    $("#wikiEdit").hidden = true;
    $("#wikiEditor").focus();
  });
  $("#wikiSave").addEventListener("click", async () => {
    if (!state.currentWiki) return;
    try {
      const page = await api(`/api/browse/wiki/pages/${encodeURIComponent(state.currentWiki.slug)}`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ markdown: $("#wikiEditor").value }),
      });
      state.currentWiki = page;
      $("#wikiBody").innerHTML = md(page.markdown);
      $("#wikiBody").hidden = false;
      $("#wikiEditor").hidden = true;
      $("#wikiSave").hidden = true;
      $("#wikiEdit").hidden = false;
      $("#wikiEdit").textContent = "编辑（已人工修改）";
      toast("已保存，并重建了这一页的检索向量");
    } catch (e) {
      toast(`保存失败：${e.message}`);
    }
  });
}

async function init() {
  bind();
  await refreshHealth();
  setInterval(refreshHealth, 15000);
  window.addEventListener("hashchange", handleHash);
  if (state.health?.wiki_pages) loadWiki();
  handleHash();
}

init();
