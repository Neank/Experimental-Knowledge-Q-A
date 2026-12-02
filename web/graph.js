/* 知识图谱可视化：SVG 自绘力导向布局，不引第三方库（本机离线、无 CDN）。
   只用后端 /api/browse/graph 返回的 nodes 与 triples 画图，不臆造实体或关系；
   关系文字取 triples[].relation，方向用箭头表示 head → tail。
   交互：拖节点、滚轮缩放、拖空白平移、悬停高亮邻居、点节点继续下钻。 */

(function () {
  "use strict";

  const NS = "http://www.w3.org/2000/svg";

  // 力模型参数：节点几十个以内够用，不追求 d3 那种精细
  const CFG = {
    repulse: 22000, // 节点间斥力系数（1/d²）
    spring: 0.02, // 边的弹簧系数
    rest: 150, // 边自然长度
    gravity: 0.006, // 向心引力，防飘散
    damp: 0.85,
    maxV: 16,
    minAlpha: 0.02,
  };

  let current = null; // 当前图，供 resize / 重排使用

  const svgEl = (name, attrs) => {
    const el = document.createElementNS(NS, name);
    for (const k in attrs || {}) el.setAttribute(k, attrs[k]);
    return el;
  };

  const shorter = (s, n) => (s.length > n ? s.slice(0, n - 1) + "…" : s);

  function renderGraph(host, payload, opts) {
    opts = opts || {};
    const seed = opts.seed || "";
    const onPick = opts.onPick || function () {};

    // ---------- 组数据 ----------
    const index = new Map();
    const order = [];
    const nodeOf = (id) => {
      if (!index.has(id)) {
        index.set(id, { id, x: 0, y: 0, vx: 0, vy: 0, deg: 0, seed: id === seed, r: 9 });
        order.push(id);
      }
      return index.get(id);
    };

    const triples = (payload && payload.triples) || [];
    const links = [];
    const seen = new Set();
    for (const t of triples) {
      if (!t.head || !t.tail) continue;
      const a = nodeOf(t.head);
      const b = nodeOf(t.tail);
      a.deg += 1;
      b.deg += 1;
      const key = t.head + "\u0000" + t.tail;
      const rel = (t.relation || "").trim();
      if (seen.has(key)) {
        // 同一对实体之间有多条关系时合并成一条线，标签用 / 连起来
        const prev = links.find((l) => l.key === key);
        if (prev && rel && prev.rel.indexOf(rel) < 0) prev.rel += " / " + rel;
        continue;
      }
      seen.add(key);
      links.push({ key, a, b, rel });
    }
    for (const id of (payload && payload.nodes) || []) nodeOf(id);

    host.innerHTML = "";
    if (!order.length) {
      host.innerHTML = '<p class="empty">没有可画的节点</p>';
      return;
    }

    const nodes = order.map((id) => index.get(id));
    const W = Math.max(host.clientWidth || 0, 640);
    const H = Math.max(host.clientHeight || 0, 420);

    // 初始位置：黄金角螺旋铺开，避免全部叠在圆心
    nodes.forEach((n, i) => {
      const angle = i * 2.399963;
      const radius = Math.min(W, H) * 0.34 * Math.sqrt((i + 0.6) / nodes.length);
      n.x = W / 2 + Math.cos(angle) * radius;
      n.y = H / 2 + Math.sin(angle) * radius;
      n.vx = 0;
      n.vy = 0;
    });

    // ---------- 建 DOM ----------
    const svg = svgEl("svg", {
      class: "kgraph",
      viewBox: `0 0 ${W} ${H}`,
      preserveAspectRatio: "xMidYMid meet",
    });
    svg.innerHTML =
      '<defs>' +
      '<marker id="kgArrow" markerUnits="userSpaceOnUse" markerWidth="9" markerHeight="9" ' +
      'refX="8" refY="4.5" orient="auto"><path d="M0,0 L9,4.5 L0,9 z" fill="#7f9dc4"></path></marker>' +
      "</defs>";

    const gEdges = svgEl("g", { class: "kg-edges" });
    const gNodes = svgEl("g", { class: "kg-nodes" });
    svg.appendChild(gEdges);
    svg.appendChild(gNodes);
    host.appendChild(svg);

    for (const l of links) {
      l.el = svgEl("line", { "marker-end": "url(#kgArrow)" });
      l.label = svgEl("text", { class: "elabel", "text-anchor": "middle" });
      l.label.textContent = shorter(l.rel || "相关", 10);
      gEdges.appendChild(l.el);
      gEdges.appendChild(l.label);
    }

    for (const n of nodes) {
      n.r = n.seed ? 14 : Math.min(8 + n.deg * 1.8, 16);
      const g = svgEl("g", { class: "gnode" + (n.seed ? " seed" : "") });
      g.appendChild(svgEl("circle", { r: n.r }));
      const label = svgEl("text", { class: "nlabel", y: n.r + 14, "text-anchor": "middle" });
      label.textContent = shorter(n.id, 16);
      g.appendChild(label);
      const title = document.createElementNS(NS, "title");
      title.textContent = n.seed ? `${n.id}（当前实体）` : n.id;
      g.appendChild(title);
      n.el = g;
      n.labelEl = label;
      gNodes.appendChild(g);
    }

    // ---------- 视口：缩放 / 平移 ----------
    const base = { x: 0, y: 0, w: W, h: H };
    const vb = { ...base };
    const applyVB = () =>
      svg.setAttribute("viewBox", `${vb.x} ${vb.y} ${vb.w} ${vb.h}`);

    const toGraph = (evt) => {
      const pt = svg.createSVGPoint();
      pt.x = evt.clientX;
      pt.y = evt.clientY;
      const m = svg.getScreenCTM();
      return m ? pt.matrixTransform(m.inverse()) : { x: 0, y: 0 };
    };

    // ---------- 力导向 ----------
    const G = {
      nodes, links, svg, host, W, H, alpha: 1, raf: 0, drag: null, pan: null,
    };
    current = G;

    const tick = (doPaint) => {
      const ns = G.nodes;
      for (let i = 0; i < ns.length; i += 1) {
        const a = ns[i];
        for (let j = i + 1; j < ns.length; j += 1) {
          const b = ns[j];
          let dx = b.x - a.x;
          let dy = b.y - a.y;
          let d2 = dx * dx + dy * dy;
          if (d2 < 1) {
            dx = Math.random() - 0.5;
            dy = Math.random() - 0.5;
            d2 = dx * dx + dy * dy;
          }
          const d = Math.sqrt(d2);
          const f = (CFG.repulse * G.alpha) / d2;
          const fx = (dx / d) * f;
          const fy = (dy / d) * f;
          a.vx -= fx; a.vy -= fy;
          b.vx += fx; b.vy += fy;
        }
      }

      for (const l of G.links) {
        const dx = l.b.x - l.a.x;
        const dy = l.b.y - l.a.y;
        const d = Math.hypot(dx, dy) || 0.01;
        const f = (d - CFG.rest) * CFG.spring;
        const fx = (dx / d) * f;
        const fy = (dy / d) * f;
        l.a.vx += fx; l.a.vy += fy;
        l.b.vx -= fx; l.b.vy -= fy;
      }

      for (const n of ns) {
        n.vx += (G.W / 2 - n.x) * CFG.gravity;
        n.vy += (G.H / 2 - n.y) * CFG.gravity;
        if (n === G.drag) { n.vx = 0; n.vy = 0; continue; }
        n.vx *= CFG.damp;
        n.vy *= CFG.damp;
        const v = Math.hypot(n.vx, n.vy);
        if (v > CFG.maxV) {
          n.vx = (n.vx / v) * CFG.maxV;
          n.vy = (n.vy / v) * CFG.maxV;
        }
        n.x += n.vx;
        n.y += n.vy;
        n.x = Math.max(n.r + 40, Math.min(G.W - n.r - 40, n.x));
        n.y = Math.max(n.r + 18, Math.min(G.H - n.r - 30, n.y));
      }

      if (doPaint !== false) paint();
      G.alpha *= 0.985;
    };

    const paint = () => {
      for (const l of G.links) {
        const dx = l.b.x - l.a.x;
        const dy = l.b.y - l.a.y;
        const d = Math.hypot(dx, dy) || 1;
        const ux = dx / d;
        const uy = dy / d;
        l.el.setAttribute("x1", l.a.x + ux * (l.a.r + 2));
        l.el.setAttribute("y1", l.a.y + uy * (l.a.r + 2));
        l.el.setAttribute("x2", l.b.x - ux * (l.b.r + 7));
        l.el.setAttribute("y2", l.b.y - uy * (l.b.r + 7));
        // 标签压在线旁边（法向偏 11px），别和两端节点文字叠在一起
        l.label.setAttribute("x", l.a.x + dx * 0.5 - uy * 11);
        l.label.setAttribute("y", l.a.y + dy * 0.5 + ux * 11);
      }
      for (const n of G.nodes) {
        n.el.setAttribute("transform", `translate(${n.x.toFixed(2)},${n.y.toFixed(2)})`);
      }
    };

    const loop = () => {
      if (!G.raf) return;
      if (!G.host.isConnected) { // 视图被重绘掉了，停掉这一轮，别再空转
        G.raf = 0;
        return;
      }
      tick();
      if (G.alpha > CFG.minAlpha || G.drag) {
        G.raf = requestAnimationFrame(loop);
      } else {
        G.raf = 0;
        if (!G.fitted) {
          G.fitted = true;
          fitView();
        }
      }
    };

    // 稳定后按包围盒取景：节点少的时候把图放大到铺满画布，别缩在中间一小坨
    const fitView = () => {
      let minX = Infinity;
      let minY = Infinity;
      let maxX = -Infinity;
      let maxY = -Infinity;
      for (const n of G.nodes) {
        const labelHalf = Math.min(n.id.length, 14) * 6; // 中文字宽粗估，给标签留横向余量
        minX = Math.min(minX, n.x - Math.max(n.r, labelHalf));
        maxX = Math.max(maxX, n.x + Math.max(n.r, labelHalf));
        minY = Math.min(minY, n.y - n.r);
        maxY = Math.max(maxY, n.y + n.r + 18);
      }
      const bw = Math.max(maxX - minX, 80) + 40;
      const bh = Math.max(maxY - minY, 80) + 40;
      const s = Math.max(0.55, Math.min(1.8, Math.min(W / bw, H / bh)));
      const cx = (minX + maxX) / 2;
      const cy = (minY + maxY) / 2;
      vb.w = W / s;
      vb.h = H / s;
      vb.x = cx - vb.w / 2;
      vb.y = cy - vb.h / 2;
      applyVB();
    };

    const reheat = () => {
      G.alpha = 0.9;
      if (!G.raf) G.raf = requestAnimationFrame(loop);
    };

    // ---------- 交互 ----------
    const neighborIds = (n) => {
      const s = new Set([n.id]);
      for (const l of G.links) {
        if (l.a === n) s.add(l.b.id);
        if (l.b === n) s.add(l.a.id);
      }
      return s;
    };

    const focus = (n) => {
      svg.classList.add("focusing");
      const near = n ? neighborIds(n) : null;
      for (const m of G.nodes) m.el.classList.toggle("on", !!near && near.has(m.id));
      for (const l of G.links) {
        l.el.classList.toggle("on", !!n && (l.a === n || l.b === n));
        l.label.classList.toggle("on", !!n && (l.a === n || l.b === n));
      }
    };

    const blur = () => {
      svg.classList.remove("focusing");
      for (const m of G.nodes) m.el.classList.remove("on");
      for (const l of G.links) {
        l.el.classList.remove("on");
        l.label.classList.remove("on");
      }
    };

    for (const n of G.nodes) {
      n.el.addEventListener("pointerenter", () => focus(n));
      n.el.addEventListener("pointerleave", () => blur());
      n.el.addEventListener("pointerdown", (e) => {
        e.stopPropagation();
        try {
          svg.setPointerCapture(e.pointerId);
        } catch (err) {
          /* 合成事件没有真实指针，捕获会抛错；不影响拖动逻辑 */
        }
        G.drag = n;
        n.moved = 0;
        const p = toGraph(e);
        n.ox = p.x - n.x;
        n.oy = p.y - n.y;
        reheat();
      });
    }

    svg.addEventListener("pointermove", (e) => {
      if (G.drag) {
        const p = toGraph(e);
        const dx = p.x - G.drag.x - G.drag.ox;
        const dy = p.y - G.drag.y - G.drag.oy;
        G.drag.moved = (G.drag.moved || 0) + Math.abs(dx) + Math.abs(dy);
        G.drag.x = p.x - G.drag.ox;
        G.drag.y = p.y - G.drag.oy;
        paint();
        return;
      }
      if (G.pan) {
        const p = toGraph(e);
        vb.x -= p.x - G.pan.x;
        vb.y -= p.y - G.pan.y;
        G.pan = p;
        applyVB();
      }
    });

    svg.addEventListener("pointerdown", (e) => {
      if (e.target.closest(".gnode")) return;
      try {
        svg.setPointerCapture(e.pointerId);
      } catch (err) {
        /* 同上，合成事件忽略 */
      }
      svg.classList.add("dragging");
      G.pan = toGraph(e);
    });

    const endPointer = () => {
      // 指针被 svg 捕获，抬起事件只会到 svg，所以在这里收尾拖拽与点击
      if (G.drag) {
        const n = G.drag;
        G.drag = null;
        if ((n.moved || 0) < 4) onPick(n.id);
      }
      G.pan = null;
      svg.classList.remove("dragging");
    };
    svg.addEventListener("pointerup", endPointer);
    svg.addEventListener("pointercancel", () => {
      // 取消时不算点击，也不继续拖
      G.drag = null;
      G.pan = null;
      svg.classList.remove("dragging");
    });

    svg.addEventListener(
      "wheel",
      (e) => {
        e.preventDefault();
        const p = toGraph(e);
        const k = e.deltaY < 0 ? 0.88 : 1.14;
        const nw = Math.max(base.w * 0.45, Math.min(base.w * 2.2, vb.w * k));
        const nh = nw * (base.h / base.w);
        vb.x = p.x - ((p.x - vb.x) * nw) / vb.w;
        vb.y = p.y - ((p.y - vb.y) * nh) / vb.h;
        vb.w = nw;
        vb.h = nh;
        applyVB();
      },
      { passive: false }
    );

    // 重新布局：位置重铺 + 视口复位
    G.reset = () => {
      nodes.forEach((n, i) => {
        const angle = i * 2.399963;
        const radius = Math.min(W, H) * 0.34 * Math.sqrt((i + 0.6) / nodes.length);
        n.x = W / 2 + Math.cos(angle) * radius;
        n.y = H / 2 + Math.sin(angle) * radius;
        n.vx = 0;
        n.vy = 0;
      });
      Object.assign(vb, base);
      applyVB();
      G.fitted = false;
      reheat();
    };

    // 容器尺寸变化：重算边界，别让节点跑到看不见的地方
    if (window.ResizeObserver) {
      const ro = new ResizeObserver(() => {
        if (!G.host.isConnected) return ro.disconnect();
        const nw = G.host.clientWidth;
        const nh = G.host.clientHeight;
        if (!nw || !nh) return;
        // 首次回调的尺寸和渲染时一样，直接跳过——否则会把刚算好的取景清掉
        if (nw === G.W && nh === G.H) return;
        G.W = nw;
        G.H = nh;
        base.w = nw;
        base.h = nh;
        Object.assign(vb, base);
        applyVB();
        G.fitted = false;
        reheat();
      });
      ro.observe(host);
    }

    // 先离线跑一轮力模型：打开就是成型布局，不必等动画收敛（也不受后台标签页降频影响）
    for (let i = 0; i < 240; i += 1) tick(false);
    paint();
    G.fitted = true;
    G.alpha = 0.12; // 留一点余量，后续几帧轻轻归位
    fitView();
    G.raf = requestAnimationFrame(loop);
  }

  window.renderGraph = renderGraph;
  window.graphReset = () => current && current.reset && current.reset();
})();
