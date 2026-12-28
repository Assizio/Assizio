/* Query ribbon (DDR-009, #673): once script runs, the ribbon and the grouped editor replace the step-by-step
   fallback. The fallback stays for a bookmarked step (?fb=). Without this script it is always shown. */
(function () {
  "use strict";
  const step = new URLSearchParams(location.search).has("fb");
  document.querySelectorAll("[data-query-ribbon]").forEach(function (ribbon) {
    ribbon.classList.add("is-enhanced");
  });
  if (!step) document.querySelectorAll("[data-legacy-controls]").forEach(function (node) { node.hidden = true; });
}());
