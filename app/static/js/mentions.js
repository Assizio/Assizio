// Mention suggestions for the Discussion textareas (X1, docs/NOTES-NOTIFY-SPEC.md call 8). Progressive: without
// script people type @ and the address. After "@" and three characters the textarea asks the mentions endpoint
// (data-mentions) and offers a listbox. Keys: Down and Up move, Enter or a click chooses (inserts "@email "),
// Escape closes. The textarea gets aria-controls and aria-activedescendant (not aria-expanded, which a textbox may not
// carry: #628 axe check). Names and emails go in as text only.
(function () {
  "use strict";

  var MIN_CHARS = 3;
  var WAIT_MS = 150;

  function setup(area) {
    var url = area.getAttribute("data-mentions");
    if (!url || area.getAttribute("data-mentions-ready")) return;
    area.setAttribute("data-mentions-ready", "1");
    var listId = (area.id || "comment-" + Math.random().toString(36).slice(2)) + "-mentions";
    var list = document.createElement("ul");
    list.id = listId;
    list.className = "mention-list";
    list.setAttribute("role", "listbox");
    list.setAttribute("aria-label", "People who can see this record");
    list.hidden = true;
    area.insertAdjacentElement("afterend", list);
    area.setAttribute("aria-autocomplete", "list");
    area.setAttribute("aria-controls", listId);

    var people = [];
    var active = -1;
    var start = -1;
    var seq = 0;
    var timer = null;

    function close() {
      list.hidden = true;
      list.textContent = "";
      people = [];
      active = -1;
      area.removeAttribute("aria-activedescendant");
    }

    function mark() {
      var nodes = list.querySelectorAll("[role='option']");
      for (var i = 0; i < nodes.length; i++) {
        nodes[i].setAttribute("aria-selected", i === active ? "true" : "false");
      }
      if (active >= 0 && nodes[active]) {
        area.setAttribute("aria-activedescendant", nodes[active].id);
        nodes[active].scrollIntoView({ block: "nearest" });
      } else {
        area.removeAttribute("aria-activedescendant");
      }
    }

    function show(found) {
      people = found;
      list.textContent = "";
      if (!found.length) {
        close();
        return;
      }
      found.forEach(function (person, index) {
        var option = document.createElement("li");
        option.id = listId + "-" + index;
        option.setAttribute("role", "option");
        option.setAttribute("aria-selected", "false");
        option.className = "mention-list__item";
        option.textContent = person.name + " (" + person.email + ")";
        option.addEventListener("mousedown", function (event) {
          event.preventDefault(); // keep the focus in the textarea
          choose(index);
        });
        list.appendChild(option);
      });
      list.hidden = false;
      active = 0;
      mark();
    }

    // The mention being typed: "@" at a word start, then the characters up to the caret.
    function tokenAtCaret() {
      var caret = area.selectionStart;
      var before = area.value.slice(0, caret);
      var match = /(^|\s)@([^\s]*)$/.exec(before);
      if (!match) return null;
      return { start: caret - match[2].length - 1, query: match[2] };
    }

    function update() {
      var token = tokenAtCaret();
      if (!token || token.query.length < MIN_CHARS) {
        close();
        return;
      }
      start = token.start;
      var mine = ++seq;
      fetch(url + "?q=" + encodeURIComponent(token.query), {
        credentials: "same-origin",
        headers: { Accept: "application/json" }
      }).then(function (response) {
        return response.ok ? response.json() : [];
      }).then(function (data) {
        if (mine !== seq) return; // a newer keystroke has asked again
        var found = Array.isArray(data) ? data.filter(function (p) {
          return p && typeof p.email === "string" && typeof p.name === "string";
        }) : [];
        show(found);
      }).catch(function () {
        if (mine === seq) close();
      });
    }

    function choose(index) {
      var person = people[index];
      if (!person || start < 0) return;
      var end = area.selectionStart;
      var insert = "@" + person.email + " ";
      area.value = area.value.slice(0, start) + insert + area.value.slice(end);
      var caret = start + insert.length;
      area.setSelectionRange(caret, caret);
      start = -1;
      close();
      area.focus();
    }

    area.addEventListener("input", function () {
      window.clearTimeout(timer);
      timer = window.setTimeout(update, WAIT_MS);
    });

    area.addEventListener("keydown", function (event) {
      if (list.hidden || !people.length) return;
      if (event.key === "ArrowDown") {
        event.preventDefault();
        active = (active + 1) % people.length;
        mark();
      } else if (event.key === "ArrowUp") {
        event.preventDefault();
        active = (active - 1 + people.length) % people.length;
        mark();
      } else if (event.key === "Enter") {
        event.preventDefault();
        choose(active < 0 ? 0 : active);
      } else if (event.key === "Escape") {
        event.preventDefault();
        event.stopPropagation();
        close();
      }
    });

    area.addEventListener("blur", function () {
      window.clearTimeout(timer);
      seq++; // an answer still on its way must not reopen the list on a textarea nobody is in (#406)
      close();
    });
  }

  function init() {
    var areas = document.querySelectorAll("textarea[data-mentions]");
    for (var i = 0; i < areas.length; i++) setup(areas[i]);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
