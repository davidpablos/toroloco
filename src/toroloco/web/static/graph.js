// Matte Carbon & Acid Chartreuse force-directed onion cartography canvas.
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

    statusEl.textContent = "QUERYING TOPOLOGY…";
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
        r: Math.min(18, 5 + Math.sqrt(n.page_count || 1) * 2.1),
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
    statusEl.textContent = `${nodes.length} NODES // ${edges.length} VECTORS`;
    runSimulation(150);
  }

  function stepSimulation() {
    const repulsion = 4400;
    const springLength = 140;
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

  function drawCrosshairs() {
    const step = 64;
    ctx.strokeStyle = "rgba(242, 242, 237, 0.08)";
    ctx.lineWidth = 1;
    for (let x = ((offsetX % step) + step) % step; x < canvas.width; x += step) {
      for (let y = ((offsetY % step) + step) % step; y < canvas.height; y += step) {
        ctx.beginPath();
        ctx.moveTo(x - 3, y);
        ctx.lineTo(x + 3, y);
        ctx.moveTo(x, y - 3);
        ctx.lineTo(x, y + 3);
        ctx.stroke();
      }
    }
  }

  function drawVector(x1, y1, x2, y2, targetRadius, color, width) {
    const angle = Math.atan2(y2 - y1, x2 - x1);
    const tipX = x2 - Math.cos(angle) * (targetRadius + 5);
    const tipY = y2 - Math.sin(angle) * (targetRadius + 5);

    ctx.beginPath();
    ctx.moveTo(x1, y1);
    ctx.lineTo(tipX, tipY);
    ctx.strokeStyle = color;
    ctx.lineWidth = width;
    ctx.stroke();

    const head = 5;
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
    drawCrosshairs();

    ctx.save();
    ctx.translate(offsetX, offsetY);
    ctx.scale(scale, scale);

    for (const e of edges) {
      const highlight =
        hoveredNode && (e.srcNode === hoveredNode || e.dstNode === hoveredNode);
      const color = highlight
        ? "#c8ff00"
        : e.link_type === "external_onion"
          ? "rgba(242, 242, 237, 0.32)"
          : "rgba(102, 102, 96, 0.35)";
      const width = highlight ? 1.8 : Math.min(2.6, 0.8 + Math.log2(e.weight || 1) * 0.6);
      drawVector(e.srcNode.x, e.srcNode.y, e.dstNode.x, e.dstNode.y, e.dstNode.r, color, width);
    }

    ctx.font = "10px ui-monospace, SFMono-Regular, Menlo, monospace";
    for (const n of nodes) {
      const isActive = n === hoveredNode || n === selectedNode;
      const fill = n.page_count > 0 ? "#c8ff00" : n.is_onion ? "#f2f2ed" : "#666660";

      // Sharp square instrument markers for crawled nodes, circles for discovered
      if (isActive) {
        ctx.strokeStyle = "#c8ff00";
        ctx.lineWidth = 1;
        ctx.strokeRect(n.x - n.r - 5, n.y - n.r - 5, (n.r + 5) * 2, (n.r + 5) * 2);
      }

      if (n.page_count > 0) {
        ctx.fillStyle = fill;
        ctx.fillRect(n.x - n.r, n.y - n.r, n.r * 2, n.r * 2);
        ctx.strokeStyle = "#080808";
        ctx.lineWidth = 2;
        ctx.strokeRect(n.x - n.r, n.y - n.r, n.r * 2, n.r * 2);
      } else {
        ctx.beginPath();
        ctx.arc(n.x, n.y, n.r, 0, 2 * Math.PI);
        ctx.fillStyle = fill;
        ctx.fill();
        ctx.strokeStyle = "#080808";
        ctx.lineWidth = 1.5;
        ctx.stroke();
      }

      const label = n.id.length > 24 ? `${n.id.slice(0, 12)}…ONION` : n.id.toUpperCase();
      ctx.fillStyle = isActive ? "#c8ff00" : "#8f8f88";
      ctx.fillText(label, n.x + n.r + 7, n.y + 3);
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
      `TARGET: <a class="mono" href="/hosts/${encodeURIComponent(hit.id)}">${hit.id}</a> ` +
      `// ${hit.page_count} PAGES // ${hit.avg_latency_ms}MS AVG`;
  });

  reloadBtn.addEventListener("click", loadGraph);
  window.addEventListener("resize", () => {
    resize();
    draw();
  });

  resize();
  loadGraph();
})();
