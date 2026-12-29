// Zero-dependency HTML5 Canvas force-directed onion topology explorer
// Warm Obsidian + Signal Vermilion / Phosphor Jade aesthetic with dot-grid & directional arrows.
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
  let hoveredNode = null;
  let selectedNode = null;
  let offsetX = 0;
  let offsetY = 0;
  let scale = 1.0;
  let dragging = false;
  let movedDuringDrag = false;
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

    statusEl.textContent = "Querying PostgreSQL topology...";
    const resp = await fetch(`/api/v1/graph?${params.toString()}`);
    const data = await resp.json();

    const cx = canvas.width / 2;
    const cy = canvas.height / 2;
    const radius = Math.min(cx, cy) * 0.62;

    nodes = data.nodes.map((n, idx) => {
      const angle = (2 * Math.PI * idx) / Math.max(1, data.nodes.length);
      return {
        ...n,
        x: cx + Math.cos(angle) * radius * (0.55 + (idx % 5) * 0.1),
        y: cy + Math.sin(angle) * radius * (0.55 + ((idx + 2) % 5) * 0.1),
        vx: 0,
        vy: 0,
        r: Math.min(18, 6 + Math.sqrt(n.page_count || 1) * 2.0),
      };
    });

    const nodeMap = new Map(nodes.map((n) => [n.id, n]));
    edges = data.edges
      .map((e) => ({ ...e, srcNode: nodeMap.get(e.source), dstNode: nodeMap.get(e.target) }))
      .filter((e) => e.srcNode && e.dstNode);

    hoveredNode = null;
    selectedNode = null;
    offsetX = 0;
    offsetY = 0;
    scale = 1.0;
    statusEl.textContent = `${nodes.length} hosts · ${edges.length} directed edges`;
    runSimulation(150);
  }

  function stepSimulation() {
    const repulsion = 4200;
    const springLength = 135;
    const springK = 0.013;
    const damping = 0.84;
    const cx = canvas.width / 2;
    const cy = canvas.height / 2;

    for (let i = 0; i < nodes.length; i++) {
      const a = nodes[i];
      a.vx += (cx - a.x) * 0.0022;
      a.vy += (cy - a.y) * 0.0022;
      for (let j = i + 1; j < nodes.length; j++) {
        const b = nodes[j];
        const dx = a.x - b.x;
        const dy = a.y - b.y;
        const distSq = Math.max(30, dx * dx + dy * dy);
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

  function drawGrid() {
    const step = 28;
    ctx.fillStyle = "rgba(240, 235, 227, 0.07)";
    for (let x = ((offsetX % step) + step) % step; x < canvas.width; x += step) {
      for (let y = ((offsetY % step) + step) % step; y < canvas.height; y += step) {
        ctx.fillRect(x, y, 1, 1);
      }
    }
  }

  function drawArrow(x1, y1, x2, y2, targetRadius, color, width) {
    const angle = Math.atan2(y2 - y1, x2 - x1);
    const tipX = x2 - Math.cos(angle) * (targetRadius + 4);
    const tipY = y2 - Math.sin(angle) * (targetRadius + 4);

    ctx.beginPath();
    ctx.moveTo(x1, y1);
    ctx.lineTo(tipX, tipY);
    ctx.strokeStyle = color;
    ctx.lineWidth = width;
    ctx.stroke();

    const head = 6;
    ctx.beginPath();
    ctx.moveTo(tipX, tipY);
    ctx.lineTo(tipX - head * Math.cos(angle - Math.PI / 6), tipY - head * Math.sin(angle - Math.PI / 6));
    ctx.lineTo(tipX - head * Math.cos(angle + Math.PI / 6), tipY - head * Math.sin(angle + Math.PI / 6));
    ctx.closePath();
    ctx.fillStyle = color;
    ctx.fill();
  }

  function draw() {
    ctx.clearRect(0, 0, canvas.width, canvas.height);
    drawGrid();

    ctx.save();
    ctx.translate(offsetX, offsetY);
    ctx.scale(scale, scale);

    for (const e of edges) {
      const highlight =
        hoveredNode && (e.srcNode === hoveredNode || e.dstNode === hoveredNode);
      const baseColor =
        e.link_type === "external_onion"
          ? highlight
            ? "rgba(242, 92, 42, 0.9)"
            : "rgba(242, 92, 42, 0.35)"
          : highlight
            ? "rgba(229, 169, 59, 0.85)"
            : "rgba(229, 169, 59, 0.28)";
      const width = Math.min(3.5, 1 + Math.log2(e.weight || 1) * 0.8);
      drawArrow(e.srcNode.x, e.srcNode.y, e.dstNode.x, e.dstNode.y, e.dstNode.r, baseColor, width);
    }

    ctx.font = "11px ui-monospace, SFMono-Regular, Menlo, monospace";
    for (const n of nodes) {
      const isActive = n === hoveredNode || n === selectedNode;
      const fill = n.page_count > 0 ? "#36c98e" : n.is_onion ? "#f25c2a" : "#e5a93b";

      if (isActive) {
        ctx.beginPath();
        ctx.arc(n.x, n.y, n.r + 6, 0, 2 * Math.PI);
        ctx.fillStyle = "rgba(242, 92, 42, 0.22)";
        ctx.fill();
      }

      ctx.beginPath();
      ctx.arc(n.x, n.y, n.r, 0, 2 * Math.PI);
      ctx.fillStyle = fill;
      ctx.fill();
      ctx.strokeStyle = "#100f0e";
      ctx.lineWidth = 2;
      ctx.stroke();

      const label = n.id.length > 24 ? `${n.id.slice(0, 12)}…onion` : n.id;
      ctx.fillStyle = isActive ? "#f0ebe3" : "#a89f92";
      ctx.fillText(label, n.x + n.r + 6, n.y + 4);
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

  function findHit(clientX, clientY) {
    const pos = screenToWorld(clientX, clientY);
    return nodes.find((n) => Math.hypot(n.x - pos.x, n.y - pos.y) <= n.r + 6) || null;
  }

  canvas.addEventListener("mousedown", (ev) => {
    dragging = true;
    movedDuringDrag = false;
    dragStart = { x: ev.clientX - offsetX, y: ev.clientY - offsetY };
  });

  window.addEventListener("mouseup", () => {
    dragging = false;
  });

  window.addEventListener("mousemove", (ev) => {
    if (dragging) {
      movedDuringDrag = true;
      offsetX = ev.clientX - dragStart.x;
      offsetY = ev.clientY - dragStart.y;
      draw();
      return;
    }
    const hit = findHit(ev.clientX, ev.clientY);
    if (hit !== hoveredNode) {
      hoveredNode = hit;
      canvas.style.cursor = hit ? "pointer" : "grab";
      draw();
    }
  });

  canvas.addEventListener("wheel", (ev) => {
    ev.preventDefault();
    const factor = ev.deltaY < 0 ? 1.12 : 0.89;
    scale = Math.max(0.25, Math.min(4.0, scale * factor));
    draw();
  });

  canvas.addEventListener("click", (ev) => {
    if (movedDuringDrag) return;
    const hit = findHit(ev.clientX, ev.clientY);
    selectedNode = hit;
    draw();
    if (!hit) return;
    selectedEl.innerHTML =
      `Inspecting <a class="mono" href="/hosts/${encodeURIComponent(hit.id)}">${hit.id}</a> ` +
      `· ${hit.page_count} indexed pages · ${hit.avg_latency_ms} ms avg`;
  });

  reloadBtn.addEventListener("click", loadGraph);
  window.addEventListener("resize", () => {
    resize();
    draw();
  });

  resize();
  loadGraph();
})();
