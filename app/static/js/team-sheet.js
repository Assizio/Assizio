// New team sheet on /teams (DDR-013 / #692).
//
// Without script, New team links directly to GET /teams/new. With script, a plain left click
// opens dialog#new-team-sheet via AssizioPanels.openForm (handling Back, Tab trap and focus return).
(function () {
  "use strict";
  var dialog = document.getElementById("new-team-sheet");
  if (!dialog || typeof dialog.showModal !== "function") { return; }

  var input = dialog.querySelector("#new-team-name");
  var trigger = null;

  dialog.querySelectorAll("[data-team-sheet-close]").forEach(function (btn) {
    btn.addEventListener("click", function () { dialog.close(); });
  });

  dialog.addEventListener("close", function () {
    if (!window.AssizioPanels && trigger && document.contains(trigger)) {
      trigger.focus();
    }
    trigger = null;
  });

  document.addEventListener("click", function (event) {
    if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) { return; }
    var link = event.target.closest && event.target.closest('a[data-team-new], .empty a[href="/teams/new"]');
    if (!link || document.querySelector("dialog[open]")) { return; }
    event.preventDefault();
    trigger = link;
    if (input) { input.value = ""; }
    if (window.AssizioPanels && typeof window.AssizioPanels.openForm === "function") {
      window.AssizioPanels.openForm(dialog, link);
    } else {
      dialog.showModal();
    }
    if (input) { input.focus(); }
  });
})();
