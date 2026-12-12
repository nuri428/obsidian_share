(function () {
  var root = document.documentElement;
  var button = document.getElementById("mode-toggle");
  if (button) {
    button.addEventListener("click", function () {
      var next = root.dataset.mode === "dark" ? "light" : "dark";
      root.dataset.mode = next;
      try { localStorage.setItem("theme-mode", next); } catch (e) {}
      document.dispatchEvent(new CustomEvent("themechange"));
    });
  }
  var side = document.getElementById("sidebar"), toggle = document.getElementById("sidebar-toggle");
  if (side && toggle) { toggle.addEventListener("click", function () { side.classList.toggle("open"); }); }
})();
