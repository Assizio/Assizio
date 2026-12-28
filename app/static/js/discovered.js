// Discovered assets (3.1.0, #324). Progressive: without script the owner and classification sit in the bar above the
// table and every button posts the one form. With script (bulk-select.js floats the bar) they move into a small
// panel: the bar's Accept and each row's Accept open it, for the ticked rows or for that row alone. Retire buttons
// ask first (data-confirm-button: the form-level data-confirm would also ask before an Accept).
(function () {
  "use strict";
  var form = document.getElementById("triage");
  var panel = document.getElementById("triage-panel");
  if (!form || !panel || typeof HTMLDialogElement === "undefined") {
    return;
  }
  var rowField = panel.querySelector("[data-triage-row]");
  var submit = panel.querySelector("[data-triage-submit]");
  var actions = form.querySelector(".bulk-bar__actions");
  var NS = "http://www.w3.org/2000/svg";

  function el(tag, cls, text) {
    var node = document.createElement(tag);
    if (cls) { node.className = cls; }
    if (text) { node.textContent = text; }
    return node;
  }

  // The panel: a dialog inside the form, so its fields and its button still belong to the form.
  var dialog = el("dialog", "sheet sheet--form triage-sheet");
  dialog.id = "triage-dialog";
  dialog.setAttribute("aria-labelledby", "triage-dialog-title");
  var head = el("div", "sheet__head");
  var titles = el("div");
  var title = el("h2", "", "Accept");
  title.id = "triage-dialog-title";
  title.tabIndex = -1;
  var lede = el("p", "", "Owner and classification are optional; leave them empty to set them later.");
  titles.appendChild(title);
  titles.appendChild(lede);
  var close = el("button", "btn secondary small icon-action sheet__close");
  close.type = "button";
  var svg = document.createElementNS(NS, "svg");
  svg.setAttribute("class", "i");
  svg.setAttribute("aria-hidden", "true");
  var use = document.createElementNS(NS, "use");
  use.setAttribute("href", "/static/icons/sprite.svg#i-x");
  svg.appendChild(use);
  close.appendChild(svg);
  close.appendChild(el("span", "visually-hidden", "Close"));
  head.appendChild(titles);
  head.appendChild(close);
  var body = el("div", "sheet__body");
  var foot = el("div", "sheet__foot");
  var cancel = el("button", "btn secondary", "Cancel");
  cancel.type = "button";
  panel.querySelectorAll(".triage-panel__field").forEach(function (field) { body.appendChild(field); });
  body.appendChild(rowField);
  submit.textContent = "Accept";
  foot.appendChild(submit);
  foot.appendChild(cancel);
  dialog.appendChild(head);
  dialog.appendChild(body);
  dialog.appendChild(foot);
  form.appendChild(dialog);

  // The bar's own Accept opens the panel for the ticked rows.
  var open = el("button", "btn", "Accept");
  open.type = "button";
  panel.replaceWith(open);
  var retireAll = actions.querySelector("[data-triage-retire]");
  if (retireAll) { retireAll.textContent = "Retire"; }

  var opener = null;
  function ticked() { return form.querySelectorAll("input[name='ids']:checked").length; }
  function show(rowId, tag, from) {
    opener = from;
    rowField.value = rowId || "";
    var count = ticked();
    title.textContent = rowId ? "Accept " + tag : (count === 1 ? "Accept 1 asset" : "Accept " + count + " assets");
    submit.textContent = rowId || count === 1 ? "Accept" : "Accept " + count;
    dialog.showModal();
    var first = body.querySelector("select");
    if (first) { first.focus(); }
  }
  function hide() {
    dialog.close();
  }
  dialog.addEventListener("close", function () {
    rowField.value = "";
    if (opener && document.contains(opener)) { opener.focus(); }
  });
  close.addEventListener("click", hide);
  cancel.addEventListener("click", hide);
  dialog.addEventListener("click", function (event) { if (event.target === dialog) { hide(); } });

  open.addEventListener("click", function () { show("", "", open); });
  form.querySelectorAll("[data-triage-accept]").forEach(function (button) {
    button.addEventListener("click", function (event) {
      event.preventDefault();
      show(button.value, button.getAttribute("data-triage-accept"), button);
    });
  });
  // The panel's Accept posts the form as an accept, for the row in "row" or for the ticked rows.
  submit.addEventListener("click", function () { submit.setAttribute("formaction", "/discovered/bulk?op=accept"); });

  form.addEventListener("click", function (event) {
    var button = event.target.closest ? event.target.closest("[data-confirm-button]") : null;
    if (button && !window.confirm(button.getAttribute("data-confirm-button"))) {
      event.preventDefault();
    }
  });
})();
