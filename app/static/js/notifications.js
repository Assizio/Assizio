// Notification centre (#268, Task X2; docs/NOTES-NOTIFY-SPEC.md call 14): the top bar's unread count and panel.
//
// The count comes from GET /notifications/count on load and then every 60 seconds, but only while the tab is visible
// (document.visibilityState); returning to the tab fetches it at once. The badge stays hidden until the first answer,
// so a page without script never shows a false count. A click on the entry opens the panel (GET /notifications/panel,
// a server-escaped fragment) in its region; Escape or a click outside closes it and Escape returns focus to the
// entry. Without script the entry is a plain link to /notifications. The panel's Clear button (#318) is the one thing
// here that changes data: it marks every notification read.
(function () {
  "use strict";

  var POLL_MS = 60000;
  var entry = document.querySelector("[data-notif-entry]");
  if (!entry) {
    return;
  }
  var toggle = entry.querySelector("[data-notif-toggle]");
  var panel = entry.querySelector("[data-notif-panel]");
  var badge = entry.querySelector("[data-notif-count]");
  var open = false;
  var panelRequest = 0;

  function showCount(value) {
    var count = Number(value);
    if (!isFinite(count) || count < 0) {
      return;
    }
    badge.textContent = String(count);
    badge.setAttribute("aria-label", count + " unread");
    badge.classList.toggle("is-zero", count === 0);
    badge.hidden = false;
  }

  function fetchCount() {
    return fetch("/notifications/count", {
      credentials: "same-origin",
      cache: "no-store",
      headers: { Accept: "application/json" }
    })
      .then(function (response) {
        if (!response.ok) {
          throw new Error("count " + response.status);
        }
        return response.json();
      })
      .then(function (data) {
        showCount(data.unread);
      })
      .catch(function () {
        // Leave the last count in place; the next poll tries again.
      });
  }

  function loadPanel() {
    // A later request (or closing the panel) makes an earlier answer stale, so it is dropped (#400).
    var mine = ++panelRequest;
    panel.textContent = "Loading notifications.";
    fetch("/notifications/panel", {
      credentials: "same-origin",
      cache: "no-store",
      redirect: "manual",
      headers: { Accept: "text/html" }
    })
      .then(function (response) {
        // An expired session answers with a redirect to the sign-in page; never show that page in the popover.
        if (response.type === "opaqueredirect" || response.redirected || (response.status >= 300 && response.status < 400)) {
          if (mine === panelRequest && open) {
            panel.textContent = "Your session has ended. Sign in again to see your notifications.";
          }
          return null;
        }
        if (!response.ok) {
          throw new Error("panel " + response.status);
        }
        return response.text();
      })
      .then(function (html) {
        if (html === null || mine !== panelRequest || !open) {
          return;
        }
        // Parsed into nodes (scripts in parsed documents never run); the server escaped every value.
        var doc = new DOMParser().parseFromString(html, "text/html");
        var nodes = Array.prototype.map.call(doc.body.childNodes, function (node) {
          return document.importNode(node, true);
        });
        panel.replaceChildren.apply(panel, nodes);
        wireClear();
      })
      .catch(function () {
        if (mine !== panelRequest || !open) {
          return;
        }
        panel.textContent = "The notifications could not be loaded. Open the full list instead.";
      });
  }

  // #318: Clear marks everything read without leaving the page, then shows the panel and the count again.
  function wireClear() {
    var form = panel.querySelector("[data-notif-clear]");
    if (!form) {
      return;
    }
    form.addEventListener("submit", function (event) {
      event.preventDefault();
      var button = form.querySelector("button");
      if (button) { button.disabled = true; }
      fetch(form.getAttribute("action"), {
        method: "POST",
        credentials: "same-origin",
        body: new FormData(form),
        redirect: "manual"
      })
        .then(function () {
          fetchCount();
          loadPanel();
        })
        .catch(function () {
          if (button) { button.disabled = false; }
        });
    });
  }

  function setOpen(next) {
    open = next;
    toggle.setAttribute("aria-expanded", next ? "true" : "false");
    panel.hidden = !next;
    if (next) {
      loadPanel();
    } else {
      panelRequest++;
    }
  }

  function tick() {
    if (document.visibilityState === "visible") {
      fetchCount();
    }
  }

  toggle.setAttribute("aria-controls", panel.id);
  toggle.setAttribute("aria-expanded", "false");

  toggle.addEventListener("click", function (event) {
    // Modified clicks (new tab, new window) keep the link's own behaviour and open the full page.
    if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) {
      return;
    }
    event.preventDefault();
    setOpen(!open);
  });

  // A dialog above the page (the command palette) is a layer of its own: a click in it, or on its backdrop, is not a
  // click outside this panel, and Escape closes the dialog first (#872). app.js holds the rule for the other layers.
  document.addEventListener("click", function (event) {
    if (open && !entry.contains(event.target) && !(event.target.closest && event.target.closest("dialog"))) {
      setOpen(false);
    }
  });

  document.addEventListener("keydown", function (event) {
    if (event.key === "Escape" && open && !event.defaultPrevented && !document.querySelector("dialog[open]")) {
      event.preventDefault();
      setOpen(false);
      toggle.focus();
    }
  });

  document.addEventListener("visibilitychange", function () {
    if (document.visibilityState === "visible") {
      fetchCount();
    }
  });

  fetchCount();
  window.setInterval(tick, POLL_MS);
})();
