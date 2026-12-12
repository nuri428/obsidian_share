(function () {
  var el = document.getElementById("graph") || document.getElementById("local-graph");
  if (!el || typeof ForceGraph === "undefined") return;
  var center = el.dataset.center || null;

  function colors() {
    var s = getComputedStyle(document.documentElement);
    var get = function (n) { return s.getPropertyValue(n).trim(); };
    return { accent: get("--accent"), node: get("--muted"), link: get("--border"), text: get("--fg") };
  }
  var c = colors();

  // force-graph renders nodeLabel as HTML, and titles are note content: always escape.
  function escapeHtml(value) {
    return String(value).replace(/[&<>"']/g, function (ch) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[ch];
    });
  }

  fetch(el.dataset.endpoint, { headers: { Accept: "application/json" } })
    .then(function (r) { return r.json(); })
    .then(function (data) {
      if (!data.nodes.length) { el.classList.add("empty"); return; }
      var graph = ForceGraph()(el)
        .width(el.clientWidth).height(el.clientHeight)
        .graphData({ nodes: data.nodes, links: data.edges })
        .nodeId("id").nodeLabel(function (n) { return escapeHtml(n.title); })
        .nodeVal(function (n) { return 1 + Math.min(n.degree || 0, 12); })
        .nodeColor(function (n) { return n.id === center ? c.accent : c.node; })
        .linkColor(function () { return c.link; })
        .onNodeClick(function (n) { if (n.url) window.location.href = n.url; })
        .maxZoom(2.2)
        .cooldownTicks(120)
        .onEngineStop(function () { graph.zoomToFit(300, el.id === "graph" ? 80 : 20); })
        .nodeCanvasObjectMode(function () { return "after"; })
        .nodeCanvasObject(function (node, ctx, scale) {
          if (scale < 1.6 && node.id !== center) return;
          ctx.font = (11 / scale) + "px sans-serif";
          ctx.fillStyle = c.text;
          ctx.textAlign = "center";
          ctx.fillText(node.title, node.x, node.y + 8 / scale + 4);
        });
      new ResizeObserver(function () { graph.width(el.clientWidth).height(el.clientHeight); }).observe(el);
      document.addEventListener("themechange", function () {
        c = colors();
        graph.nodeColor(function (n) { return n.id === center ? c.accent : c.node; })
             .linkColor(function () { return c.link; });
      });
    })
    .catch(function () { el.classList.add("empty"); });
})();
