// Enhance the shared filter bar. The route owns matching, field access and saved state.
(function () {
  "use strict";
  const words = {
    eq: "equals", ne: "does not equal", contains: "contains", not_contains: "does not contain",
    starts_with: "starts with", ends_with: "ends with", matches: "matches pattern",
    is: "is", is_not: "is not", any_of: "is any of", none_of: "is none of",
    has_any: "has any", has_all: "has all", has_none: "has none", tagged: "is tagged",
    untagged: "is untagged", gt: "is greater than", lt: "is less than", between: "is between",
    before: "is before", after: "is after", within: "is within the last",
    true: "is true", false: "is false", empty: "is empty", not_empty: "is not empty"
  };
  const unary = new Set(["tagged", "untagged", "empty", "not_empty", "true", "false"]);
  const multiple = new Set(["any_of", "none_of", "has_any", "has_all", "has_none"]);

  function el(tag, text, cls) {
    const node = document.createElement(tag);
    if (text) node.textContent = text;
    if (cls) node.className = cls;
    return node;
  }
  const SVG = "http://www.w3.org/2000/svg";
  const months = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
  const plainDate = value => {
    const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(value);
    return m && months[Number(m[2]) - 1] ? Number(m[3]) + " " + months[Number(m[2]) - 1] + " " + m[1] : value;
  };
  function icon(name) {
    const svg = document.createElementNS(SVG, "svg");
    svg.setAttribute("class", "i i--sm");
    svg.setAttribute("aria-hidden", "true");
    const use = document.createElementNS(SVG, "use");
    use.setAttribute("href", "/static/icons/sprite.svg#i-" + name);
    svg.append(use);
    return svg;
  }
  function iconButton(name, label, action, cls) {
    const b = el("button", "", cls || "sheet-icon");
    b.type = "button";
    b.onclick = action;
    b.setAttribute("aria-label", label);
    b.append(icon(name));
    return b;
  }
  function ghostButton(text, action) {
    const b = el("button", "", "sheet-ghost");
    b.type = "button";
    b.onclick = action;
    b.append(icon("plus"), el("span", text));
    return b;
  }
  let uid = 0;
  function button(text, action, label) {
    const b = el("button", text, "btn secondary small");
    b.type = "button";
    b.onclick = action;
    if (label) b.setAttribute("aria-label", label);
    return b;
  }
  function labelled(text, input, cls) {
    const label = el("label", text, cls);
    label.append(input);
    return label;
  }
  function input(type, value) {
    const field = el("input");
    field.type = type;
    field.value = value ?? "";
    return field;
  }
  function status() {
    const line = el("p", "", "muted");
    line.setAttribute("role", "status");
    return line;
  }
  function enhance(bar) {
    const dialog = bar.querySelector("dialog");
    if (!dialog || !dialog.showModal || bar.dataset.ready) return;
    bar.dataset.ready = "1";
    const fields = JSON.parse(dialog.dataset.fields);
    const columns = JSON.parse(dialog.dataset.columns);
    const defaults = JSON.parse(dialog.dataset.defaults);
    const form = bar.querySelector("form[data-list-form]") || bar.querySelector("form");
    const expr = form.elements.expr;
    const root = expr.value ? JSON.parse(expr.value).root : {match: "all", children: []};
    if (expr.value) expr.value = JSON.stringify({v: 1, root});
    const save = bar.querySelector("[data-save-view]");
    // Keep bookmarked steps, sort and chip links on the original GET path.
    // Only suppress duplicate entry points once the grouped editor can open.
    const legacy = bar.nextElementSibling;
    if (legacy?.matches("[data-legacy-controls]")) {
      const redundant = [".filterbar__form", ".result__count"];
      if (save) redundant.push(".save-view:not(.sort-view)");
      legacy.querySelectorAll(redundant.join(",")).forEach(node => { node.hidden = true; });
      const menu = legacy.querySelector("[data-builder-menu]");
      if (menu) {
        let editedChip;
        legacy.addEventListener("click", event => {
          const chip = event.target.closest("a.fchip__text");
          if (chip) editedChip = chip;
        });
        const sync = () => {
          if (!menu.open && menu.contains(document.activeElement)) {
            (editedChip || bar.querySelector("[data-list-add]"))?.focus();
          }
          menu.hidden = !menu.open;
        };
        menu.addEventListener("toggle", sync);
        sync();
      }
    }
    const body = dialog.querySelector(".sheet__body");
    const apply = dialog.querySelector("[data-apply]");
    const summary = bar.querySelector("[data-summary]");
    const lookup = key => fields.find(f => f.key === key);
    const selected = form.elements.columns;
    const returnFields = () => {
      if (save) {
        save.hidden = true;
        bar.append(save);
      }
    };
    let opener;
    function open(title, submit, label = "Apply", returnFocus = null) {
      if (!dialog.open) opener = returnFocus || document.activeElement;
      returnFields();
      body.replaceChildren();
      dialog.querySelector("h2").textContent = title;
      apply.textContent = label;
      apply.onclick = submit;
      if (!dialog.open) dialog.showModal();
      body.scrollTop = 0;
    }
    dialog.querySelector("[data-cancel]").onclick = () => dialog.close();
    dialog.addEventListener("keydown", event => {
      if (event.key === "Escape" && !event.isComposing) {
        event.preventDefault();
        event.stopPropagation();
        dialog.close();
      }
    });
    dialog.addEventListener("close", () => {
      // A queued close event can arrive after another control has opened the sheet.
      if (dialog.open) return;
      returnFields();
      // Native close restores focus synchronously. Never take it back from a
      // different control reached before this queued event was delivered.
      if (document.activeElement === document.body) opener?.focus();
    });
    function trigger(selector, run) {
      const control = bar.querySelector(selector);
      if (control) {
        control.hidden = false;
        control.onclick = run;
      }
    }

    // The plain-English reading of a condition, in three parts so the editor can style each.
    function pieces(item) {
      const field = lookup(item.field);
      const values = item.values.map(value => field.choices?.find(c => c.value === value)?.label ?? (field.kind === "date" ? plainDate(value) : value));
      const detail = values.join(item.op === "between" ? " and " : ", ");
      return {field: field.label, op: words[item.op], value: [detail, item.op === "within" ? "days" : ""].filter(Boolean).join(" ")};
    }
    // `top` leaves the outermost group unbracketed so it reads as a sentence.
    function sentence(item, top) {
      if (item.children) {
        const parts = item.children.map(child => sentence(child));
        return parts.length > 1 && !top ? "(" + parts.join(item.match === "all" ? " and " : " or ") + ")"
          : parts.join(item.match === "all" ? " and " : " or ");
      }
      const part = pieces(item);
      return [part.field, part.op, part.value].filter(Boolean).join(" ");
    }
    // Preserve the order and boundaries of every neighbouring condition.
    function remove(group, target) {
      group.children = group.children.filter(child => {
        if (child === target) return false;
        if (child.children) remove(child, target);
        return !child.children || child.children.length;
      });
    }
    const leafCount = group => group.children.reduce((n, child) => n + (child.children ? leafCount(child) : 1), 0);
    function commit(group, alertHost = body) {
      const json = JSON.stringify({v: 1, root: group});
      if (Array.from(json).length > 6000) {
        const warning = el("p", "Shorten the filter to 6,000 characters or fewer.");
        warning.setAttribute("role", "alert");
        warning.tabIndex = -1;
        alertHost.prepend(warning);
        warning.focus();
        return false;
      }
      expr.disabled = !group.children.length;
      expr.value = expr.disabled ? "" : json;
      form.requestSubmit();
      return true;
    }

    function choices(field, op, initial, host) {
      const multi = multiple.has(op);
      const picked = new Set(initial);
      const search = input("search");
      const options = el("fieldset", "", "optgroup optgroup--long");
      const count = status();
      const known = new Map((field.choices || []).map(c => [c.value, c.label]));
      let timer, request = 0;
      function draw(matches) {
        const items = new Set([...picked, ...matches]);
        options.replaceChildren(el("legend", multi ? "Choose values" : "Choose a value"));
        items.forEach(value => {
          const box = input(multi ? "checkbox" : "radio", value);
          box.name = "choice";
          box.checked = picked.has(value);
          box.onchange = () => {
            if (!multi) picked.clear();
            if (box.checked) picked.add(value);
            else picked.delete(value);
            count.textContent = picked.size + " selected";
          };
          const label = el("label");
          label.append(box, known.get(value) ?? value);
          options.append(label);
        });
        count.textContent = matches.length + " found, " + picked.size + " selected";
      }
      search.oninput = () => {
        const q = search.value.trim().toLowerCase();
        const version = ++request;
        clearTimeout(timer);
        draw((field.choices || []).filter(c => (c.label + " " + c.value).toLowerCase().includes(q)).map(c => c.value));
        if (!field.search_url || !q) return;
        count.textContent = "Searching…";
        timer = setTimeout(async () => {
          if (!host.contains(search)) return;
          try {
            const url = new URL(field.search_url, location.href);
            if (url.origin !== location.origin) throw Error();
            url.searchParams.set("q", q);
            const response = await fetch(url, {headers: {Accept: "application/json"}});
            if (!response.ok) throw Error();
            const results = await response.json();
            if (version !== request || !host.contains(search)) return;
            results.forEach(c => known.set(c.value, c.label));
            draw(results.map(c => c.value));
          } catch {
            if (version === request) count.textContent = "Could not load choices. Try the search again.";
          }
        }, 200);
      };
      host.append(labelled("Search values", search), count, options);
      search.oninput();
      return () => {
        // Keep labels for selected remote results while reviewing or reopening the draft.
        for (const value of picked) {
          if (known.has(value) && !field.choices.some(choice => choice.value === value)) {
            field.choices.push({value, label: known.get(value)});
          }
        }
        return Array.from(picked);
      };
    }

    function buildCondition(container, item, done, options = {}) {
      const search = input("search");
      search.placeholder = "Type a field name";
      const field = el("select");
      const operator = el("select");
      const host = el("div", "", "recipient-groups qe-values");
      const message = status();
      message.className = "muted qe-hint";
      let read;
      function submit() {
        const op = operator.value;
        if (!words[op]) {
          message.textContent = "Choose a field and a supported comparison.";
          return;
        }
        for (const box of host.querySelectorAll("input")) if (!box.reportValidity()) return;
        const vals = read();
        if ((!unary.has(op) && !vals.length) || vals.some(v => !v.trim()) || vals.length > 50) {
          message.textContent = "Choose or enter between 1 and 50 non-blank values.";
          return;
        }
        done({field: field.value, op, values: vals});
      }
      function values() {
        const f = lookup(field.value);
        const op = operator.value;
        const initial = item?.field === field.value && item.op === op ? item.values : [];
        host.replaceChildren();
        if (!op || unary.has(op)) {
          read = () => [];
        } else if (["choice", "tags"].includes(f.kind)) {
          read = choices(f, op, initial, host);
        } else {
          const boxes = (op === "between" ? ["From", "To"] : [op === "within" ? "Days" : "Value"]).map((label, i) => {
            const type = op === "within" ? "number" : ["date", "number"].includes(f.kind) ? f.kind : "text";
            const box = input(type, initial[i]);
            box.required = true;
            box.maxLength = 300;
            if (type === "number") box.step = "any";
            if (op === "within") Object.assign(box, {min: 1, max: 3650, step: 1});
            if (options.enterSubmit) {
              box.addEventListener("keydown", event => {
                if (event.key === "Enter" && !event.isComposing) {
                  event.preventDefault();
                  submit();
                }
              });
            }
            host.append(labelled(label, box));
            return box;
          });
          if (op === "matches") host.append(el("p", "Example: LON-* matches LON-01.", "muted"));
          read = () => boxes.map(box => box.value);
        }
      }
      function operators() {
        operator.replaceChildren();
        const f = lookup(field.value);
        (f?.ops || []).forEach(key => operator.add(new Option(words[key] || key, key)));
        if (item && item.field === field.value) operator.value = item.op;
        values();
      }
      function find() {
        const previous = field.value || item?.field;
        const q = search.value.trim().toLowerCase();
        field.replaceChildren();
        fields.filter(f => [f.group, f.label].join(" ").toLowerCase().includes(q)).forEach(f => {
          field.add(new Option([f.group, f.label].filter(Boolean).join(" · "), f.key));
        });
        if (Array.from(field.options).some(o => o.value === previous)) field.value = previous;
        message.textContent = field.length ? field.length + " fields" : "No fields found. Try another name.";
        operators();
      }
      search.oninput = find;
      field.onchange = operators;
      operator.onchange = values;
      const grid = el("div", "", "qe-grid");
      grid.append(labelled("Field", field), labelled("Comparison", operator));
      container.replaceChildren(labelled("Search fields", search), message, grid, host);
      if (options.showHelp) {
        const help = el("details", "", "qe-help");
        help.append(el("summary", "Filter help"), el("p",
          "Contains treats punctuation literally. Matches pattern checks the whole value, ignoring case. Use * for any number of characters, ? for one and a backslash to escape *, ? or another backslash. Ranges include both ends. Days run from midnight UTC. Relative periods include today. Negative comparisons include blank values. Combine with Is not empty to exclude blanks."));
        container.append(help);
      }
      find();
      return {search, submit, message};
    }

    function condition(item, done) {
      let submit = () => {};
      open(item ? "Edit condition" : "Add filter", () => submit(), "Use condition");
      const built = buildCondition(body, item, done, {showHelp: true});
      submit = built.submit;
      built.search.focus();
    }

    function edit(mode, target) {
      const draft = structuredClone(root);
      function locate(original, copy) {
        if (original === target) return copy;
        return original.children?.map((child, i) => locate(child, copy.children[i])).find(Boolean);
      }
      const node = locate(root, draft);
      if (mode === "remove") remove(draft, node);
      function review(focus) {
        open("Edit filters", () => commit(draft));
        const line = status();
        line.className = "qe-summary";
        const lead = () => draft.children.length
          ? "Showing items where " + sentence(draft, true) + "."
          : (root.children.length ? "All conditions removed. Apply to confirm." : "No filters yet. Add a condition to begin.");
        line.textContent = lead();
        body.append(line);
        let next;
        function groupPanel(group, depth, parent) {
          const panel = el("div", "", "qe-group");
          panel.dataset.match = group.match;
          panel.setAttribute("role", "group");
          panel.setAttribute("aria-label", depth === 1 ? "Filters" : "Group");
          const head = el("div", "", "qe-group__head");
          head.append(el("span", depth === 1 ? "Filters" : "Group", "qe-group__title"));
          if (group.children.length > 1) {
            const name = "match-" + (++uid);
            const choose = el("div", "", "qe-switch");
            choose.setAttribute("role", "radiogroup");
            choose.setAttribute("aria-label", "Combine conditions");
            [["all", "All", "AND"], ["any", "Any", "OR"]].forEach(([value, text, hint]) => {
              const radio = input("radio", value);
              radio.name = name;
              radio.checked = group.match === value;
              radio.onchange = () => {
                group.match = value;
                panel.dataset.match = value;
                line.textContent = lead();
              };
              const option = el("label", "", "qe-switch__opt");
              option.append(radio, el("span", text), el("small", hint));
              choose.append(option);
            });
            head.append(choose);
          }
          if (parent) {
            head.append(iconButton("x", "Remove group: " + sentence(group), () => {
              remove(draft, group);
              review();
            }, "sheet-icon qe-group__remove"));
          }
          panel.append(head);
          const list = el("div", "", "qe-list");
          group.children.forEach((child, index) => {
            if (index) {
              const join = el("span", "", "qe-join");
              join.setAttribute("aria-hidden", "true");
              list.append(join);
            }
            if (child.children) {
              list.append(groupPanel(child, depth + 1, group));
              return;
            }
            const row = el("div", "", "qe-row");
            const part = pieces(child);
            const change = el("button", "", "qe-cond");
            change.type = "button";
            change.setAttribute("aria-label", "Change condition: " + sentence(child));
            change.append(el("span", part.field, "qe-cond__field"), el("span", part.op, "qe-cond__op"));
            if (part.value) change.append(el("b", part.value, "qe-cond__value"));
            change.onclick = () => condition(child, updated => {
              Object.assign(child, updated);
              review(child);
            });
            if (focus === child) next = change;
            row.append(change, iconButton("x", "Remove condition: " + sentence(child), () => {
              remove(draft, child);
              review();
            }));
            list.append(row);
          });
          panel.append(list);
          function add(nested) {
            if (leafCount(draft) >= 24) {
              line.textContent = "Remove a condition before adding another. The limit is 24.";
              line.scrollIntoView({block: "nearest"});
              return;
            }
            condition(null, fresh => {
              group.children.push(nested ? {match: "all", children: [fresh]} : fresh);
              review(fresh);
            });
          }
          const foot = el("div", "", "qe-group__foot");
          foot.append(ghostButton("Add condition", () => add(false)));
          if (depth < 4 && group.children.length) foot.append(ghostButton("Add group", () => add(true)));
          panel.append(foot);
          return panel;
        }
        body.append(groupPanel(draft, 1));
        (next || body.querySelector("input, select, button")).focus();
      }
      if (mode === "add" || mode === "add-to") {
        const into = mode === "add-to" && node ? node : draft;
        condition(null, fresh => {
          into.children.push(fresh);
          review(fresh);
        });
      } else if (mode === "change") {
        condition(node, updated => {
          Object.assign(node, updated);
          review(node);
        });
      } else {
        review();
      }
    }
    const popWrap = bar.querySelector("[data-filter-popover]");
    const popTrigger = popWrap?.querySelector("button.control-trigger[popovertarget]");
    const popPanel = popTrigger && "popoverTargetElement" in popTrigger ? popTrigger.popoverTargetElement : null;
    if (popWrap && popTrigger && popPanel && "popover" in HTMLElement.prototype) {
      // Move data-list-add to the focusable trigger button once enhanced.
      popWrap.removeAttribute("data-list-add");
      popTrigger.setAttribute("data-list-add", "");
      const popBody = popPanel.querySelector("[data-filter-popover-body]");
      const popActions = popPanel.querySelector("[data-filter-popover-actions]");
      const popApply = popPanel.querySelector("[data-filter-apply]");
      const popAdvanced = popPanel.querySelector("[data-filter-advanced]");
      const popClose = popPanel.querySelector(".control-close");
      const popTitle = document.getElementById(popPanel.id + "-title")?.querySelector("strong");
      let submitCondition = () => {};

      function populatePopover() {
        if (popTitle) popTitle.textContent = "Add filter";
        const built = buildCondition(popBody, null, fresh => {
          if (leafCount(root) >= 24) {
            built.message.textContent = "Remove a condition before adding another. The limit is 24.";
            return;
          }
          const draft = structuredClone(root);
          draft.children.push(fresh);
          if (commit(draft, popBody)) popPanel.hidePopover();
        }, {enterSubmit: true});
        submitCondition = built.submit;
        if (popActions) popActions.hidden = false;
        built.search.autofocus = true;
        return built.search;
      }

      if (popApply) popApply.onclick = () => submitCondition();
      if (popAdvanced) {
        popAdvanced.onclick = () => {
          popPanel.hidePopover();
          popTrigger.focus();
          edit("review");
        };
      }
      if (popClose) {
        popClose.addEventListener("click", () => {
          queueMicrotask(() => {
            if (!popPanel.matches(":popover-open")) popTrigger.focus();
          });
        });
      }
      popPanel.addEventListener("keydown", event => {
        if (event.key === "Escape" && !event.isComposing) {
          event.preventDefault();
          event.stopPropagation();
          popPanel.hidePopover();
          popTrigger.focus();
        }
      });
      let lastSearch = null;
      popPanel.addEventListener("beforetoggle", event => {
        if (event.newState === "open") {
          lastSearch = populatePopover();
        }
      });
      popPanel.addEventListener("toggle", event => {
        if (event.newState === "open") {
          if (!lastSearch || !lastSearch.isConnected) lastSearch = populatePopover();
          lastSearch?.focus();
        }
      });
    } else {
      trigger("[data-list-add]", () => root.children.length ? edit("review") : edit("add"));
    }
    // Query ribbon: the server renders the query. Its rows and group buttons open the same sheet by path.
    const at = path => path.split(".").filter(Boolean).reduce((node, i) => node?.children?.[Number(i)], root);
    bar.querySelectorAll("[data-query-edit]").forEach(control => {
      const node = at(control.dataset.queryEdit);
      if (!node || node.children) return;
      control.hidden = false;
      control.previousElementSibling?.matches("[data-query-static]") && (control.previousElementSibling.hidden = true);
      control.onclick = () => edit("change", node);
    });
    bar.querySelectorAll("[data-query-add]").forEach(control => {
      const node = control.dataset.queryAdd ? at(control.dataset.queryAdd) : root;
      if (!node || !node.children) return;
      control.hidden = false;
      control.onclick = () => edit(node === root && !root.children.length ? "add" : "add-to", node);
    });
    if (root.children.length && !bar.matches("[data-query-ribbon]")) {
      const chips = el("ul", "", "fchips");
      chips.setAttribute("aria-label", "Applied filters");
      function chip(item) {
        if (item.children) return item.children.forEach(chip);
        const label = sentence(item);
        const row = el("li", "", "fchip");
        const change = button(label, () => edit("change", item), "Change " + label);
        change.className = "fchip__text";
        const drop = button("×", () => edit("remove", item), "Remove " + label);
        drop.className = "";
        row.append(change, drop);
        chips.append(row);
      }
      chip(root);
      if (chips.childElementCount > 1) summary.append(button(sentence(root, true), () => edit("review")));
      summary.append(chips);
    }

    function prepareSave(preference, order) {
      const query = new URLSearchParams(new FormData(form));
      if (order) query.set("columns", order.join(","));
      save.elements.query.value = query.toString();
      save.elements.preference.disabled = !preference;
      save.querySelectorAll("[data-save-fields] [name]").forEach(node => { node.disabled = preference; });
    }
    trigger("[data-list-save]", () => {
      open("Save view", () => save.requestSubmit(), "Save view");
      body.append(el("p", "Save the current search, filters, sort and columns as a view you can come back to.", "sheet-lede"), save);
      save.hidden = false;
      save.reset();
      // Enter in the name field can submit the form without clicking the sheet button.
      prepareSave(false);
      save.elements.namedItem("name").focus();
    });
    const manageLink = bar.querySelector("[data-list-manage]");
    if (manageLink && save) {
      manageLink.addEventListener("click", event => {
        event.preventDefault();
        const ownViews = JSON.parse(dialog.dataset.ownViews || "[]");
        const teams = JSON.parse(dialog.dataset.teams || "[]");
        const maxViews = dialog.dataset.maxViews || "50";
        const hasColPref = dialog.dataset.hasColPref === "1";
        const actionUrl = dialog.dataset.actionUrl || form.getAttribute("action") || "/";
        const csrfVal = save.elements.csrf_token ? save.elements.csrf_token.value : "";
        const keyVal = save.elements.key ? save.elements.key.value : "";
        const details = manageLink.closest("details");
        const returnFocus = details?.querySelector("summary") || manageLink;
        if (details) details.open = false;

        open("Manage views", () => dialog.close(), "Done", returnFocus);
        const liveStatus = status();
        body.append(el("p", ownViews.length + " of " + maxViews + " personal views used on this list.", "sheet-lede"), liveStatus);

        function hiddenInput(name, value) {
          const h = input("hidden", value);
          h.name = name;
          return h;
        }

        if (hasColPref) {
          const prefForm = el("form", "", "lv-sheet-pref");
          prefForm.method = "post";
          prefForm.action = "/list-views/column-preference/reset?action=" + encodeURIComponent(actionUrl);
          prefForm.append(hiddenInput("csrf_token", csrfVal), hiddenInput("key", keyVal));
          const row = el("div", "", "lv-manage-row");
          row.append(el("span", "Saved column order is active.", "muted"));
          const btn = el("button", "Reset column order", "btn secondary small");
          btn.type = "submit";
          row.append(btn);
          prefForm.append(row);
          body.append(prefForm);
        }

        if (!ownViews.length) {
          body.append(el("p", "No saved personal views on this list yet.", "muted"));
        } else {
          const list = el("div", "", "lv-sheet-list");
          ownViews.forEach(view => {
            const card = el("div", "", "lv-sheet-item");
            const editForm = el("form", "", "lv-sheet-form");
            editForm.method = "post";
            editForm.action = "/list-views/" + encodeURIComponent(view.id) + "/update?action=" + encodeURIComponent(actionUrl);
            editForm.append(
              hiddenInput("csrf_token", csrfVal),
              hiddenInput("key", keyVal),
              hiddenInput("default_present", "1")
            );
            const nameBox = input("text", view.label);
            nameBox.name = "name";
            nameBox.required = true;
            nameBox.maxLength = 100;
            editForm.append(labelled("View name", nameBox, "lv-manage-field"));

            if (teams.length) {
              const sel = el("select");
              sel.name = "team_id";
              sel.add(new Option("Only you", ""));
              teams.forEach(t => sel.add(new Option(t.label, t.value)));
              sel.value = view.team_id || "";
              editForm.append(labelled("Share with", sel, "lv-manage-field"));
            }

            const defBox = input("checkbox", "1");
            defBox.name = "default";
            defBox.checked = Boolean(view.is_default);
            const defLabel = el("label", "", "lv-manage-check");
            defLabel.append(defBox, el("span", "Default view"));
            editForm.append(defLabel);

            const actions = el("div", "", "lv-manage-actions");
            const openLink = el("a", "Open", "btn ghost small");
            openLink.href = view.href;
            openLink.setAttribute("aria-label", "Open view " + view.label);
            const saveBtn = el("button", "Save", "btn secondary small");
            saveBtn.type = "submit";
            saveBtn.setAttribute("aria-label", "Save changes to view " + view.label);
            actions.append(openLink, saveBtn);
            editForm.append(actions);

            const delForm = el("form", "", "lv-sheet-delete");
            delForm.method = "post";
            delForm.action = "/list-views/" + encodeURIComponent(view.id) + "/delete?action=" + encodeURIComponent(actionUrl);
            delForm.append(hiddenInput("csrf_token", csrfVal), hiddenInput("key", keyVal));
            let armed = false;
            const delBtn = el("button", "Delete", "btn danger small");
            delBtn.type = "button";
            delBtn.setAttribute("aria-label", "Delete view " + view.label);
            delBtn.onclick = () => {
              if (!armed) {
                armed = true;
                delBtn.textContent = "Confirm delete";
                delBtn.setAttribute("aria-label", "Confirm delete view " + view.label);
                liveStatus.textContent = "Press Confirm delete again to permanently remove " + view.label + ".";
                return;
              }
              delForm.requestSubmit();
            };
            delForm.append(delBtn);
            card.append(editForm, delForm);
            list.append(card);
          });
          body.append(list);
        }

        if (dialog.dataset.manageUrl) {
          const full = el("p", "", "muted lv-sheet-full");
          const a = el("a", "Open full views manager");
          a.href = dialog.dataset.manageUrl;
          full.append(a);
          body.append(full);
        }
        (body.querySelector("input, button, a") || apply).focus();
      });
    }
    // Share and export is left out of the page without script when Copy link is all it would hold (#873).
    const share = bar.querySelector("[data-list-share]");
    if (share) share.hidden = false;
    trigger("[data-list-link]", () => {
      open("Link to this view", () => dialog.close(), "Done");
      const url = new URL(form.action);
      url.search = new URLSearchParams(new FormData(form));
      const link = input("url", url.href);
      link.readOnly = true;
      link.setAttribute("aria-describedby", "link-note-" + (++uid));
      const note = el("p", "The link includes the search, filters, sort and selected columns. Each person sees only permitted records.", "sheet-lede");
      note.id = "link-note-" + uid;
      const row = el("div", "", "sheet-copy");
      const done = status();
      done.className = "muted sheet-copy__done";
      row.append(link);
      if (navigator.clipboard?.writeText) {
        row.append(button("Copy link", () => {
          navigator.clipboard.writeText(link.value).then(
            () => { done.textContent = "Link copied."; },
            () => { done.textContent = "Could not copy. Select the link and copy it."; });
        }));
      }
      link.id = "link-url-" + uid;
      const caption = el("label", "Link to this view", "sheet-field");
      caption.htmlFor = link.id;
      body.append(caption, row, done, note);
      link.focus();
      link.select();
    });
    trigger("[data-list-columns]", () => {
      let order = selected.value.split(",").filter(Boolean);
      const search = input("search");
      const list = el("div", "", "qc-list");
      const message = status();
      message.className = "qc-count";
      const remember = input("checkbox");
      function draw() {
        list.replaceChildren();
        const keys = order.concat(columns.map(c => c.key).filter(k => !order.includes(k)));
        keys.forEach(key => {
          const col = columns.find(c => c.key === key);
          if (!col || !col.label.toLowerCase().includes(search.value.trim().toLowerCase())) return;
          const row = el("div", "", "qc-row");
          const box = input("checkbox");
          box.checked = order.includes(key);
          box.disabled = col.required;
          row.dataset.on = box.checked ? "1" : "0";
          box.onchange = () => {
            if (box.checked) order.push(key);
            else order.splice(order.indexOf(key), 1);
            draw();
            list.querySelectorAll("input").forEach(item => { if (item.value === key) item.focus(); });
            message.textContent = col.label + (box.checked ? " shown" : " hidden");
          };
          box.value = key;
          const grip = el("span", "", "qc-grip");
          grip.setAttribute("aria-hidden", "true");
          const label = el("label", "", "qc-label");
          label.append(box, col.label + (col.required ? " (required)" : ""));
          row.append(grip, label);
          if (box.checked) {
            const index = order.indexOf(key);
            [-1, 1].forEach(step => {
              const to = index + step;
              const direction = step < 0 ? "up" : "down";
              const move = iconButton(step < 0 ? "arrow-up" : "arrow-down", "Move " + col.label + " " + direction, () => {
                order.splice(index, 1);
                order.splice(to, 0, key);
                draw();
                const current = Array.from(list.querySelectorAll("input")).find(node => node.value === key);
                const buttons = current.closest(".qc-row").querySelectorAll("button");
                const again = buttons[step < 0 ? 0 : 1];
                (again.disabled ? buttons[step < 0 ? 1 : 0] : again).focus();
                message.textContent = col.label + " moved to position " + (to + 1) + " of " + order.length;
              });
              move.disabled = to < 0 || to >= order.length;
              row.append(move);
            });
          }
          list.append(row);
        });
        message.textContent = list.childElementCount ? order.length + " of " + columns.length + " columns shown" : "No columns found.";
      }
      open("Columns", () => {
        if (!order.length) {
          message.textContent = "Choose at least one column.";
          return;
        }
        if (remember.checked) {
          prepareSave(true, order);
          return save.requestSubmit();
        }
        selected.value = order.join(",");
        form.requestSubmit();
      });
      search.oninput = draw;
      const tools = el("div", "", "qc-tools");
      tools.append(message, button("Reset to default", () => {
        const required = columns.filter(c => c.required && !defaults.includes(c.key)).map(c => c.key);
        order = required.concat(defaults.filter(key => columns.some(c => c.key === key)));
        search.value = "";
        draw();
        message.textContent = "Default columns restored. Apply to confirm.";
      }));
      body.append(labelled("Search columns", search, "sheet-field"), tools, list);
      if (save) {
        const label = el("label", "", "qc-remember");
        label.append(remember, "Remember these columns for this list");
        body.append(label);
      }
      draw();
      search.focus();
    });

    // A new document's initial output is not a live update. Announce after navigation.
    if (location.search) {
      const matches = bar.querySelector("[data-matches]");
      if (matches) {
        const text = matches.textContent;
        matches.textContent = "";
        requestAnimationFrame(() => { matches.textContent = text; });
      }
    }
  }
  document.querySelectorAll("[data-list-controls]").forEach(enhance);
})();
