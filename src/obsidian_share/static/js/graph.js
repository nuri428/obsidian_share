/* Note graph. Light theme: "paper and ink" (folder regions, ink nodes, hairline links).
   Dark theme: "folder islands" (labelled regions, ring nodes, dashed links between folders).
   The small per-note graph keeps the same node style but skips regions and folder grouping. */
(function () {
  var el = document.getElementById("graph") || document.getElementById("local-graph");
  if (!el || typeof ForceGraph === "undefined") return;
  var center = el.dataset.center || null;
  var full = el.id === "graph";
  var root = document.documentElement;

  var PALETTE = {
    light: ["#1f4e5f", "#9a5b3c", "#5c6e2f", "#86406a", "#3c5f94", "#a8841f", "#5d5a8f"],
    dark: ["#38bdf8", "#f472b6", "#facc15", "#4ade80", "#c084fc", "#fb923c", "#2dd4bf"]
  };

  function theme() {
    var s = getComputedStyle(root);
    var dark = root.dataset.mode === "dark";
    return {
      dark: dark, accent: s.getPropertyValue("--accent").trim(), text: s.getPropertyValue("--fg").trim(),
      surface: getComputedStyle(el).backgroundColor || (dark ? "#14161b" : "#f5f1e8"),
      font: dark ? "sans-serif" : "'Noto Serif KR', Georgia, serif",
      style: dark ? "" : "italic ",
      link: dark ? "255,255,255" : "42,38,32",
      palette: dark ? PALETTE.dark : PALETTE.light
    };
  }
  var c = theme();

  // force-graph renders nodeLabel as HTML, and titles are note content: always escape.
  function escapeHtml(value) {
    return String(value).replace(/[&<>"']/g, function (ch) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[ch];
    });
  }
  function shorten(text, max) { return text.length > max ? text.slice(0, max - 1) + "…" : text; }
  function rgba(hex, alpha) {
    var n = parseInt(hex.slice(1), 16);
    return "rgba(" + (n >> 16) + "," + ((n >> 8) & 255) + "," + (n & 255) + "," + alpha + ")";
  }
  // a colour laid over the background at some strength, as one opaque colour (overlapping translucent fill + stroke would double up)
  function tint(hex, bg, alpha) {
    var m = /rgba?\((\d+),\s*(\d+),\s*(\d+)/.exec(bg) || [0, 255, 255, 255], n = parseInt(hex.slice(1), 16);
    var mix = function (a, b) { return Math.round(b * alpha + a * (1 - alpha)); };
    return "rgb(" + mix(+m[1], n >> 16) + "," + mix(+m[2], (n >> 8) & 255) + "," + mix(+m[3], n & 255) + ")";
  }
  function convexHull(points) { // Andrew's monotone chain
    var p = points.slice().sort(function (a, b) { return a[0] - b[0] || a[1] - b[1]; });
    if (p.length < 3) return p;
    var cross = function (o, a, b) { return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0]); };
    var lo = [], up = [], i;
    for (i = 0; i < p.length; i++) { while (lo.length >= 2 && cross(lo[lo.length - 2], lo[lo.length - 1], p[i]) <= 0) lo.pop(); lo.push(p[i]); }
    for (i = p.length - 1; i >= 0; i--) { while (up.length >= 2 && cross(up[up.length - 2], up[up.length - 1], p[i]) <= 0) up.pop(); up.push(p[i]); }
    return lo.slice(0, -1).concat(up.slice(0, -1));
  }

  fetch(el.dataset.endpoint, { headers: { Accept: "application/json" } })
    .then(function (r) { return r.json(); })
    .then(function (data) {
      if (!data.nodes.length) { el.classList.add("empty"); return; }

      // folders: biggest first, so the main one sits in the middle and the rest ring around it
      var groupOf = function (n) { var p = (n.folder || "").split("/"); return p[p.length - 1] || "·"; };
      var counts = {};
      data.nodes.forEach(function (n) { counts[groupOf(n)] = (counts[groupOf(n)] || 0) + 1; });
      var groups = Object.keys(counts).sort(function (a, b) { return counts[b] - counts[a] || (a < b ? -1 : 1); });
      var members = {}; groups.forEach(function (g) { members[g] = []; });
      data.nodes.forEach(function (n) { members[groupOf(n)].push(n); });
      var home = {};
      groups.forEach(function (g, i) {
        var a = ((i - 1) / Math.max(1, groups.length - 1)) * Math.PI * 2 + 0.6;
        home[g] = i === 0 ? [0, 0] : [Math.cos(a) * 265, Math.sin(a) * 190];
      });
      var colour = function (n) {
        return n.id === center ? c.accent : c.palette[groups.indexOf(groupOf(n)) % c.palette.length];
      };

      // neighbours of the hovered node (ids), for highlighting
      var neighbours = {}, hovered = null;
      data.edges.forEach(function (e) {
        (neighbours[e.source] = neighbours[e.source] || {})[e.target] = true;
        (neighbours[e.target] = neighbours[e.target] || {})[e.source] = true;
      });
      var near = function (n) { return hovered && (n.id === hovered.id || (neighbours[hovered.id] || {})[n.id]); };
      var idOf = function (end) { return typeof end === "object" ? end.id : end; };
      var nodeOf = function (end) { return typeof end === "object" ? end : null; };

      var hubs = {};
      data.nodes.slice().sort(function (a, b) { return (b.degree || 0) - (a.degree || 0); })
        .slice(0, full ? 8 : 5).forEach(function (n) { hubs[n.id] = true; });
      var small = data.nodes.length <= 15;
      var RELSIZE = full ? 3 : 4;
      var val = function (n) { return 0.7 + Math.sqrt(n.degree || 0) * 0.9; };
      var radius = function (n) { return Math.sqrt(val(n)) * RELSIZE; };

      var graph = ForceGraph()(el)
        .width(el.clientWidth).height(el.clientHeight)
        .graphData({ nodes: data.nodes, links: data.edges })
        .nodeId("id")
        .nodeLabel(function (n) { return escapeHtml(n.title); })
        .nodeRelSize(RELSIZE)
        .nodeVal(val)
        .linkColor(function (l) {
          var s = nodeOf(l.source), t = nodeOf(l.target);
          if (hovered) {
            return idOf(l.source) === hovered.id || idOf(l.target) === hovered.id ? c.accent : "rgba(" + c.link + ",0.05)";
          }
          if (full && c.dark && s && t && groupOf(s) === groupOf(t)) return rgba(colour(s), 0.28);
          return "rgba(" + c.link + "," + (c.dark ? (full ? 0.1 : 0.17) : 0.15) + ")";
        })
        .linkWidth(function (l) {
          return hovered && (idOf(l.source) === hovered.id || idOf(l.target) === hovered.id) ? 1.6 : 0.7;
        })
        .linkLineDash(function (l) {   // dark theme: links that leave a folder are dashed
          var s = nodeOf(l.source), t = nodeOf(l.target);
          return full && c.dark && s && t && groupOf(s) !== groupOf(t) ? [3, 3] : null;
        })
        .onNodeHover(function (n) { hovered = n || null; el.style.cursor = n ? "pointer" : ""; })
        .onNodeClick(function (n) { if (n.url) window.location.href = n.url; })
        .autoPauseRedraw(false)   // highlighting and theme changes are drawn by us, so keep redrawing after the layout settles
        .maxZoom(5).minZoom(0.3)
        .warmupTicks(full ? 110 : 40)
        .cooldownTicks(full ? 240 : 120)
        .onEngineStop(function () { graph.zoomToFit(300, full ? 70 : 24); })
        .nodeCanvasObjectMode(function () { return "replace"; })
        .nodeCanvasObject(function (n, ctx) {
          var r = radius(n), col = colour(n);
          ctx.globalAlpha = hovered && !near(n) ? 0.14 : 1;
          ctx.beginPath(); ctx.arc(n.x, n.y, r, 0, 2 * Math.PI);
          if (c.dark) {                       // ring + dot
            ctx.fillStyle = c.surface; ctx.fill();
            ctx.lineWidth = Math.max(1.2, r * 0.22); ctx.strokeStyle = col; ctx.stroke();
            ctx.beginPath(); ctx.arc(n.x, n.y, r * 0.5, 0, 2 * Math.PI); ctx.fillStyle = col; ctx.fill();
          } else {                            // ink dot with a paper edge
            ctx.fillStyle = col; ctx.fill();
            ctx.lineWidth = 1.3; ctx.strokeStyle = c.surface; ctx.stroke();
          }
          ctx.globalAlpha = 1;
        })
        .onRenderFramePre(function (ctx) {
          if (!full) return;                  // folder regions: one translucent layer per folder, behind the nodes
          groups.forEach(function (g, i) {
            var col = c.palette[i % c.palette.length], pts = members[g].map(function (n) { return [n.x, n.y]; });
            if (pts.some(function (p) { return !isFinite(p[0]) || !isFinite(p[1]); })) return;
            ctx.fillStyle = ctx.strokeStyle = tint(col, c.surface, c.dark ? 0.12 : 0.11);
            ctx.lineJoin = "round"; ctx.lineWidth = 36;
            if (pts.length >= 3) {
              var h = convexHull(pts);
              ctx.beginPath(); h.forEach(function (p, k) { k ? ctx.lineTo(p[0], p[1]) : ctx.moveTo(p[0], p[1]); });
              ctx.closePath(); ctx.fill(); ctx.stroke();
            } else {
              pts.forEach(function (p) { ctx.beginPath(); ctx.arc(p[0], p[1], 24, 0, 2 * Math.PI); ctx.fill(); });
            }
          });
        })
        .onRenderFramePost(function (ctx, scale) {
          // dark theme: folder names on their regions
          if (full && c.dark) {
            groups.forEach(function (g, i) {
              var pts = members[g]; if (!pts.length || !isFinite(pts[0].x)) return;
              var cx = 0, top = Infinity;
              pts.forEach(function (n) { cx += n.x; top = Math.min(top, n.y); });
              cx /= pts.length;
              ctx.font = "700 " + (11 / scale) + "px sans-serif"; ctx.textAlign = "center"; ctx.textBaseline = "middle";
              if ("letterSpacing" in ctx) ctx.letterSpacing = (2 / scale) + "px";
              ctx.fillStyle = c.palette[i % c.palette.length];
              ctx.fillText((g + " · " + counts[g]).toUpperCase(), cx, top - 36);
              if ("letterSpacing" in ctx) ctx.letterSpacing = "0px";
            });
          }
          // note names: the hovered/centre note first, then the busiest; a label that would overlap one already drawn is skipped
          var size = (full ? 12 : 10.5) / scale, pad = 2 / scale, placed = [];
          var rank = function (n) { return (n.id === center || (hovered && n.id === hovered.id)) ? 1e9 : (n.degree || 0) + (near(n) ? 1e6 : 0); };
          var wanted = graph.graphData().nodes.filter(function (n) {
            if (hovered && !near(n)) return false;
            return n.id === center || near(n) || small || scale >= 3.4 || (hubs[n.id] && scale >= 0.7);
          }).sort(function (a, b) { return rank(b) - rank(a); });
          ctx.textAlign = "center"; ctx.textBaseline = "top"; ctx.lineJoin = "round"; ctx.lineWidth = 3.4 / scale;
          wanted.forEach(function (n) {
            var strong = n.id === center || (hovered && n.id === hovered.id);
            ctx.font = c.style + (strong ? "600 " : "400 ") + size + "px " + c.font;
            var text = shorten(n.title, 24), w = ctx.measureText(text).width, y = n.y + radius(n) + pad + 1 / scale;
            var box = [n.x - w / 2 - pad, y - pad, n.x + w / 2 + pad, y + size + pad];
            if (placed.some(function (q) { return box[0] < q[2] && box[2] > q[0] && box[1] < q[3] && box[3] > q[1]; })) return;
            placed.push(box);
            ctx.strokeStyle = c.surface; ctx.strokeText(text, n.x, y);   // halo keeps labels legible over lines and regions
            ctx.fillStyle = c.text; ctx.fillText(text, n.x, y);
          });
        });

      // layout: notes gather on their folder's island; links, repulsion and collision keep them apart
      graph.d3Force("charge").strength(-120).distanceMax(full ? 180 : 500);
      graph.d3Force("link").distance(full ? 46 : 50).strength(full ? 0.1 : 0.35);
      graph.d3VelocityDecay(0.28);
      graph.d3Force("island", (function () {
        var nodes = [];
        function force(alpha) {
          nodes.forEach(function (n) {
            if (full) { var h = home[groupOf(n)], k = 0.16 * alpha; n.vx += (h[0] - n.x) * k; n.vy += (h[1] - n.y) * k; }
            else { var g = (n.degree ? 0.06 : 0.22) * alpha; n.vx -= n.x * g; n.vy -= n.y * g; }   // a lone note must not drift off and shrink the fit
          });
        }
        force.initialize = function (list) { nodes = list; };
        return force;
      })());
      graph.d3Force("spacing", (function () {
        var nodes = [];
        function force() {
          for (var i = 0; i < nodes.length; i++) for (var j = i + 1; j < nodes.length; j++) {
            var a = nodes[i], b = nodes[j], dx = b.x - a.x, dy = b.y - a.y, d = Math.sqrt(dx * dx + dy * dy) || 0.01;
            var min = radius(a) + radius(b) + (full ? 9 : 6);
            if (d < min) { var l = ((min - d) / d) * 0.5; a.vx -= dx * l; a.vy -= dy * l; b.vx += dx * l; b.vy += dy * l; }
          }
        }
        force.initialize = function (list) { nodes = list; };
        return force;
      })());

      // fit shortly after the first frame (the layout is pre-warmed, but not yet computed at this very moment),
      // and again when the simulation settles, so the graph never sits tiny in the middle
      setTimeout(function () { graph.zoomToFit(250, full ? 70 : 24); }, 250);

      new ResizeObserver(function () { graph.width(el.clientWidth).height(el.clientHeight); }).observe(el);
      document.addEventListener("themechange", function () { c = theme(); });
    })
    .catch(function () { el.classList.add("empty"); });
})();
