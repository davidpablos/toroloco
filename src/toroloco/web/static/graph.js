// Zero-dependency HTML5 Canvas force-directed onion topology graph explorer.
(function () {
  const canvas = document.getElementById("graph-canvas");
  if (!canvas) return;

  const ctx = canvas.getContext("2d");
  const typeSelect = document.getElementById("graph-link-type");
  const limitInput = document.getElementById("graph-limit");
  const reloadBtn = document.getElementById("graph-reload");
  const statusEl = document.getElementById("graph-status");
  const selectedEl = document.getElementById("graph-selected");

  let nodes = [];
  let edges = [];
  let offsetX = 0;
  let offsetY = 0;
  let scale = 1.0;
  let dragging = false;
  let dragStart = { x: 0, y: 0 };
  let animFrame = null;

  function resize() {
    const rect = canvas.getBoundingClientRect();
    canvas.width = Math.max(400, Math.floor(rect.width));
    canvas.height = Math.max(400, Math.floor(rect.height));
  }

  async function loadGraph() {
    const linkType = typeSelect.value;
    const limit = parseInt(limitInput.value || "200", 10);
    const params = new URLSearchParams({ limit_edges: String(limit) });
    if (linkType) params.set("link_type", linkType);

    statusEl.textContent = "Loading topology...";
    const resp = await fetch(`/api/v1/graph?${params.toString()}`);
    const data = await resp.json();

    const cx = canvas.width / 2;
    const cy = canvas.height / 2;
    const radius = Math.min(cx, cy) * 0.65;

    nodes = data.nodes.map((n, idx) => {
      const angle = (2 * Math.PI * idx) / Math.max(1, data.nodes.length);
      return {
        ...n,
        x: cx + Math.cos(angle) * radius * (0.6 + (idx % 5) * 0.1),
        y: cy + Math.sin(angle) * radius * (0.6 + ((idx + 2) % 5) * 0.1),
        vx: 0,
        vy: 0,
        r: Math.min(18, 6 + Math.sqrt(n.page_count || 1) * 1.6),
      };
    });

    const nodeMap = new Map(nodes.map((n) => [n.id, n]));
    edges = data.edges
      .map((e) => ({ ...e, srcNode: nodeMap.get(e.source), dstNode: nodeMap.get(e.target) }))
      .filter((e) => e.srcNode && e.dstNode);

    offsetX = 0;
    offsetY = 0;
    scale = 1.0;
    statusEl.textContent = `${nodes.length} hosts, ${edges.length} directed edges`;
    runSimulation(140);
  }

  function stepSimulation() {
    const repulsion = 3600;
    const springLength = 120;
    const springK = 0.012;
    const damping = 0.84;
    const cx = canvas.width / 2;
    const cy = canvas.height / 2;

    for (let i = 0; i < nodes.length; i++) {
      const a = nodes[i];
      a.vx += (cx - a.x) * 0.002;
      a.vy += (cy - a.y) * 0.002;
      for (let j = i + 1; j < nodes.length; j++) {
        const b = nodes[j];
        let dx = a.x - b.x;
        let dy = a.y - b.y;
        const distSq = Math.max(25, dx * dx + dy * dy);
        const force = repulsion / distSq;
        const dist = Math.sqrt(distSq);
        const fx = (dx / dist) * force;
        const fy = (dy / dist) * force;
        a.vx += fx;
        a.vy += fy;
        b.vx -= fx;
        b.vy -= fy;
      }
    }

    for (const e of edges) {
      const dx = e.dstNode.x - e.srcNode.x;
      const dy = e.dstNode.y - e.srcNode.y;
      const dist = Math.max(1, Math.sqrt(dx * dx + dy * dy));
      const delta = (dist - springLength) * springK;
      const fx = (dx / dist) * delta;
      const fy = (dy / dist) * delta;
      e.srcNode.vx += fx;
      e.srcNode.vy += fy;
      e.dstNode.vx -= fx;
      e.dstNode.vy -= fy;
    }

    for (const n of nodes) {
      n.vx *= damping;
      n.vy *= damping;
      n.x += n.vx;
      n.y += n.vy;
    }
  }

  function draw() {
    ctx.clearRect(0, 0, canvas.width, canvas.height);
    ctx.save();
    ctx.translate(offsetX, offsetY);
    ctx.scale(scale, scale);

    // Edges
    for (const e of edges) {
      ctx.beginPath();
      ctx.moveTo(e.srcNode.x, e.srcNode.y);
      ctx.lineTo(e.dstNode.x, e.dstNode.y);
      ctx.strokeStyle =
        e.link_type === "external_onion" ? "rgba(163, 113, 247, 0.42)" : "rgba(88, 166, 255, 0.3)";
      ctx.lineWidth = Math.min(4, 1 + Math.log2(e.weight || 1));
      ctx.stroke();
    }

    // Nodes
    ctx.font = "11px ui-monospace, monospace";
    for (const n of nodes) {
      ctx.beginPath();
      ctx.arc(n.x, n.y, n.r, 0, 2 * Math.PI);
      ctx.fillStyle = n.is_onion ? "#a371f7" : "#58a6ff";
      ctx.fill();
      ctx.strokeStyle = "#0d1117";
      ctx.lineWidth = 1.5;
      ctx.stroke();

      const label = n.id.length > 22 ? `${n.id.slice(0, 12)}...onion` : n.id;
      ctx.fillStyle = "#c9d1d9";
      ctx.fillText(label, n.x + n.r + 4, n.y + 4);
    }

    ctx.restore();
  }

  function runSimulation(iterations) {
    if (animFrame) cancelAnimationFrame(animFrame);
    let remaining = iterations;
    function tick() {
      stepSimulation();
      draw();
      remaining -= 1;
      if (remaining > 0) animFrame = requestAnimationFrame(tick);
    }
    tick();
  }

  function screenToWorld(clientX, clientY) {
    const rect = canvas.getBoundingClientRect();
    return {
      x: (clientX - rect.left - offsetX) / scale,
      y: (clientY - rect.top - offsetY) / scale,
    };
  }

  canvas.addEventListener("mousedown", (ev) => {
    dragging = true;
    dragStart = { x: ev.clientX - offsetX, y: ev.clientY - offsetY };
  });

  window.addEventListener("mouseup", () => {
    dragging = false;
  });

  window.addEventListener("mousemove", (ev) => {
    if (!dragging) return;
    offsetX = ev.clientX - dragStart.x;
    offsetY = ev.clientY - dragStart.y;
    draw();
  });

  canvas.addEventListener("wheel", (ev) => {
    ev.preventDefault();
    const factor = ev.deltaY < 0 ? 1.12 : 0.89;
    scale = Math.max(0.25, Math.min(4.0, scale * factor));
    draw();
  });

  canvas.addEventListener("click", (ev) => {
    const pos = screenToWorld(ev.clientX, ev.clientY);
    const hit = nodes.find((n) => Math.hypot(n.x - pos.x, n.y - pos.y) <= n.r + 5);
    if (!hit) return;
    selectedEl.innerHTML =
      `Selected: <a class="mono" href="/hosts/${encodeURIComponent(hit.id)}">${hit.id}</a> ` +
      `(${hit.page_count} pages, ${hit.avg_latency_ms} ms avg)`;
  });

  reloadBtn.addEventListener("click", loadGraph);
  window.addEventListener("resize", () => {
    resize();
    draw();
  });

  resize();
  loadGraph();
})();
