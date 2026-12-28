// Quick add: inline "+ New" buttons open a dialog, POST to /quick/<kind>s, and add
// the created record to the target select(s). From 2.40.0 the dialogs are panels that slide in
// (docs/SIDE-PANELS-SPEC.md, design calls 10, 13 and 14): they open through AssizioPanels.openForm
// (panels.js), so Back closes them, and every way of closing goes back one step. Also powers the built-in vendor list
// suggestions for supplier forms (attachVendorSuggestions), used by the supplier
// dialog on the asset form and the full supplier form.
// DOM is built with createElement/textContent only: no HTML-string injection,
// no dynamic code evaluation.
(function () {
  "use strict";

  const DIALOG_IDS = { supplier: "quick-supplier", location: "quick-location", person: "quick-person" };
  const ENDPOINTS = { supplier: "/quick/suppliers", location: "/quick/locations", person: "/quick/people" };

  function showError(list, messages) {
    while (list.firstChild) list.removeChild(list.firstChild);
    for (const message of messages) {
      const item = document.createElement("li");
      item.textContent = message;
      list.appendChild(item);
    }
    list.hidden = false;
    // The server's sentences take focus, as the full page's error summary does.
    if (!list.hasAttribute("tabindex")) list.setAttribute("tabindex", "-1");
    list.focus();
  }

  function clearError(list) {
    while (list.firstChild) list.removeChild(list.firstChild);
    list.hidden = true;
  }

  // Control types that cannot be typed into; skipped when looking for the first field to focus.
  const UNFOCUSABLE_TYPES = ["button", "checkbox", "color", "file", "hidden", "image", "radio", "range", "reset", "submit"];

  // The first field a user can type in. The person dialog's is name="display_name", so assuming
  // name="name" left keyboard users without focus there. "Visible" means the app's own hiding
  // rules (the hidden attribute, or the field-hidden class): the CSP forbids style attributes,
  // so getComputedStyle/offsetWidth checks would only be true for a moment after a category switch.
  function firstVisibleField(scope) {
    const fields = scope.querySelectorAll("input, select, textarea");
    for (const field of fields) {
      if (field.disabled) continue;
      if (UNFOCUSABLE_TYPES.indexOf(field.type) !== -1) continue;
      if (field.closest(".field-hidden")) continue;
      if (field.closest("[hidden]")) continue;
      return field;
    }
    return null;
  }

  function addOptionToSelect(select, id, name) {
    const option = document.createElement("option");
    option.value = String(id);
    option.textContent = name;
    select.appendChild(option);
  }

  async function handleSubmit(dialog, kind, targetId, trigger) {
    const form = dialog.querySelector("form");
    const errorList = dialog.querySelector("ul.errors");
    // The Save button is the form's only type="submit" (Cancel and the suggestion buttons are
    // type="button"). Disable it for the whole request so a double click cannot create two
    // records, and re-enable it in a finally below: the 201, 422, unexpected-status and network
    // paths all return from inside the try, so that is the only place every outcome meets.
    const submitButton = form.querySelector('button[type="submit"]');
    // 2.40.0: the full page's guard mark (app.js) as well; a second submit while it is set is ignored.
    if (form.hasAttribute("data-submitting")) return;
    form.setAttribute("data-submitting", "");
    if (submitButton) submitButton.disabled = true;
    clearError(errorList);
    try {
      const response = await fetch(ENDPOINTS[kind], {
        method: "POST",
        body: new FormData(form),
        credentials: "same-origin",
      });
      if (response.status === 201) {
        const payload = await response.json();
        if (kind === "person") {
          document.querySelectorAll("[data-person-select]").forEach(function (select) {
            addOptionToSelect(select, payload.id, payload.name);
          });
        } else {
          const target = document.getElementById(targetId);
          if (target) addOptionToSelect(target, payload.id, payload.name);
        }
        const primary = targetId ? document.getElementById(targetId) : (kind === "person" ? document.querySelector("[data-person-select]") : null);
        if (primary) {
          primary.value = String(payload.id);
          primary.dispatchEvent(new Event("change", { bubbles: true }));
        }
        form.reset();
        const note = dialog.querySelector("[data-vendor-note]");
        if (note) note.hidden = true;
        const suggestions = dialog.querySelector("ul.suggestions");
        if (suggestions) {
          while (suggestions.firstChild) suggestions.removeChild(suggestions.firstChild);
          suggestions.hidden = true;
        }
        dialog.close();
        if (trigger) trigger.focus();
        return;
      }
      if (response.status === 422) {
        let data = {};
        try {
          data = await response.json();
        } catch (error) {
          data = {};
        }
        showError(errorList, data.errors || ["Could not save. Reload the page and try again."]);
        return;
      }
      showError(errorList, ["Could not save. Reload the page and try again."]);
    } catch (error) {
      showError(errorList, ["Could not save. Reload the page and try again."]);
    } finally {
      // Runs on every outcome, including a saved record whose dialog has already closed: the
      // dialog is reused, so a Save left greyed out would strand the next attempt to add one.
      if (submitButton) submitButton.disabled = false;
      form.removeAttribute("data-submitting");
    }
  }

  // Built-in vendor list suggestions. Attaches to a supplier form: typing at least
  // two characters in the name input (debounced) queries /quick/vendor-catalogue
  // and offers results; choosing one fills the standard fields.
  function attachVendorSuggestions(form) {
    const nameInput = form.querySelector('input[name="name"]');
    if (!nameInput) return;
    const suggestions = form.querySelector("ul.suggestions");
    const note = form.querySelector("[data-vendor-note]");
    let timer = null;

    function clear() {
      if (suggestions) {
        while (suggestions.firstChild) suggestions.removeChild(suggestions.firstChild);
        suggestions.hidden = true;
      }
    }

    // The hidden catalogue_key is the link back to the built-in vendor list entry that filled
    // this form. Once the name is typed by hand, that entry no longer describes the supplier,
    // so drop the key and the note that claims the details were filled from the list. An empty
    // key is stored as no key (services.suppliers.apply_values), so nothing stale is saved.
    function clearChoice() {
      const catalogueKey = form.querySelector('input[name="catalogue_key"]');
      if (catalogueKey) catalogueKey.value = "";
      if (note) note.hidden = true;
    }

    function choose(entry) {
      nameInput.value = entry.name;
      for (const key of ["website", "privacy_url", "trust_url", "country"]) {
        const input = form.querySelector('input[name="' + key + '"]');
        if (input) input.value = entry[key] || "";
      }
      const certifications = form.querySelector('input[name="certifications"]');
      if (certifications) {
        certifications.value = Array.isArray(entry.certifications) ? entry.certifications.join(", ") : "";
      }
      const catalogueKey = form.querySelector('input[name="catalogue_key"]');
      if (catalogueKey) catalogueKey.value = entry.key || "";
      if (note) note.hidden = false;
      clear();
      nameInput.focus(); // the chosen button is gone; keep keyboard users in the form
    }

    let latest = 0; // only the newest search may draw the list (an older, slower reply is dropped)

    async function search() {
      const query = nameInput.value.trim();
      const mine = ++latest;
      if (query.length < 2) {
        clear();
        return;
      }
      try {
        const response = await fetch("/quick/vendor-catalogue?q=" + encodeURIComponent(query), {
          credentials: "same-origin",
        });
        if (mine !== latest || query !== nameInput.value.trim()) return;
        if (!response.ok) return;
        const payload = await response.json();
        if (mine !== latest) return;
        const results = payload.results || [];
        clear();
        if (!results.length || !suggestions) return;
        for (const entry of results) {
          const item = document.createElement("li");
          const button = document.createElement("button");
          button.type = "button";
          button.textContent = entry.name + (entry.description ? ": " + entry.description : "");
          button.addEventListener("click", function () {
            choose(entry);
          });
          item.appendChild(button);
          suggestions.appendChild(item);
        }
        suggestions.hidden = false;
      } catch (error) {
        clear();
      }
    }

    nameInput.addEventListener("input", function () {
      // Typing in the name box (an "input" event only fires for user edits, never for the
      // assignment in choose()) means the list entry is no longer the source of these fields.
      clearChoice();
      if (timer) clearTimeout(timer);
      timer = setTimeout(search, 200);
    });
    // Close the list only when focus leaves both the name box and the list, so keyboard users
    // can Tab from the box onto a suggestion (a plain blur would remove the focused button).
    function leaving(event) {
      const next = event.relatedTarget;
      if (next && (next === nameInput || (suggestions && suggestions.contains(next)))) return;
      setTimeout(clear, 150);
    }
    nameInput.addEventListener("focusout", leaving);
    if (suggestions) suggestions.addEventListener("focusout", leaving);
  }

  document.querySelectorAll("[data-quick-add]").forEach(function (button) {
    const kind = button.getAttribute("data-quick-add");
    const dialog = document.getElementById(DIALOG_IDS[kind] || "");
    if (!dialog) return;
    button.hidden = false; // rendered hidden so it only appears when this script runs
    button.addEventListener("click", function () {
      dialog.__quickAddTrigger = button;
      // The dialog is reused, so a failed save's messages would otherwise greet a fresh attempt
      // (and the ul keeps role="alert", so a screen reader would repeat them).
      const errorList = dialog.querySelector("ul.errors");
      if (errorList) clearError(errorList);
      if (window.AssizioPanels) {
        window.AssizioPanels.openForm(dialog, button);
      } else {
        dialog.showModal();
      }
      const first = firstVisibleField(dialog);
      if (first) first.focus();
    });
  });

  document.querySelectorAll("dialog.sheet form").forEach(function (form) {
    const dialog = form.closest("dialog");
    const kind = (dialog && dialog.id ? dialog.id : "").replace("quick-", "");
    if (!kind || !ENDPOINTS[kind]) return;
    form.addEventListener("submit", function (event) {
      event.preventDefault();
      const trigger = dialog.__quickAddTrigger || null;
      const targetId = trigger ? trigger.getAttribute("data-target") || "" : "";
      handleSubmit(dialog, kind, targetId, trigger);
    });
    // Cancel in the foot and Close in the head.
    dialog.querySelectorAll("[data-dialog-cancel]").forEach(function (cancel) {
      cancel.addEventListener("click", function () {
        dialog.close();
      });
    });
    // Every way of closing (Save, Cancel, Escape) returns focus to the "+ New" button.
    dialog.addEventListener("close", function () {
      if (dialog.__quickAddTrigger) dialog.__quickAddTrigger.focus();
    });
    attachVendorSuggestions(form);
  });

  // Full supplier form (page level): vendor suggestions when the form opts in.
  const supplierForm = document.querySelector("form[data-vendor-suggest]");
  if (supplierForm) attachVendorSuggestions(supplierForm);
})();
