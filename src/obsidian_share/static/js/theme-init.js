// Runs in <head> before first paint to avoid a flash of the wrong theme.
(function () {
  var root = document.documentElement, stored = null;
  try { stored = localStorage.getItem("theme-mode"); } catch (e) {}
  var mode = stored || root.dataset.defaultMode || "system";
  if (mode === "system") {
    mode = window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
  }
  root.dataset.mode = mode;
})();
