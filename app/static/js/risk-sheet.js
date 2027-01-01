// Progressive enhancement for DDR-048 Identity Risk Breakdown slide-over drawer.
// Enhances real <a href="/identities/{id}/risk" data-risk-sheet> links into dialog.sheet#risk-sheet;
// middle-click, modifier-click, no-JS, and fetch failures gracefully open the full server page.
(function () {
  "use strict";

  var dialog = document.getElementById("risk-sheet");
  if (!dialog || typeof dialog.showModal !== "function") {
    return;
  }

  var titleEl = dialog.querySelector("[data-risk-sheet-title]");
  var purposeEl = dialog.querySelector("[data-risk-sheet-purpose]");
  var bodyEl = dialog.querySelector("[data-risk-sheet-body]");
  var fullLink = dialog.querySelector("[data-risk-sheet-full]");
  var exploreLink = dialog.querySelector("[data-risk-sheet-explore]");
  var closeBtn = dialog.querySelector("[data-risk-sheet-close]");
  var returnTo = null;
  var requestSeq = 0;

  function closeSheet() {
    if (dialog.open) {
      dialog.close();
    }
  }

  dialog.addEventListener("close", function () {
    if (returnTo && typeof returnTo.focus === "function") {
      returnTo.focus({ preventScroll: true });
    }
    returnTo = null;
  });

  if (closeBtn) {
    closeBtn.addEventListener("click", closeSheet);
  }

  dialog.addEventListener("click", function (event) {
    if (event.target === dialog) {
      closeSheet();
    }
  });

  function openSheet(link) {
    var href = link.getAttribute("href");
    if (!href) {
      return;
    }
    returnTo = link;
    requestSeq += 1;
    var seq = requestSeq;

    if (titleEl) {
      titleEl.textContent = link.getAttribute("data-risk-title") || "Identity risk breakdown";
    }
    if (purposeEl) {
      purposeEl.textContent = "Explainable 0–100 risk score, toxic combinations, and remediation links.";
    }
    if (bodyEl) {
      bodyEl.textContent = "";
      var loading = document.createElement("p");
      loading.className = "quiet";
      loading.textContent = "Loading risk breakdown…";
      bodyEl.appendChild(loading);
    }
    if (fullLink) {
      fullLink.setAttribute("href", href.replace(/\/risk$/, ""));
    }
    if (exploreLink) {
      exploreLink.hidden = true;
    }

    if (!dialog.open) {
      dialog.showModal();
    }
    if (titleEl) {
      titleEl.focus({ preventScroll: true });
    }

    var sep = href.indexOf("?") === -1 ? "?" : "&";
    fetch(href + sep + "partial=1", {
      credentials: "same-origin",
      headers: { "X-Assizio-Sheet": "1" },
    })
      .then(function (resp) {
        if (!resp.ok) {
          throw new Error("HTTP " + resp.status);
        }
        return resp.text();
      })
      .then(function (html) {
        if (seq !== requestSeq || !bodyEl) {
          return;
        }
        var doc = new DOMParser().parseFromString(html, "text/html");
        var root = doc.querySelector("[data-risk-breakdown]");
        if (!root) {
          window.location.assign(href);
          return;
        }
        bodyEl.textContent = "";
        bodyEl.appendChild(document.importNode(root, true));
        var name = root.getAttribute("data-identity-name");
        var sub = root.getAttribute("data-identity-sub");
        var idUrl = root.getAttribute("data-identity-url");
        var expUrl = root.getAttribute("data-explorer-url");
        if (titleEl && name) {
          titleEl.textContent = name;
        }
        if (purposeEl && sub) {
          purposeEl.textContent = sub + " · Explainable identity risk breakdown";
        }
        if (fullLink && idUrl) {
          fullLink.setAttribute("href", idUrl);
        }
        if (exploreLink) {
          if (expUrl) {
            exploreLink.setAttribute("href", expUrl);
            exploreLink.hidden = false;
          } else {
            exploreLink.hidden = true;
          }
        }
      })
      .catch(function () {
        if (seq === requestSeq) {
          closeSheet();
          window.location.assign(href);
        }
      });
  }

  document.addEventListener("click", function (event) {
    if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) {
      return;
    }
    var link = event.target && event.target.closest ? event.target.closest("a[data-risk-sheet]") : null;
    if (!link) {
      return;
    }
    event.preventDefault();
    openSheet(link);
  });
})();
