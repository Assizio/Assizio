// Unified single-row and multi-select RBAC-scoped context menus on list views (DDR-033, issue 629).
//
// Triggers: right-click (contextmenu) on a [data-ctx-row] inside [data-context-menu], Shift+F10 / ContextMenu key
// on a focused row, or clicking the quiet trailing [data-ctx-trigger] button.
// Native browser menu is ALWAYS preserved inside inputs/textareas/selects/contenteditable, when text is selected,
// or when Shift is held (Shift+Right-Click). Builds DOM nodes directly; strict CSP; clamped clear of #sidebar and viewport edges.
//
// Pure helpers at the top are exported for Node (tests/test_context_menu_js.py); the rest runs only in a browser.
(function (root) {
  "use strict";

  var NATIVE_TARGET = "input, textarea, select, [contenteditable=''], [contenteditable='true']";

  // Return true only when our custom menu should intercept a contextmenu event.
  function shouldIntercept(opts) {
    if (!opts) { return false; }
    if (opts.shiftKey) { return false; }
    if (opts.isEditableTarget) { return false; }
    if (opts.hasDialogOpen) { return false; }
    if (typeof opts.selectionText === "string" && opts.selectionText.trim().length > 0) { return false; }
    return true;
  }

  // Validate a same-origin navigation URL (no javascript:/data:/external origins).
  function safeActionUrl(href, origin) {
    if (typeof href !== "string" || !href) { return null; }
    var url;
    try { url = new URL(href, origin); } catch (e) { return null; }
    if (url.origin !== origin || url.username || url.password) { return null; }
    return url.pathname + url.search + url.hash;
  }

  // Clamp fixed menu coordinates inside viewport edges and to the right of the desktop sidebar.
  function clampMenuPos(x, y, menuW, menuH, viewW, viewH, sidebarRight) {
    var pad = 8;
    var minX = Math.max(pad, (sidebarRight || 0) > 0 ? sidebarRight + pad : pad);
    var maxX = Math.max(minX, viewW - menuW - pad);
    var maxY = Math.max(pad, viewH - menuH - pad);
    var cx = Math.min(Math.max(x, minX), maxX);
    var cy = Math.min(Math.max(y, pad), maxY);
    return {x: Math.round(cx), y: Math.round(cy)};
  }

  var api = {shouldIntercept: shouldIntercept, safeActionUrl: safeActionUrl, clampMenuPos: clampMenuPos};
  if (typeof module !== "undefined" && module.exports) { module.exports = api; }
  if (typeof document === "undefined") { return; }

  // ------------------------------------------------------------------------------------------- browser part
  var menu = null;
  var activeRow = null;
  var returnFocusTo = null;
  var liveStatus = null;
  var openedAt = 0;

  // Progressive enhancement: reveal quiet trailing triggers only when JS is active.
  document.querySelectorAll("[data-ctx-trigger]").forEach(function (btn) {
    btn.hidden = false;
  });

  function ensureMenu() {
    if (!menu) {
      menu = document.createElement("div");
      menu.id = "aurora-ctx-menu";
      menu.className = "ctx-menu";
      menu.setAttribute("role", "menu");
      menu.setAttribute("aria-label", "Row actions");
      menu.hidden = true;
      document.body.appendChild(menu);
    }
    if (!liveStatus) {
      liveStatus = document.createElement("p");
      liveStatus.className = "visually-hidden";
      liveStatus.setAttribute("aria-live", "polite");
      liveStatus.setAttribute("data-ctx-status", "");
      document.body.appendChild(liveStatus);
    }
    return menu;
  }

  function clear(el) {
    while (el.firstChild) { el.removeChild(el.firstChild); }
  }

  function announce(msg) {
    if (liveStatus) { liveStatus.textContent = msg; }
  }

  function closeMenu(restoreFocus) {
    if (!menu || menu.hidden) { return; }
    menu.hidden = true;
    clear(menu);
    if (activeRow) {
      activeRow.removeAttribute("data-ctx-open");
      activeRow = null;
    }
    var back = returnFocusTo;
    returnFocusTo = null;
    if (restoreFocus && back && document.contains(back) && typeof back.focus === "function") {
      back.focus();
    }
  }

  function addHeading(container, text) {
    var p = document.createElement("div");
    p.className = "ctx-menu__head";
    p.setAttribute("role", "presentation");
    p.textContent = text;
    container.appendChild(p);
  }

  function addDivider(container) {
    var hr = document.createElement("div");
    hr.className = "ctx-menu__sep";
    hr.setAttribute("role", "separator");
    container.appendChild(hr);
  }

  function addItem(container, label, onActivate, danger) {
    var btn = document.createElement("button");
    btn.type = "button";
    btn.className = "ctx-menu__item" + (danger ? " ctx-menu__item--danger" : "");
    btn.setAttribute("role", "menuitem");
    btn.tabIndex = -1;
    btn.textContent = label;
    btn.addEventListener("click", function () {
      closeMenu(false);
      onActivate();
    });
    container.appendChild(btn);
    return btn;
  }

  function copyText(text, label) {
    if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
      navigator.clipboard.writeText(text).then(function () {
        announce(label + " copied.");
      }).catch(function () {
        announce("Could not copy " + label.toLowerCase() + ".");
      });
    } else {
      announce(label + ": " + text);
    }
  }

  function openBulkPopover(form, popoverId) {
    var trigger = form && form.querySelector('button[popovertarget="' + popoverId + '"]');
    if (trigger) {
      trigger.click();
      return;
    }
    var panel = document.getElementById(popoverId);
    if (panel && typeof panel.showPopover === "function") {
      panel.showPopover();
    }
  }

  function selectOnlyRow(form, row) {
    if (!form) { return; }
    var rowBox = row.querySelector("input[name='ids']");
    if (!rowBox) { return; }
    var all = form.querySelectorAll("input[name='ids']");
    all.forEach(function (box) { box.checked = box === rowBox; });
    rowBox.dispatchEvent(new Event("change", {bubbles: true}));
  }

  function buildMultiSelectItems(container, form, checkedCount) {
    addHeading(container, checkedCount + " selected");
    if (form.querySelector('button[popovertarget="bulk-tag-menu"]')) {
      addItem(container, "Bulk add or remove tag", function () { openBulkPopover(form, "bulk-tag-menu"); });
    }
    if (form.querySelector('button[popovertarget="bulk-stage-menu"]')) {
      addItem(container, "Bulk change stage", function () { openBulkPopover(form, "bulk-stage-menu"); });
    }
    var sendBtn = form.querySelector('button[formaction="/send"]');
    if (sendBtn) {
      addItem(container, "Send email", function () { sendBtn.click(); });
    }
    var exportBtn = form.querySelector('button[formaction="/bulk/export"]');
    if (exportBtn) {
      addItem(container, "Export selected CSV", function () { exportBtn.click(); });
    }
    var labelBtn = form.querySelector('button[formaction="/labels"]');
    if (labelBtn) {
      addItem(container, "Print labels", function () { labelBtn.click(); });
    }
    var clearBtn = form.querySelector(".bulk-bar__clear");
    if (clearBtn) {
      addDivider(container);
      addItem(container, "Clear selection", function () { clearBtn.click(); });
    }
  }

  function buildSingleRowItems(container, row, form) {
    var label = (row.getAttribute("data-ctx-label") || "Record").trim();
    var href = safeActionUrl(row.getAttribute("data-ctx-href") || "", location.origin);
    var assetHref = safeActionUrl(row.getAttribute("data-ctx-asset-href") || "", location.origin);
    var quick = row.getAttribute("data-ctx-quick") === "1";
    var copyVal = (row.getAttribute("data-ctx-copy") || "").trim();
    var copyLabel = (row.getAttribute("data-ctx-copy-label") || "tag").trim();
    var explore = safeActionUrl(row.getAttribute("data-ctx-explore") || "", location.origin);
    var blast = safeActionUrl(row.getAttribute("data-ctx-blast") || "", location.origin);
    var edit = safeActionUrl(row.getAttribute("data-ctx-edit") || "", location.origin);
    var canAssign = row.getAttribute("data-ctx-assign") === "1";
    var openCase = safeActionUrl(row.getAttribute("data-ctx-case") || "", location.origin);

    addHeading(container, label);

    var addedPrimary = false;
    if (href && quick && root.AssizioPanels && typeof root.AssizioPanels.openView === "function") {
      addItem(container, "Quick inspect", function () {
        root.AssizioPanels.openView(href, returnFocusTo || row);
      });
      addedPrimary = true;
    }
    if (href) {
      addItem(container, "Open in new tab", function () {
        window.open(href, "_blank", "noopener,noreferrer");
      });
      addItem(container, "Copy link", function () {
        copyText(new URL(href, location.origin).href, "Link");
      });
      addedPrimary = true;
    }
    if (assetHref) {
      addItem(container, "Open asset record", function () {
        window.location.href = assetHref;
      });
      addedPrimary = true;
    }
    if (copyVal) {
      var capCopy = copyLabel.charAt(0).toUpperCase() + copyLabel.slice(1);
      addItem(container, "Copy " + copyLabel, function () {
        copyText(copyVal, capCopy);
      });
      addedPrimary = true;
    }

    if (explore || blast) {
      if (addedPrimary) { addDivider(container); }
      if (explore) {
        addItem(container, "Open in Explorer", function () { window.location.href = explore; });
      }
      if (blast) {
        addItem(container, "Simulate blast radius", function () { window.location.href = blast; });
      }
      addedPrimary = true;
    }

    var hasBulkTag = form && row.querySelector("input[name='ids']") && form.querySelector('button[popovertarget="bulk-tag-menu"]');
    if (edit || canAssign || hasBulkTag || openCase) {
      if (addedPrimary) { addDivider(container); }
      if (hasBulkTag) {
        addItem(container, "Add or remove tag", function () {
          selectOnlyRow(form, row);
          openBulkPopover(form, "bulk-tag-menu");
        });
      }
      if (canAssign && href && root.AssizioPanels && typeof root.AssizioPanels.openView === "function") {
        addItem(container, "Assign owner", function () {
          root.AssizioPanels.openView(href, returnFocusTo || row);
          window.setTimeout(function () {
            var sel = document.getElementById("sheet-assign-owner");
            if (sel && !sel.closest("[hidden]")) { sel.focus(); }
          }, 250);
        });
      }
      if (edit) {
        addItem(container, "Edit record", function () { window.location.href = edit; });
      }
      if (openCase) {
        addItem(container, "Open cases", function () { window.location.href = openCase; });
      }
    }
  }

  function openMenuFor(row, clientX, clientY, triggerEl) {
    var el = ensureMenu();
    closeMenu(false);

    var form = row.closest("form.bulk-form");
    var rowBox = row.querySelector("input[name='ids']");
    var checked = form ? form.querySelectorAll("input[name='ids']:checked") : [];
    var multi = form && rowBox && rowBox.checked && checked.length >= 2;

    if (multi) {
      buildMultiSelectItems(el, form, checked.length);
    } else {
      buildSingleRowItems(el, row, form);
    }

    var items = el.querySelectorAll('[role="menuitem"]');
    if (!items.length) { return; }

    activeRow = row;
    activeRow.setAttribute("data-ctx-open", "1");
    returnFocusTo = triggerEl || row.querySelector("[data-ctx-trigger]") || row.querySelector("a[href]") || row;

    el.hidden = false;
    var rect = el.getBoundingClientRect();
    var sidebar = document.getElementById("sidebar");
    var sidebarRight = 0;
    if (sidebar && window.innerWidth >= 1024) {
      var sRect = sidebar.getBoundingClientRect();
      if (sRect.width > 0 && sRect.right > 0 && sRect.left <= 0) {
        sidebarRight = sRect.right;
      }
    }
    var pos = clampMenuPos(clientX, clientY, rect.width || 220, rect.height || 180, window.innerWidth, window.innerHeight, sidebarRight);
    el.style.setProperty("--ctx-x", pos.x + "px");
    el.style.setProperty("--ctx-y", pos.y + "px");
    openedAt = Date.now();
    try { items[0].focus({preventScroll: true}); } catch (e) { items[0].focus(); }
  }

  // Right-click on any [data-ctx-row] inside [data-context-menu]
  document.addEventListener("contextmenu", function (event) {
    var row = event.target && event.target.closest && event.target.closest("[data-context-menu] [data-ctx-row]");
    if (!row) { return; }
    var sel = window.getSelection ? window.getSelection().toString() : "";
    var ok = shouldIntercept({
      shiftKey: event.shiftKey,
      isEditableTarget: !!(event.target.closest && event.target.closest(NATIVE_TARGET)),
      hasDialogOpen: !!document.querySelector("dialog[open]"),
      selectionText: sel,
    });
    if (!ok) { return; }
    event.preventDefault();
    openMenuFor(row, event.clientX, event.clientY, event.target.closest("a, button") || row);
  });

  // Quiet trailing trigger button click
  document.addEventListener("click", function (event) {
    var trigger = event.target && event.target.closest && event.target.closest("[data-ctx-trigger]");
    if (trigger) {
      var row = trigger.closest("[data-ctx-row]");
      if (!row) { return; }
      event.preventDefault();
      event.stopPropagation();
      if (menu && !menu.hidden && activeRow === row) {
        closeMenu(true);
        return;
      }
      var box = trigger.getBoundingClientRect();
      openMenuFor(row, box.left, box.bottom + 4, trigger);
      return;
    }
    if (menu && !menu.hidden && !menu.contains(event.target)) {
      closeMenu(false);
    }
  });

  // Keyboard: Shift+F10 / ContextMenu on a row, plus Arrow/Home/End/Escape/Tab inside open menu
  document.addEventListener("keydown", function (event) {
    if (menu && !menu.hidden) {
      var items = Array.prototype.slice.call(menu.querySelectorAll('[role="menuitem"]'));
      var idx = items.indexOf(document.activeElement);
      if (event.key === "Escape") {
        event.preventDefault();
        event.stopImmediatePropagation();
        closeMenu(true);
        return;
      }
      if (event.key === "Tab") {
        closeMenu(false);
        return;
      }
      if (event.key === "ArrowDown" && items.length) {
        event.preventDefault();
        items[(idx + 1 + items.length) % items.length].focus();
        return;
      }
      if (event.key === "ArrowUp" && items.length) {
        event.preventDefault();
        items[(idx - 1 + items.length) % items.length].focus();
        return;
      }
      if (event.key === "Home" && items.length) {
        event.preventDefault();
        items[0].focus();
        return;
      }
      if (event.key === "End" && items.length) {
        event.preventDefault();
        items[items.length - 1].focus();
        return;
      }
    }

    if ((event.key === "F10" && event.shiftKey) || event.key === "ContextMenu") {
      var active = document.activeElement;
      var row = active && active.closest && active.closest("[data-context-menu] [data-ctx-row]");
      if (!row || document.querySelector("dialog[open]")) { return; }
      event.preventDefault();
      var anchor = (active && active.getBoundingClientRect) ? active.getBoundingClientRect() : row.getBoundingClientRect();
      openMenuFor(row, anchor.left + 16, anchor.bottom + 4, active);
    }
  });

  window.addEventListener("scroll", function () {
    if (Date.now() - openedAt < 120) { return; }
    closeMenu(false);
  }, {passive: true});
  window.addEventListener("resize", function () { closeMenu(false); }, {passive: true});
})(typeof window !== "undefined" ? window : this);
