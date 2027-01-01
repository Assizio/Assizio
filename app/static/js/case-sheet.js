// DDR-039: the short case forms on the Suggestions page, opened in place.
//
// Update case, Record ticket update and Dismiss are ordinary links to short pages of their own
// (GET /suggestions/inbox/{id}/{form}); that is what happens without script. With script a
// plain left click fetches that page (same origin, redirect "manual") and copies the relevant forms:
//   a[data-case-sheet="row"] (Update case, Dismiss): into a strip under the row's buttons, one open at a time.
//     Cancel or Escape closes it and focus returns to the link (or to the More button that held it).
//   a[data-case-sheet] (Record ticket update, six fields): into dialog#case-sheet through AssizioPanels.openForm.
// The form posts as before and the server redirects back to the list. Anything unexpected follows the link.
(function () {
  "use strict";
  if (typeof window.fetch !== "function" || typeof DOMParser === "undefined") { return; }
  var dialog = document.getElementById("case-sheet");
  var title = dialog && dialog.querySelector("[data-case-sheet-title]");
  var body = dialog && dialog.querySelector("[data-case-sheet-body]");
  var subtitle = dialog && dialog.querySelector("[data-case-sheet-purpose]");
  var closer = dialog && dialog.querySelector("[data-sheet-close]");
  if (closer) { closer.addEventListener("click", function () { dialog.close(); }); }
  var openStrip = null;

  function sameOrigin(href) {
    try { return new URL(href, location.href).origin === location.origin; } catch (e) { return false; }
  }

  function fetchForm(href) {
    return fetch(href, {credentials: "same-origin", headers: {Accept: "text/html"}, redirect: "manual", cache: "no-store"})
      .then(function (response) {
        if (response.type === "opaqueredirect" || !response.ok) { throw new Error("leave"); }
        return response.text();
      })
      .then(function (html) {
        var doc = new DOMParser().parseFromString(html, "text/html");
        var form = doc.querySelector("main .sugg-page form[method='post']");
        if (!form) { throw new Error("leave"); }
        return {doc: doc, form: document.importNode(form, true)};
      });
  }

  function closeStrip(focus) {
    if (!openStrip) { return; }
    var strip = openStrip;
    openStrip = null;
    strip.trigger.setAttribute("aria-expanded", "false");
    strip.node.remove();
    if (focus && document.contains(strip.back)) { strip.back.focus(); }
  }

  function inRow(link, trigger) {
    var row = link.closest(".sugg-row");
    var actions = row && row.querySelector(".sugg-row__actions");
    if (!actions) { window.location.assign(link.href); return; }
    if (openStrip && openStrip.trigger === link) { closeStrip(true); return; }
    closeStrip(false);
    fetchForm(link.href).then(function (found) {
      var strip = document.createElement("div");
      strip.className = "sugg-inline";
      strip.setAttribute("role", "group");
      strip.setAttribute("aria-label", link.textContent.replace(/…$/, "").trim());
      var form = found.form;
      form.className = "sugg-inline__form";
      var buttons = form.querySelector(":scope > p:last-child") || form;
      buttons.classList.add("sugg-inline__buttons");
      var cancel = document.createElement("button");
      cancel.type = "button";
      cancel.className = "btn secondary small";
      cancel.textContent = "Cancel";
      cancel.addEventListener("click", function () { closeStrip(true); });
      buttons.appendChild(cancel);
      Array.prototype.forEach.call(form.querySelectorAll(".btn:not(.small)"), function (b) { b.classList.add("small"); });
      // Ids from the form page are made unique to this row, labels kept pointing at them.
      var suffix = "-" + (row.id || "row");
      Array.prototype.forEach.call(form.querySelectorAll("[id]"), function (el) { el.id += suffix; });
      Array.prototype.forEach.call(form.querySelectorAll("label[for]"), function (l) { l.htmlFor += suffix; });
      strip.appendChild(form);
      strip.addEventListener("keydown", function (event) {
        if (event.key === "Escape") { event.preventDefault(); closeStrip(true); }
      });
      actions.after(strip);
      link.setAttribute("aria-expanded", "true");
      openStrip = {node: strip, trigger: link, back: trigger};
      var first = strip.querySelector("select, input:not([type='hidden']), textarea");
      if (first) { first.focus({preventScroll: true}); }
      strip.scrollIntoView({block: "nearest"});
    }).catch(function () { window.location.assign(link.href); });
  }

  function inSheet(link, trigger) {
    if (!dialog || !window.AssizioPanels) { window.location.assign(link.href); return; }
    closeStrip(false);
    fetchForm(link.href).then(function (found) {
      while (body.firstChild) { body.removeChild(body.firstChild); }
      var heading = found.doc.querySelector("main h1");
      var purpose = found.doc.querySelector("main .page-sub");
      var meta = found.doc.querySelector("main .sugg-page__meta");
      if (subtitle) { subtitle.textContent = purpose ? purpose.textContent.trim() : ""; }
      if (meta) { body.appendChild(document.importNode(meta, true)); }
      body.appendChild(found.form);
      var failure = found.doc.querySelector("main .sugg-page details[data-ticket-failure]");
      if (failure) { body.appendChild(document.importNode(failure, true)); }
      title.textContent = heading ? heading.textContent.trim() : link.textContent.trim();
      window.AssizioPanels.openForm(dialog, trigger);
      var first = body.querySelector("select, input:not([type='hidden']), textarea");
      if (first) { first.focus(); } else { title.focus(); }
    }).catch(function () { window.location.assign(link.href); });
  }

  document.addEventListener("click", function (event) {
    if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) { return; }
    var link = event.target.closest && event.target.closest("a[data-case-sheet][href]");
    if (!link || !sameOrigin(link.href) || document.querySelector("dialog[open]")) { return; }
    event.preventDefault();
    var popover = link.closest("[popover]");
    if (popover && popover.hidePopover) { try { popover.hidePopover(); } catch (e) { /* already closed */ } }
    var trigger = popover ? document.querySelector('[popovertarget="' + popover.id + '"]') : link;
    if (link.getAttribute("data-case-sheet") === "row") { inRow(link, trigger); } else { inSheet(link, trigger); }
  });
})();
