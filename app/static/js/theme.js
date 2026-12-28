// Loaded synchronously in <head> so the saved theme applies before first paint (no flash).
// No choice saved = follow the operating system (prefers-color-scheme in app.css).
(function () {
  // Tells the stylesheet that scripts run (the sidebar becomes a drawer on narrow screens only then).
  document.documentElement.classList.add("js");
  var choice = null;
  try {
    choice = window.localStorage.getItem("theme-choice");
  } catch (e) { /* storage blocked */ }
  if (choice === "light" || choice === "dark") {
    document.documentElement.setAttribute("data-theme", choice);
  }
  // 3.0.0: the person's density (Comfortable unless they chose Compact) and whether they hid the contextual panel,
  // both set before first paint like the theme (docs/DESIGN.md section 7).
  try {
    if (window.localStorage.getItem("density-choice") === "compact") {
      document.documentElement.setAttribute("data-density", "compact");
    }
    if (window.localStorage.getItem("panel-choice") === "hidden") {
      document.documentElement.setAttribute("data-panel", "hidden");
    }
  } catch (e) { /* storage blocked */ }
})();
