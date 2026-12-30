// Asset form: switch the visible fields, detail inputs and subtype suggestions when the
// category changes. Server-side rendered state (data-hidden-fields, data-field-labels and
// data-category-subtypes on the form) is the source of truth; this file only mirrors it
// client-side. No network calls.
(function () {
  "use strict";

  function firstTextNode(label) {
    for (const node of Array.from(label.childNodes)) {
      if (node.nodeType === Node.TEXT_NODE && node.nodeValue.trim() !== "") {
        return node;
      }
    }
    return label.childNodes[0] || null;
  }

  // Controls this script switched off itself, so that showing the field again puts back exactly
  // what it found: a control the page disabled for its own reasons stays disabled.
  const disabledByUs = new WeakSet();

  // Hiding a standard field is a CSS class, which does not stop the browser submitting or
  // validating what is inside it: a required, too-long or malformed value in a field that this
  // category does not use blocked the whole form with an error the user could not see. Disabled
  // controls are left out of the submission, and the server already drops those values.
  function setWrapperControlsDisabled(wrapper, hide) {
    wrapper.querySelectorAll("input, select, textarea").forEach(function (control) {
      if (control.hasAttribute("data-cat-disabled")) {
        control.removeAttribute("data-cat-disabled");
        disabledByUs.add(control);
      }
      if (hide) {
        if (control.disabled) return; // not ours to turn back on
        control.disabled = true;
        disabledByUs.add(control);
      } else if (disabledByUs.has(control)) {
        disabledByUs.delete(control);
        control.disabled = false;
      }
    });
  }

  // Custom fields (1.5.0): show the wrappers whose category list is empty (= every category)
  // or contains the selected one, and hide the "Additional fields" fieldset when none is left.
  // The list is read from the server-rendered attribute, so a wrapper whose JSON cannot be
  // read stays visible rather than silently dropping the field.
  function syncCustomFields(category) {
    let visible = 0;
    document.querySelectorAll("[data-custom-categories]").forEach(function (wrapper) {
      let categories = [];
      try {
        categories = JSON.parse(wrapper.getAttribute("data-custom-categories") || "[]");
      } catch (error) {
        categories = [];
      }
      const show = !Array.isArray(categories) || categories.length === 0 || categories.indexOf(category) !== -1;
      wrapper.classList.toggle("field-hidden", !show);
      setWrapperControlsDisabled(wrapper, !show);
      if (show) visible += 1;
    });
    document.querySelectorAll("[data-custom-fieldset]").forEach(function (fieldset) {
      fieldset.classList.toggle("field-hidden", visible === 0);
    });
  }

  function sync(category) {
    const hiddenFields = form.hiddenFields;
    // The field labels are {category: {field: label}}.
    const fieldLabels = (form.fieldLabels || {})[category] || {};
    const hidden = new Set(hiddenFields[category] || []);

    document.querySelectorAll("[data-field]").forEach(function (wrapper) {
      const field = wrapper.getAttribute("data-field");
      const isHidden = hidden.has(field);
      wrapper.classList.toggle("field-hidden", isHidden);
      setWrapperControlsDisabled(wrapper, isHidden);

      const label = wrapper.querySelector("label[data-default-label]");
      if (label) {
        const node = firstTextNode(label);
        if (node) {
          node.nodeValue = fieldLabels[field] || label.getAttribute("data-default-label");
        }
      }
    });

    // Fieldsets whose data-field children are all hidden.
    document.querySelectorAll("fieldset").forEach(function (fieldset) {
      const children = fieldset.querySelectorAll(":scope > div > [data-field], :scope > [data-field]");
      if (children.length === 0) return;
      const allHidden = Array.from(children).every(function (child) {
        return child.classList.contains("field-hidden");
      });
      fieldset.classList.toggle("field-hidden", allHidden);
    });

    // Custom fields (1.5.0): every wrapper carries the categories it belongs to in
    // data-custom-categories (an empty list means every category). The server renders the
    // same state for the selected category; this only mirrors it, like the fields above.
    syncCustomFields(category);

    // Detail groups: show the matching category, disable the rest so it is not submitted.
    document.querySelectorAll("[data-detail-category]").forEach(function (group) {
      const active = group.getAttribute("data-detail-category") === category;
      group.classList.toggle("field-hidden", !active);
      group.querySelectorAll("input, select").forEach(function (input) {
        input.disabled = !active;
      });
    });

    // Hide the Details fieldset when the selected category has no detail fields.
    let detailsFieldset = null;
    document.querySelectorAll("fieldset").forEach(function (fieldset) {
      if (fieldset.querySelector("[data-detail-category]")) detailsFieldset = fieldset;
    });
    if (detailsFieldset) {
      // CSS.escape so a category value can never break out of the quoted attribute selector.
      const activeGroup = detailsFieldset.querySelector('[data-detail-category="' + CSS.escape(category) + '"]');
      const hasFields = Boolean(activeGroup) && activeGroup.querySelectorAll("input, select").length > 0;
      detailsFieldset.classList.toggle("field-hidden", !hasFields);
    }

    syncSubtypes(category);
  }

  // The suggestions are the selected category's subtypes, from the categories table
  // (data-category-subtypes is {category: [label, tag prefix, [subtypes]]}). The field
  // itself stays free text: an unlisted subtype is still accepted by the server.
  function syncSubtypes(category) {
    if (!subtypeList) return;
    const entry = form.categorySubtypes[category] || [];
    const suggestions = Array.isArray(entry[2]) ? entry[2] : [];
    while (subtypeList.firstChild) {
      subtypeList.removeChild(subtypeList.firstChild);
    }
    suggestions.forEach(function (suggestion) {
      const option = document.createElement("option");
      option.value = String(suggestion);
      subtypeList.appendChild(option);
    });
  }

  const form = document.querySelector("form[data-hidden-fields]");
  if (!form) return;
  form.hiddenFields = JSON.parse(form.getAttribute("data-hidden-fields") || "{}");
  form.fieldLabels = JSON.parse(form.getAttribute("data-field-labels") || "{}");
  form.categorySubtypes = JSON.parse(form.getAttribute("data-category-subtypes") || "{}");
  const subtypeList = document.getElementById("subtype-options");

  const category = form.querySelector("#category");
  if (!category) return;

  category.addEventListener("change", function () {
    sync(category.value);
  });

  sync(category.value);
})();
