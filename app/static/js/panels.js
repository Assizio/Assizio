// Panels that slide in from the side (2.40.0, FINAL; docs/SIDE-PANELS-SPEC.md, design calls 1 to 15).
//
// Quick views: a plain left click on a record link inside a list marked data-quick-views="<kind>" opens the
// record's summary in dialog.sheet#sheet. The summary is taken from the record's own page, fetched from the link's
// own address with redirect: "manual", parsed with DOMParser and copied in with importNode after the copy is
// cleaned (no scripts, styles, forms, event attributes or script URLs; ids prefixed). A redirect (an ended session),
// an unexpected status or a page with no summary sends the whole window to the record's address. History: opening
// pushes the record's address, a record link inside the panel replaces it, Back closes, and Close, Escape and the
// backdrop go back one step. Short forms (the quick-add forms) open through AssizioPanels.openForm: they push an
// entry with the same address, so Back closes them too.
//
// The pure helpers at the top are exported for Node (tests/test_panels_js.py); the rest runs only in a browser.
(function (root) {
  "use strict";

  var KINDS = ["assets", "people", "contracts", "suppliers", "requests"];
  var RECORD = /^\/(assets|people|contracts|suppliers|requests)\/([0-9]{1,10})$/;
  // Elements a summary copy loses before it is inserted (design call 7).
  var DROP_TAGS = ["script", "style", "link", "meta", "base", "iframe", "object", "embed", "frame", "frameset",
                   "template", "noscript", "form"];
  var URL_ATTRS = ["href", "src", "action", "formaction", "xlink:href"];
  var REF_ATTRS = ["for", "aria-labelledby", "aria-describedby", "aria-controls", "headers", "list"];
  var ID_PREFIX = "sheet-";

  // The record kind of a path such as "/assets/12", or null.
  function kindOf(path) {
    var match = RECORD.exec(typeof path === "string" ? path : "");
    return match ? match[1] : null;
  }

  // The record path an href points at: same origin, exactly /<kind>/<id>, no query or fragment. Otherwise null.
  function recordPath(href, origin) {
    if (typeof href !== "string" || !href) { return null; }
    var url;
    try { url = new URL(href, origin); } catch (e) { return null; }
    if (url.origin !== origin || url.search || url.hash || url.username || url.password) { return null; }
    return kindOf(url.pathname) ? url.pathname : null;
  }

  // True when href is exactly the edit page of the record at path, on the same origin.
  function editPathFor(path, href, origin) {
    if (!kindOf(path) || typeof href !== "string") { return false; }
    var url;
    try { url = new URL(href, origin); } catch (e) { return false; }
    return url.origin === origin && !url.search && !url.hash && url.pathname === path + "/edit";
  }

  // What to do with a fetch response: "content" (200), "refused" (403), "missing" (404), otherwise "page" (send
  // the whole window to the record's address): an opaque redirect, any other status.
  function classify(response) {
    if (!response || response.type === "opaqueredirect") { return "page"; }
    if (response.status === 200) { return "content"; }
    if (response.status === 403) { return "refused"; }
    if (response.status === 404) { return "missing"; }
    return "page";
  }

  // Whether an attribute may stay on a summary copy (design call 7).
  function keepAttribute(name, value) {
    var lower = String(name || "").toLowerCase();
    if (!lower || lower.indexOf("on") === 0 || lower === "style" || lower === "srcdoc") { return false; }
    if (URL_ATTRS.indexOf(lower) !== -1) {
      // Browsers ignore spaces and control characters inside a scheme, so compare without them.
      var squeezed = String(value || "").replace(/[\u0000-\u0020\u007f]+/g, "").toLowerCase();
      if (/^(javascript|data|vbscript):/.test(squeezed)) { return false; }
    }
    return true;
  }

  // True when href is an allow-listed Explorer URL on the same origin (DDR-031).
  var EXPLORE = /^\/explore\/(asset|person|contract|supplier|business_service|business_app)\/([0-9]{1,10})$/;
  function explorePathFor(href, origin) {
    if (typeof href !== "string" || !href) { return null; }
    var url;
    try { url = new URL(href, origin); } catch (e) { return null; }
    if (url.origin !== origin || url.username || url.password) { return null; }
    return EXPLORE.test(url.pathname) ? url.pathname : null;
  }

  // True when action is the exact quick-owner endpoint for an opened /assets/<id> record (DDR-031).
  function assignPathFor(path, action, origin) {
    if (kindOf(path) !== "assets" || typeof action !== "string" || !action) { return false; }
    var url;
    try { url = new URL(action, origin); } catch (e) { return false; }
    return url.origin === origin && !url.search && !url.hash && url.pathname === path + "/quick-owner";
  }

  // "view" or "form" for a history state this script wrote, otherwise null.
  function sheetState(state) {
    if (state && typeof state === "object" && (state.sheet === "view" || state.sheet === "form")) { return state.sheet; }
    return null;
  }

  var api = {kindOf: kindOf, recordPath: recordPath, editPathFor: editPathFor, explorePathFor: explorePathFor,
             assignPathFor: assignPathFor, classify: classify, keepAttribute: keepAttribute, sheetState: sheetState,
             DROP_TAGS: DROP_TAGS, KINDS: KINDS};
  if (typeof module !== "undefined" && module.exports) { module.exports = api; }
  if (typeof document === "undefined") { return; }

  // ------------------------------------------------------------------------------------------- browser part
  var supported = !!(window.history && history.pushState && window.fetch && window.DOMParser && window.URL);
  var shell = document.getElementById("sheet");
  if (shell && typeof shell.showModal !== "function") { shell = null; }
  var title = shell && shell.querySelector("[data-sheet-title]");
  var purpose = shell && shell.querySelector("[data-sheet-purpose]");
  var body = shell && shell.querySelector("[data-sheet-body]");
  var full = shell && shell.querySelector("[data-sheet-full]");
  var footEnd = shell && shell.querySelector("[data-sheet-actions]");
  var assignForm = shell && shell.querySelector("[data-sheet-assign]");
  var assignSelect = assignForm && assignForm.querySelector("[data-sheet-assign-select]");
  var assignSubmit = assignForm && assignForm.querySelector("[data-sheet-assign-submit]");
  var assignStatus = assignForm && assignForm.querySelector("[data-sheet-assign-status]");
  var cachedOwners = null;
  var request = 0;

  function text(selector) {
    var el = shell.querySelector(selector);
    return el ? el.textContent.trim() : "";
  }
  function clear(el) { while (el.firstChild) { el.removeChild(el.firstChild); } }
  function note(message) {
    clear(body);
    var p = document.createElement("p");
    p.className = "sheet__note";
    p.textContent = message;
    body.appendChild(p);
  }
  function closeMenus() {
    document.querySelectorAll("details.menu[open], details[data-builder-menu][open]").forEach(function (menu) { menu.open = false; });
  }
  function prefixList(value) {
    return value.split(/\s+/).filter(Boolean).map(function (id) { return ID_PREFIX + id; }).join(" ");
  }

  // Clean a copy of a summary element before it joins the page. Returns false when the copy itself must go.
  function sanitise(node) {
    if (DROP_TAGS.indexOf(node.tagName.toLowerCase()) !== -1) { return false; }
    DROP_TAGS.forEach(function (tag) {
      Array.prototype.slice.call(node.querySelectorAll(tag)).forEach(function (el) { el.remove(); });
    });
    if (node.matches("header.record")) {
      Array.prototype.slice.call(node.querySelectorAll(".actions")).forEach(function (el) { el.remove(); });
    }
    var all = [node].concat(Array.prototype.slice.call(node.querySelectorAll("*")));
    all.forEach(function (el) {
      Array.prototype.slice.call(el.attributes).forEach(function (attr) {
        if (!keepAttribute(attr.name, attr.value)) { el.removeAttribute(attr.name); }
      });
      if (el.id) { el.id = ID_PREFIX + el.id; }
      REF_ATTRS.forEach(function (name) {
        var value = el.getAttribute(name);
        if (value) { el.setAttribute(name, prefixList(value)); }
      });
      var href = el.getAttribute("href");
      if (href && href.charAt(0) === "#" && href.length > 1) { el.setAttribute("href", "#" + ID_PREFIX + href.slice(1)); }
    });
    // The page behind keeps the only h1.
    Array.prototype.slice.call(node.querySelectorAll("h1")).forEach(function (h1) {
      var h2 = document.createElement("h2");
      if (h1.className) { h2.className = h1.className; }
      while (h1.firstChild) { h2.appendChild(h1.firstChild); }
      h1.replaceWith(h2);
    });
    return true;
  }

  // The summary of a fetched record page: its record header and curated [data-triage-summary] (falling back to
  // [data-panel-summary]), in page order.
  function summaryOf(doc) {
    var main = doc.querySelector("main");
    if (!main) { return []; }
    var triage = main.querySelector("[data-triage-summary]");
    var marked = triage ? [triage] : Array.prototype.slice.call(main.querySelectorAll("[data-panel-summary]"));
    var header = main.querySelector("header.record");
    var parts = marked.slice();
    if (header && !marked.some(function (el) { return el === header || el.contains(header); })) { parts.push(header); }
    parts = parts.filter(function (el) {
      return !parts.some(function (other) { return other !== el && other.contains(el); });
    });
    parts.sort(function (a, b) { return a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING ? -1 : 1; });
    return parts;
  }

  // The record's own edit link, rebuilt as a new element, when the fetched page offered one.
  function editLinkOf(doc, path) {
    var found = null;
    Array.prototype.forEach.call(doc.querySelectorAll("main header.record .actions a[href]"), function (link) {
      if (!found && editPathFor(path, link.getAttribute("href"), location.origin)) { found = link; }
    });
    if (!found) { return null; }
    var link = document.createElement("a");
    link.className = "btn";
    link.href = path + "/edit";
    link.textContent = found.textContent.trim() || "Edit";
    return link;
  }

  // Allow-listed Explore in Graph link when the fetched record declares data-explore-href (DDR-031).
  function exploreLinkOf(doc) {
    var holder = doc.querySelector("main [data-explore-href]");
    if (!holder) { return null; }
    var safe = explorePathFor(holder.getAttribute("data-explore-href"), location.origin);
    if (!safe) { return null; }
    var link = document.createElement("a");
    link.className = "btn secondary";
    link.href = safe;
    link.setAttribute("data-sheet-explore", "");
    link.textContent = "Explore in Graph";
    return link;
  }

  function populateOwnerSelect(owners, currentId) {
    if (!assignSelect) { return; }
    clear(assignSelect);
    var blank = document.createElement("option");
    blank.value = "";
    blank.textContent = "Unassigned";
    assignSelect.appendChild(blank);
    owners.forEach(function (item) {
      var opt = document.createElement("option");
      opt.value = String(item.id);
      opt.textContent = item.name;
      if (String(item.id) === String(currentId || "")) { opt.selected = true; }
      assignSelect.appendChild(opt);
    });
  }

  function resetAssign() {
    if (!assignForm) { return; }
    assignForm.hidden = true;
    assignForm.removeAttribute("data-current-path");
    if (assignStatus) { assignStatus.textContent = ""; }
  }

  function configureAssign(doc, path) {
    resetAssign();
    if (!assignForm || !assignSelect) { return; }
    var triage = doc.querySelector("main [data-triage-summary][data-can-assign='1']");
    if (!triage) { return; }
    var action = triage.getAttribute("data-assign-action") || "";
    if (!assignPathFor(path, action, location.origin)) { return; }
    var currentId = triage.getAttribute("data-current-owner-id") || "";
    assignForm.action = action;
    assignForm.setAttribute("data-current-path", path);
    assignForm.hidden = false;
    if (cachedOwners) {
      populateOwnerSelect(cachedOwners, currentId);
      return;
    }
    fetch("/assets/quick-owners", {credentials: "same-origin", headers: {Accept: "application/json"}, cache: "no-store"})
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (data) {
        if (!data || !Array.isArray(data.owners)) { assignForm.hidden = true; return; }
        cachedOwners = data.owners;
        if (assignForm.getAttribute("data-current-path") === path) {
          populateOwnerSelect(cachedOwners, currentId);
        }
      })
      .catch(function () { assignForm.hidden = true; });
  }

  function leaveTo(path) { window.location.replace(path); }

  function load(path) {
    var mine = ++request;
    var kind = kindOf(path);
    title.textContent = text('[data-sheet-kind="' + kind + '"]') || title.textContent;
    full.href = path;
    clear(footEnd);
    resetAssign();
    note(text('[data-sheet-msg="loading"]'));
    body.setAttribute("aria-busy", "true");
    fetch(path, {credentials: "same-origin", headers: {Accept: "text/html"}, redirect: "manual", cache: "no-store"})
      .then(function (response) {
        if (mine !== request) { return; }
        var what = classify(response);
        if (what === "refused" || what === "missing") {
          body.removeAttribute("aria-busy");
          note(text('[data-sheet-msg="' + what + '"]'));
          return;
        }
        if (what !== "content") { leaveTo(path); return; }
        return response.text().then(function (html) {
          if (mine !== request) { return; }
          var doc = new DOMParser().parseFromString(html, "text/html");
          var parts = summaryOf(doc);
          if (!parts.length) { leaveTo(path); return; }
          clear(body);
          parts.forEach(function (part) {
            var copy = document.importNode(part, true);
            if (copy.hasAttribute && copy.hasAttribute("data-triage-summary")) { copy.removeAttribute("hidden"); }
            if (sanitise(copy)) { body.appendChild(copy); }
          });
          var explore = exploreLinkOf(doc);
          if (explore) { footEnd.appendChild(explore); }
          var edit = editLinkOf(doc, path);
          if (edit) { footEnd.appendChild(edit); }
          configureAssign(doc, path);
          body.removeAttribute("aria-busy");
          body.scrollTop = 0;
        });
      })
      .catch(function () { if (mine === request) { leaveTo(path); } });
  }

  if (assignForm && assignSelect) {
    assignForm.addEventListener("submit", function (event) {
      event.preventDefault();
      if (assignForm.hasAttribute("data-submitting")) { return; }
      var path = assignForm.getAttribute("data-current-path") || "";
      if (!assignPathFor(path, assignForm.action, location.origin)) { return; }
      assignForm.setAttribute("data-submitting", "");
      if (assignSubmit) { assignSubmit.disabled = true; }
      if (assignStatus) { assignStatus.textContent = "Saving owner..."; }
      var payload = new URLSearchParams();
      new FormData(assignForm).forEach(function (val, key) { payload.append(key, String(val)); });
      fetch(assignForm.action, {
        method: "POST",
        credentials: "same-origin",
        headers: {Accept: "application/json", "Content-Type": "application/x-www-form-urlencoded"},
        body: payload.toString(),
      })
        .then(function (r) { return r.json().then(function (d) { return {ok: r.ok, data: d}; }); })
        .then(function (res) {
          if (!res.ok || !res.data || !res.data.ok) {
            if (assignStatus) { assignStatus.textContent = (res.data && res.data.error) || "Could not update owner."; }
            return;
          }
          var ownerCell = body.querySelector("[data-triage-owner]");
          if (ownerCell) { ownerCell.textContent = res.data.owner_name; }
          var rowLink = document.querySelector('table.list a[href="' + path + '"]');
          var row = rowLink && rowLink.closest("tr");
          var listOwner = row && row.querySelector("td.c-user");
          if (listOwner) {
            clear(listOwner);
            var b = document.createElement("b");
            b.textContent = res.data.owner_name;
            listOwner.appendChild(b);
          }
          if (assignStatus) { assignStatus.textContent = "Owner updated to " + res.data.owner_name + "."; }
        })
        .catch(function () {
          if (assignStatus) { assignStatus.textContent = "Could not update owner."; }
        })
        .finally(function () {
          assignForm.removeAttribute("data-submitting");
          if (assignSubmit) { assignSubmit.disabled = false; }
        });
    });
  }

  function show(dialog) {
    if (!dialog.open) { dialog.showModal(); }
  }

  // Every way a panel closes meets here. Back already moved history; anything else goes back one step when the
  // current entry is the panel's own, so history never keeps a dead panel entry.
  function wire(dialog, kind) {
    if (dialog.__panelKind) { return; }
    dialog.__panelKind = kind;
    dialog.addEventListener("close", function () {
      var fromHistory = dialog.__fromHistory;
      dialog.__fromHistory = false;
      if (kind === "view") { request++; }
      if (!fromHistory && sheetState(history.state) === kind) { history.back(); }
      var back = dialog.__trigger;
      dialog.__trigger = null;
      if (back && document.contains(back) && typeof back.focus === "function") { back.focus(); }
    });
  }

  function openView(path, trigger) {
    closeMenus();
    shell.__trigger = trigger;
    history.pushState({sheet: "view", path: path}, "", path);
    show(shell);
    load(path);
    title.focus();
  }

  if (shell && title && purpose && body && full && footEnd && supported) {
    wire(shell, "view");
    // A click on the backdrop closes a quick view (it holds nothing to lose).
    shell.addEventListener("click", function (event) { if (event.target === shell) { shell.close(); } });
    var closer = shell.querySelector("[data-sheet-close]");
    if (closer) { closer.addEventListener("click", function () { shell.close(); }); }

    document.addEventListener("click", function (event) {
      if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) { return; }
      var link = event.target.closest && event.target.closest("a[href]");
      if (!link || link.hasAttribute("download") || (link.target && link.target !== "_self")) { return; }
      var path = recordPath(link.getAttribute("href"), location.origin);
      if (!path) { return; }
      if (shell.contains(link)) {
        if (link.hasAttribute("data-sheet-full")) { return; }   // Open full page is an ordinary link
        event.preventDefault();
        history.replaceState({sheet: "view", path: path}, "", path);
        load(path);
        title.focus();
        return;
      }
      var list = link.closest("[data-quick-views]");
      if (!list || kindOf(path) !== list.getAttribute("data-quick-views")) { return; }
      if (document.querySelector("dialog[open]")) { return; }
      event.preventDefault();
      openView(path, link);
    });
  }

  if (supported) {
    window.addEventListener("popstate", function (event) {
      var open = document.querySelector("dialog.sheet[open]");
      if (open) {
        open.__fromHistory = true;
        open.close();
        return;
      }
      // Forward onto a closed quick view's entry opens it again; nothing is pushed.
      var state = event.state;
      if (shell && sheetState(state) === "view" && kindOf(state.path) && location.pathname === state.path &&
          !document.querySelector("dialog[open]")) {
        show(shell);
        load(state.path);
        title.focus();
      }
    });
    // A page restored from the back-forward cache with a panel still open closes it quietly.
    window.addEventListener("pageshow", function (event) {
      if (!event.persisted) { return; }
      document.querySelectorAll("dialog.sheet[open]").forEach(function (dialog) {
        if (sheetState(history.state) !== dialog.__panelKind) {
          dialog.__fromHistory = true;
          dialog.close();
        }
      });
    });
  }

  // Tab and Shift+Tab wrap inside an open panel (APG dialog pattern). showModal makes the page inert, but Chromium
  // still lets Tab leave the last control for the browser's own UI, so the wrap is done here.
  var TABBABLE = 'a[href], button:not([disabled]), input:not([disabled]):not([type="hidden"]), select:not([disabled]), ' +
                 'textarea:not([disabled]), summary, [tabindex]:not([tabindex="-1"])';
  function tabbables(dialog) {
    return Array.prototype.filter.call(dialog.querySelectorAll(TABBABLE), function (el) {
      return !el.closest("[hidden]") && !el.closest(".field-hidden") && el.getClientRects().length > 0;
    });
  }
  document.addEventListener("keydown", function (event) {
    if (event.key !== "Tab" || event.altKey || event.ctrlKey || event.metaKey) { return; }
    var dialog = document.querySelector("dialog.sheet[open]");
    if (!dialog) { return; }
    var stops = tabbables(dialog);
    if (!stops.length) { event.preventDefault(); return; }
    var first = stops[0];
    var last = stops[stops.length - 1];
    var active = document.activeElement;
    var inside = dialog.contains(active);
    if (event.shiftKey && (!inside || active === first || stops.indexOf(active) === -1 && active === dialog.querySelector("[data-sheet-title]"))) {
      event.preventDefault();
      last.focus();
    } else if (!event.shiftKey && (!inside || active === last)) {
      event.preventDefault();
      first.focus();
    }
  });

  // Short forms (design calls 10, 13 and 14): the same address, Back closes, no click-to-close on the backdrop.
  root.AssizioPanels = {
    openView: function (path, trigger) {
      if (shell && title && purpose && body && full && footEnd && supported && recordPath(path, location.origin)) {
        openView(path, trigger || null);
      } else if (path) {
        window.location.href = path;
      }
    },
    openForm: function (dialog, trigger) {
      closeMenus();
      dialog.__trigger = trigger || null;
      if (supported) {
        wire(dialog, "form");
        history.pushState({sheet: "form"}, "");
      }
      show(dialog);
    }
  };
})(typeof window !== "undefined" ? window : this);
