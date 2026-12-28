// Selection on the lists (X3, docs/NOTES-NOTIFY-SPEC.md X3; 3.0.0, DESIGN.md section 8). Progressive: with script off
// the bulk bar sits above the table with "Select all on this page" and "Update selection", which work on the server.
// With script on the bar floats at the foot of the window only while something is ticked, says how many, and a box in
// the table's heading ticks and unticks the whole page.
(function () {
  "use strict";
  var all = document.getElementById("select-page");
  var bar = document.querySelector(".bulk-bar");
  if (!all || !bar) {
    return;
  }
  var form = bar.closest("form");
  var boxes = function () { return form.querySelectorAll("input[name='ids']"); };
  var allMatching = !!form.querySelector("input[type='hidden'][name='all_matching']");
  var state = bar.querySelector(".bulk-bar__state");

  // The heading box: one per table, labelled, in step with the page box in the bar.
  var head = form.querySelector("th.c-select");
  var headBox = null;
  if (head) {
    headBox = document.createElement("input");
    headBox.type = "checkbox";
    headBox.id = "select-page-head";
    headBox.setAttribute("aria-label", "Select every row on this page");
    // The label is the 24 px target around the box (issue 878); the box keeps the name and the one Tab stop.
    var headLabel = document.createElement("label");
    headLabel.appendChild(headBox);
    head.textContent = "";
    head.appendChild(headLabel);
  }

  function update() {
    var list = boxes();
    var ticked = 0;
    for (var i = 0; i < list.length; i++) { if (list[i].checked) { ticked += 1; } }
    var every = list.length > 0 && ticked === list.length;
    all.checked = every;
    if (headBox) {
      headBox.checked = every;
      headBox.indeterminate = ticked > 0 && !every;
    }
    var shown = ticked > 0 || allMatching;
    if (!shown) {
      bar.querySelectorAll(".control-popover[popover]").forEach(function (panel) {
        if (panel.matches && panel.matches(":popover-open") && panel.hidePopover) {
          panel.hidePopover();
        }
      });
    }
    bar.classList.toggle("is-open", shown);
    if (state) {
      state.textContent = allMatching ? state.textContent : (ticked === 1 ? "1 selected" : ticked + " selected");
    }
  }
  function setAll(on) {
    var list = boxes();
    for (var i = 0; i < list.length; i++) { list[i].checked = on; }
    update();
  }
  all.addEventListener("change", function () { setAll(all.checked); });
  if (headBox) { headBox.addEventListener("change", function () { setAll(headBox.checked); }); }
  form.addEventListener("change", function (event) {
    if (event.target && event.target.name === "ids") { update(); }
  });

  // Clear: unticks everything (and leaves "all matching" by reloading without it).
  var clear = document.createElement("button");
  clear.type = "button";
  clear.className = "icon-btn bulk-bar__clear";
  var NS = "http://www.w3.org/2000/svg";
  var svg = document.createElementNS(NS, "svg");
  svg.setAttribute("class", "i");
  svg.setAttribute("aria-hidden", "true");
  var use = document.createElementNS(NS, "use");
  use.setAttribute("href", "/static/icons/sprite.svg#i-x");
  svg.appendChild(use);
  var clearText = document.createElement("span");
  clearText.className = "visually-hidden";
  clearText.textContent = "Clear the selection";
  clear.appendChild(svg);
  clear.appendChild(clearText);
  clear.addEventListener("click", function () {
    if (allMatching) { window.location.href = form.getAttribute("action") || window.location.pathname; return; }
    setAll(false);
    if (headBox) { headBox.focus(); }
  });
  bar.appendChild(clear);
  bar.classList.add("is-floating");
  update();
  // Enable open/close transitions only after initial hydration paints so 0-selected loads never flash.
  if (window.requestAnimationFrame) {
    window.requestAnimationFrame(function () {
      window.requestAnimationFrame(function () {
        bar.classList.add("is-ready");
      });
    });
  } else {
    bar.classList.add("is-ready");
  }
})();
