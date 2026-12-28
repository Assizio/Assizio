/* Dashboard settings (issue 325, 3.1.0): the preview of Home's tiles. Without this file each tile's menu item is a
   submit button of the layout form, so a move, a size or a removal saves at once. With it, the menu, dragging and
   the arrow keys on a tile's grip change the preview in the page; the form's hidden fields follow, and Save posts
   the whole layout once. */
(function () {
  "use strict";
  var form = document.querySelector("[data-dash-layout]");
  var list = form && form.querySelector("[data-dash-list]");
  if (!list) { return; }
  var order = form.querySelector("[data-dash-order]");
  var status = form.querySelector("[data-dash-status]");
  var dirty = false;
  var dragging = null;
  var before = "";

  function tiles() { return Array.prototype.slice.call(list.children); }
  function name(tile) { return tile.getAttribute("data-name"); }

  function sync(words) {
    var all = tiles();
    order.value = all.map(function (tile) { return tile.getAttribute("data-index"); }).join(",");
    all.forEach(function (tile, pos) {
      tile.querySelector('[data-dash-op="up"]').disabled = pos === 0;
      tile.querySelector('[data-dash-op="down"]').disabled = pos === all.length - 1;
      var size = tile.querySelector("[data-dash-size]").value;
      tile.classList.toggle("dash-ptile--wide", size === "wide");
      tile.classList.toggle("dash-ptile--normal", size !== "wide");
      tile.querySelector('[data-dash-op="wide"]').setAttribute("aria-pressed", String(size === "wide"));
      tile.querySelector('[data-dash-op="normal"]').setAttribute("aria-pressed", String(size !== "wide"));
      tile.querySelector("[data-dash-size-label]").textContent = size === "wide" ? "wide" : "normal width";
    });
    dirty = true;
    status.textContent = (words ? words + " " : "") + "Save to keep your changes.";
  }

  function move(tile, delta) {
    var all = tiles();
    var pos = all.indexOf(tile) + delta;
    if (pos < 0 || pos >= all.length) { return false; }
    if (delta < 0) { list.insertBefore(tile, all[pos]); } else { list.insertBefore(tile, all[pos].nextSibling); }
    return true;
  }

  function closeMenu(tile) {
    var menu = tile.querySelector("details.menu");
    if (menu) { menu.open = false; }
  }

  // Each tile's menu: done in the page rather than posted.
  list.addEventListener("click", function (event) {
    var button = event.target.closest && event.target.closest("[data-dash-op]");
    if (!button || button.disabled) { return; }
    event.preventDefault();
    var tile = button.closest(".dash-ptile");
    var op = button.getAttribute("data-dash-op");
    closeMenu(tile);
    if (op === "remove") {
      var next = tile.nextElementSibling || tile.previousElementSibling;
      tile.remove();
      sync("Removed " + name(tile) + ".");
      var focus = next ? next.querySelector("[data-dash-grip]") : form.querySelector("[data-dash-save]");
      if (focus) { focus.focus(); }
      return;
    }
    if (op === "up" || op === "down") {
      move(tile, op === "up" ? -1 : 1);
      sync("Moved " + name(tile) + (op === "up" ? " earlier." : " later."));
    } else {
      tile.querySelector("[data-dash-size]").value = op;
      sync("Made " + name(tile) + (op === "wide" ? " wide." : " normal width."));
    }
    tile.querySelector("[data-dash-grip]").focus();
  });

  // The grip: arrow keys move the tile; dragging the tile moves it too.
  tiles().forEach(function (tile) {
    var grip = tile.querySelector("[data-dash-grip]");
    grip.hidden = false;
    tile.setAttribute("draggable", "true");
    grip.addEventListener("keydown", function (event) {
      var delta = { ArrowUp: -1, ArrowLeft: -1, ArrowDown: 1, ArrowRight: 1 }[event.key];
      if (!delta) { return; }
      event.preventDefault();
      if (move(tile, delta)) {
        sync("Moved " + name(tile) + (delta < 0 ? " earlier." : " later."));
        grip.focus();
      }
    });
  });

  list.addEventListener("dragstart", function (event) {
    dragging = event.target.closest && event.target.closest(".dash-ptile");
    if (!dragging) { return; }
    before = order.value;
    dragging.classList.add("is-dragging");
    event.dataTransfer.effectAllowed = "move";
    event.dataTransfer.setData("text/plain", dragging.getAttribute("data-index"));
  });
  list.addEventListener("dragover", function (event) {
    if (!dragging) { return; }
    event.preventDefault();
    var over = event.target.closest && event.target.closest(".dash-ptile");
    if (!over || over === dragging) { return; }
    var box = over.getBoundingClientRect();
    // A wide tile fills its row, so up or down decides; side by side, left or right decides.
    var first = box.width > list.clientWidth * 0.75 ? event.clientY < box.top + box.height / 2
                                                     : event.clientX < box.left + box.width / 2;
    list.insertBefore(dragging, first ? over : over.nextSibling);
  });
  list.addEventListener("drop", function (event) { if (dragging) { event.preventDefault(); } });
  list.addEventListener("dragend", function () {
    if (!dragging) { return; }
    dragging.classList.remove("is-dragging");
    var now = tiles().map(function (tile) { return tile.getAttribute("data-index"); }).join(",");
    if (now !== before) { sync("Moved " + name(dragging) + "."); }
    dragging = null;
  });

  // Leaving with unsaved changes asks first; saving does not.
  form.addEventListener("submit", function () { dirty = false; });
  window.addEventListener("beforeunload", function (event) {
    if (dirty) { event.preventDefault(); event.returnValue = ""; }
  });
})();
