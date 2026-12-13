/* Sidebar tree: keeps the folders the reader opened or closed across page loads, highlights the current note,
   and restores the scroll position. The server renders the same cached tree for every page, so this is all
   client-side. Runs synchronously right after the <nav> so the restored state is there before first paint. */
(function () {
  var side = document.getElementById("sidebar");
  if (!side) { return; }
  var KEY = "sidebar-open:" + (side.getAttribute("data-key") || "");
  var SCROLL = "sidebar-scroll:" + (side.getAttribute("data-key") || "");

  function folderPath(details) {
    var names = [];
    for (var el = details; el && el !== side; el = el.parentElement) {
      if (el.tagName === "DETAILS") {
        var summary = el.querySelector(":scope > summary");
        names.unshift(summary ? summary.textContent.trim() : "");
      }
    }
    return names.join("/");
  }
  function load() {
    try { var v = JSON.parse(localStorage.getItem(KEY) || "[]"); return Array.isArray(v) ? v : []; } catch (e) { return []; }
  }
  function save(open) { try { localStorage.setItem(KEY, JSON.stringify(open)); } catch (e) {} }
  function same(a, b) {
    try { return decodeURIComponent(a) === decodeURIComponent(b); } catch (e) { return a === b; }
  }

  var all = side.querySelectorAll("details");

  // 1. restore what the reader had open
  var saved = load();
  var open = {};
  saved.forEach(function (p) { open[p] = true; });
  for (var i = 0; i < all.length; i++) { all[i].open = !!open[folderPath(all[i])]; }

  // 2. highlight the current note and make sure its folders are open (a link, a search hit or a bookmark can land anywhere)
  var links = side.querySelectorAll("a[href]");
  for (var j = 0; j < links.length; j++) {
    if (same(links[j].pathname, location.pathname)) {
      links[j].setAttribute("aria-current", "page");
      for (var el = links[j].parentElement; el && el !== side; el = el.parentElement) {
        if (el.tagName === "DETAILS") { el.open = true; open[folderPath(el)] = true; }
      }
      break;
    }
  }
  save(Object.keys(open).filter(function (p) { return open[p]; }));

  // 3. remember every later open/close ("toggle" does not bubble, so listen in the capture phase)
  side.addEventListener("toggle", function (event) {
    var target = event.target;
    if (!target || target.tagName !== "DETAILS") { return; }
    var path = folderPath(target);
    if (target.open) { open[path] = true; } else { delete open[path]; }
    save(Object.keys(open));
  }, true);

  // 4. scroll position of the sidebar itself
  try {
    var y = parseInt(sessionStorage.getItem(SCROLL) || "", 10);
    if (!isNaN(y)) { side.scrollTop = y; }
    else {
      var current = side.querySelector("[aria-current]");
      if (current) { side.scrollTop = Math.max(0, current.offsetTop - side.clientHeight / 2); }
    }
  } catch (e) {}
  window.addEventListener("pagehide", function () {
    try { sessionStorage.setItem(SCROLL, String(side.scrollTop)); } catch (e) {}
  });
})();
