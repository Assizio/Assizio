// Small progressive enhancements shared by every page. The app works without JavaScript.
(function () {
  "use strict";

  var reduceMotion = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;

  // ---- keyboard stops inside a box, in page order: what Tab reaches in an open drawer or the command palette ----
  var TAB_STOPS = 'a[href], button:not([disabled]), input:not([disabled]):not([type="hidden"]), select:not([disabled]), ' +
                  'textarea:not([disabled]), summary, [tabindex]';
  function isShown(el) {
    return el.getClientRects().length > 0 && window.getComputedStyle(el).visibility !== "hidden";
  }
  function tabStops(box) {
    return Array.prototype.filter.call(box.querySelectorAll(TAB_STOPS), function (el) {
      if (el.tabIndex < 0 || el.closest("[inert]")) { return false; }
      var closed = el.closest("details:not([open])");  // only the summary of a closed disclosure can be reached
      if (closed && el !== closed.querySelector("summary")) { return false; }
      return isShown(el);
    });
  }
  // Tab past the last stop goes to the first, and back; from outside the box it goes in.
  function wrapTab(event, box) {
    var stops = tabStops(box);
    if (!stops.length) { event.preventDefault(); return; }
    var at = stops.indexOf(document.activeElement);
    var edge = event.shiftKey ? 0 : stops.length - 1;
    if (at !== edge && box.contains(document.activeElement)) { return; }
    event.preventDefault();
    stops[event.shiftKey ? stops.length - 1 : 0].focus();
  }

  // ---- theme switch (top bar): Auto / Light / Dark, with a short crossfade ----
  function currentChoice() {
    try { return window.localStorage.getItem("theme-choice") || "system"; } catch (e) { return "system"; }
  }
  function applyChoice(choice) {
    var root = document.documentElement;
    if (choice === "light" || choice === "dark") {
      root.setAttribute("data-theme", choice);
    } else {
      root.removeAttribute("data-theme");
    }
    try {
      if (choice === "system") { window.localStorage.removeItem("theme-choice"); }
      else { window.localStorage.setItem("theme-choice", choice); }
    } catch (e) { /* storage blocked: the choice lasts for this page only */ }
    document.querySelectorAll("[data-theme-choice]").forEach(function (btn) {
      btn.setAttribute("aria-pressed", btn.getAttribute("data-theme-choice") === choice ? "true" : "false");
    });
  }
  document.querySelectorAll("[data-theme-choice]").forEach(function (btn) {
    btn.hidden = false;
    btn.addEventListener("click", function () {
      var choice = btn.getAttribute("data-theme-choice");
      if (document.startViewTransition && !reduceMotion) {
        document.startViewTransition(function () { applyChoice(choice); });
      } else {
        applyChoice(choice);
      }
    });
  });
  var themeSwitch = document.querySelector(".theme-switch");
  if (themeSwitch) { themeSwitch.hidden = false; }
  applyChoice(currentChoice());

  // ---- density (account menu, 3.0.0): Comfortable or Compact, kept in this browser like the theme ----
  function applyDensity(choice) {
    var root = document.documentElement;
    if (choice === "compact") { root.setAttribute("data-density", "compact"); } else { root.removeAttribute("data-density"); }
    try {
      if (choice === "compact") { window.localStorage.setItem("density-choice", "compact"); }
      else { window.localStorage.removeItem("density-choice"); }
    } catch (e) { /* storage blocked: the choice lasts for this page only */ }
    document.querySelectorAll("[data-density-choice]").forEach(function (btn) {
      btn.setAttribute("aria-pressed", btn.getAttribute("data-density-choice") === choice ? "true" : "false");
    });
  }
  document.querySelectorAll("[data-density-choice]").forEach(function (btn) {
    btn.addEventListener("click", function () { applyDensity(btn.getAttribute("data-density-choice")); });
  });
  document.querySelectorAll(".density-switch").forEach(function (group) { group.hidden = false; });
  applyDensity(document.documentElement.getAttribute("data-density") === "compact" ? "compact" : "comfortable");

  // ---- the shell's navigation (3.0.0, DESIGN.md section 7). From 1024 px the contextual panel sits beside the rail
  // and its Hide button folds it away (remembered in this browser); the path bar's panel button brings it back. Below
  // 1024 px the same button, and More on the phone's bottom bar, open the navigation as a drawer: the panel beside the
  // rail on a tablet, the rail and panel together on a phone. Scrim and Escape close it; focus goes back. While the
  // drawer is closed the part that is off screen is inert; while it is open Tab stays inside it (#858). ----
  var body = document.body;
  var root = document.documentElement;
  var toggles = Array.prototype.slice.call(document.querySelectorAll("[data-nav-toggle]"));
  var hideBtn = document.querySelector("[data-panel-hide]");
  var sidebar = document.getElementById("sidebar");
  var scrim = document.querySelector("[data-nav-close]");
  var hasPanel = !!document.querySelector(".panel-nav");
  var inSettings = !!document.querySelector(".settings-nav");
  var narrow = window.matchMedia("(max-width: 1023.98px)");
  var phone = window.matchMedia("(max-width: 599.98px)");
  var lastToggle = null;
  // X11: when the Settings list is taller than the window, open it with the current page in view. Only the list
  // scrolls; the page itself stays where it is.
  (function () {
    var list = document.querySelector(".settings-nav__list");
    var current = list && list.querySelector('[aria-current="page"]');
    if (!current) { return; }
    function reveal() {
      if (list.scrollTop > 0 || list.scrollHeight <= list.clientHeight) { return; }
      var top = current.getBoundingClientRect().top - list.getBoundingClientRect().top;
      if (top < 0 || top + current.offsetHeight > list.clientHeight) {
        list.scrollTop = top - (list.clientHeight - current.offsetHeight) / 2;
      }
    }
    // Measure once the web font has loaded, since it changes every row's height.
    if (document.fonts && document.fonts.ready) { document.fonts.ready.then(reveal); } else { window.addEventListener("load", reveal); }
  })();
  function navOpen() { return body.getAttribute("data-nav") === "open"; }
  // On a phone the whole navigation is the drawer; on a tablet the rail stays in view and only the panel, or the
  // Settings list, is. From 1024 px there is no drawer, so nothing is inert.
  function syncInert() {
    var open = navOpen();
    sidebar.inert = phone.matches && !open;
    sidebar.querySelectorAll(".panel-nav, .settings-nav").forEach(function (panel) {
      panel.inert = narrow.matches && !phone.matches && !open;
    });
    document.querySelectorAll(".main-col, .phonebar, .skip-link").forEach(function (behind) { behind.inert = open; });
  }
  // Focus goes back to the control that opened the drawer, or to the one that does its job at this width.
  function focusToggle() {
    if (lastToggle && isShown(lastToggle)) { lastToggle.focus(); return; }
    var other = toggles.filter(isShown)[0];
    if (other) { other.focus(); }
  }
  function setNav(open, returnFocus) {
    if (!sidebar) { return; }
    if (open) {
      body.setAttribute("data-nav", "open");
      if (scrim) { scrim.hidden = false; }
      syncInert();
      toggles.forEach(function (t) { t.setAttribute("aria-expanded", "true"); });
      // The brand link precedes the rail items and is hidden when a panel exists.
      // On tablets the rail is already visible, so enter the newly opened panel.
      var first = sidebar.querySelector(".panel-nav .panel-item, .settings-nav input")
        || sidebar.querySelector(".rail__item, .settings-nav__back");
      if (first) { first.focus(); }
    } else {
      body.removeAttribute("data-nav");
      if (scrim) { scrim.hidden = true; }
      syncInert();
      toggles.forEach(function (t) { t.setAttribute("aria-expanded", "false"); });
      if (returnFocus) { focusToggle(); }
    }
  }
  function panelHidden() { return root.getAttribute("data-panel") === "hidden"; }
  function setPanelHidden(hidden) {
    if (hidden) { root.setAttribute("data-panel", "hidden"); } else { root.removeAttribute("data-panel"); }
    try {
      if (hidden) { window.localStorage.setItem("panel-choice", "hidden"); }
      else { window.localStorage.removeItem("panel-choice"); }
    } catch (e) { /* storage blocked */ }
    syncToggles();
  }
  // The path bar's button shows where it does something: below 1024 px whenever there is a panel or settings list,
  // from 1024 px only while the panel is hidden. The phone's More button always shows.
  function syncToggles() {
    toggles.forEach(function (t) {
      if (t.classList.contains("menu-btn")) {
        t.hidden = !(hasPanel || inSettings) || (!narrow.matches && !panelHidden());
        t.setAttribute("aria-expanded", narrow.matches ? String(navOpen()) : String(!panelHidden()));
      } else {
        t.hidden = false;
      }
    });
    if (hideBtn) { hideBtn.hidden = narrow.matches; hideBtn.setAttribute("aria-expanded", "true"); }
  }
  if (sidebar) {
    toggles.forEach(function (t) {
      t.addEventListener("click", function () {
        lastToggle = t;
        if (!narrow.matches && t.classList.contains("menu-btn")) { setPanelHidden(false); return; }
        setNav(!navOpen(), false);
      });
    });
    if (hideBtn) {
      hideBtn.addEventListener("click", function () {
        setPanelHidden(true);
        var back = document.querySelector(".menu-btn");
        if (back) { back.focus(); }
      });
    }
    if (scrim) { scrim.addEventListener("click", function () { setNav(false, true); }); }
    narrow.addEventListener("change", function () {
      var wasInside = navOpen() && sidebar.contains(document.activeElement);
      if (!narrow.matches && navOpen()) { setNav(false, false); }
      syncInert();
      syncToggles();
      // Widening past a panel the person had hidden takes the focused link off screen with it.
      if (wasInside && !narrow.matches && panelHidden()) { focusToggle(); }
    });
    phone.addEventListener("change", syncInert);
    document.addEventListener("keydown", function (event) {
      if (event.key !== "Tab" || event.altKey || event.ctrlKey || event.metaKey) { return; }
      if (navOpen() && !document.querySelector("dialog[open]")) { wrapTab(event, sidebar); }
    });
    syncInert();
    syncToggles();
  }

  // ---- Settings: "Find a setting" narrows the list as the person types (3.0.0). Without script the list is whole. ----
  var findBox = document.querySelector("[data-settings-find]");
  if (findBox) {
    findBox.hidden = false;
    var findInput = findBox.querySelector("input");
    var none = document.querySelector("[data-settings-none]");
    findInput.addEventListener("input", function () {
      var q = findInput.value.trim().toLowerCase();
      var any = false;
      document.querySelectorAll("[data-settings-cat]").forEach(function (cat) {
        var catMatch = cat.querySelector("h3").textContent.toLowerCase().indexOf(q) !== -1;
        var shown = 0;
        cat.querySelectorAll("[data-settings-item]").forEach(function (a) {
          var hit = !q || catMatch || a.textContent.toLowerCase().indexOf(q) !== -1;
          a.parentNode.hidden = !hit;
          if (hit) { shown += 1; }
        });
        cat.hidden = shown === 0;
        if (shown) { any = true; }
      });
      if (none) { none.hidden = any; }
    });
  }

  // ---- menus (<details class="menu">): Escape and a click outside close them ----
  function closeMenus(except, returnFocus) {
    document.querySelectorAll("details.menu[open]").forEach(function (menu) {
      if (menu === except) { return; }
      // A menu item that opened a sheet (Save view, Copy link) can still hold focus when the sheet closes; closing
      // its menu then hands focus to the menu button so it never falls back to the page.
      var holds = menu.contains(document.activeElement);
      menu.open = false;
      if (returnFocus || holds) { var s = menu.querySelector("summary"); if (s) { s.focus(); } }
    });
  }
  document.addEventListener("click", function (event) {
    // The command palette opens over a menu without closing it, so a click in the palette leaves the menu alone.
    if (event.target.closest && event.target.closest("[data-palette]")) { return; }
    var inside = event.target.closest && event.target.closest("details.menu");
    closeMenus(inside, false);
  });
  document.querySelectorAll("details.shared-rename").forEach(function (menu) {
    menu.addEventListener("toggle", function () {
      if (!menu.open) { return; }
      var input = menu.querySelector('input[type="text"]');
      if (input) { input.focus(); input.select(); }
    });
  });

  // ---- Escape closes one layer, the top one (#872): tooltips first, then an open menu, then the drawer. While a
  // dialog is open (a panel, the palette) Escape belongs to the dialog alone (2.40.0), so nothing behind it moves or
  // takes focus. Whatever uses the key calls preventDefault, and every other handler of Escape on the page
  // (notifications.js, explorer-canvas.js) leaves a key that was already used alone. ----
  document.addEventListener("keydown", function (event) {
    if (event.key !== "Escape" || event.defaultPrevented) { return; }
    if (document.querySelector("dialog[open]")) { return; }
    var openHover = document.querySelectorAll("details.hover-tip[open]");
    if (openHover.length) {
      openHover.forEach(function (d) { d.open = false; });
      event.preventDefault();
      return;
    }
    var card = document.getElementById("aurora-hover-card");
    if (card && !card.hidden) {
      card.hidden = true;
      event.preventDefault();
      return;
    }
    var tips = document.querySelectorAll(".tip:not(.dismissed):hover, .tip:not(.dismissed):focus-within");
    tips.forEach(function (tip) { tip.classList.add("dismissed"); });
    if (tips.length) { event.preventDefault(); return; }
    if (document.querySelector("details.menu[open]")) { event.preventDefault(); closeMenus(null, true); return; }
    if (navOpen()) { event.preventDefault(); setNav(false, true); }
  });
  document.querySelectorAll(".tip").forEach(function (tip) {
    tip.addEventListener("mouseleave", function () { tip.classList.remove("dismissed"); });
    tip.addEventListener("focusout", function () { tip.classList.remove("dismissed"); });
  });

  // ---- DDR-030: WCAG 1.4.13 hover/focus/click progressive disclosure ([data-hover-tip] & [data-hover-detail]) ----
  (function () {
    function positionHoverTip(details) {
      var panel = details.querySelector(".hover-tip__panel");
      if (!panel) { return; }
      details.classList.remove("is-right", "is-above");
      var rect = panel.getBoundingClientRect();
      if (rect.right > window.innerWidth - 12) { details.classList.add("is-right"); }
      rect = panel.getBoundingClientRect();
      if (rect.bottom > window.innerHeight - 12) { details.classList.add("is-above"); }
    }
    document.querySelectorAll("details[data-hover-tip]").forEach(function (details) {
      var closeTimer = null;
      var openTimer = null;
      var pinned = false;
      function open() {
        window.clearTimeout(closeTimer);
        if (!details.open) {
          document.querySelectorAll("details[data-hover-tip][open]").forEach(function (other) {
            if (other !== details) { other.open = false; }
          });
          details.open = true;
        }
        positionHoverTip(details);
      }
      function scheduleClose() {
        window.clearTimeout(openTimer);
        if (pinned) { return; }
        closeTimer = window.setTimeout(function () { details.open = false; }, 160);
      }
      details.addEventListener("mouseenter", function () {
        window.clearTimeout(closeTimer);
        openTimer = window.setTimeout(open, 90);
      });
      details.addEventListener("mouseleave", scheduleClose);
      details.addEventListener("focusout", function (event) {
        if (!details.contains(event.relatedTarget)) {
          pinned = false;
          details.open = false;
        }
      });
      details.addEventListener("toggle", function () {
        if (details.open) { positionHoverTip(details); } else { pinned = false; }
      });
      var trigger = details.querySelector("summary");
      if (trigger) {
        trigger.addEventListener("click", function () {
          window.clearTimeout(openTimer);  // a pending hover must not open the tip again after Escape closes it
          pinned = !details.open;
        });
      }
    });
    document.addEventListener("click", function (event) {
      var inside = event.target.closest && event.target.closest("details[data-hover-tip]");
      document.querySelectorAll("details[data-hover-tip][open]").forEach(function (d) {
        if (d !== inside) { d.open = false; }
      });
    });

    // Floating WCAG 1.4.13 hover/focus card for compact marks ([data-hover-detail]).
    var detailTriggers = document.querySelectorAll("[data-hover-detail]");
    if (detailTriggers.length) {
      var card = document.createElement("div");
      card.id = "aurora-hover-card";
      card.className = "hover-card";
      card.setAttribute("role", "tooltip");
      card.hidden = true;
      document.body.appendChild(card);
      var hideTimer = null;
      var activeTrigger = null;
      function showCard(el) {
        window.clearTimeout(hideTimer);
        var text = el.getAttribute("data-hover-detail");
        if (!text) { return; }
        activeTrigger = el;
        card.textContent = text;
        card.hidden = false;
        var r = el.getBoundingClientRect();
        var cr = card.getBoundingClientRect();
        var x = Math.min(Math.max(8, r.left), Math.max(8, window.innerWidth - cr.width - 12));
        var y = r.bottom + 6;
        if (y + cr.height > window.innerHeight - 12) { y = Math.max(8, r.top - cr.height - 6); }
        card.style.setProperty("--tip-x", Math.round(x) + "px");
        card.style.setProperty("--tip-y", Math.round(y) + "px");
      }
      function scheduleHide() {
        hideTimer = window.setTimeout(function () {
          card.hidden = true;
          activeTrigger = null;
        }, 160);
      }
      card.addEventListener("mouseenter", function () { window.clearTimeout(hideTimer); });
      card.addEventListener("mouseleave", scheduleHide);
      detailTriggers.forEach(function (el) {
        // Suppress duplicate native browser tooltip once JS takes over, preserving aria/visually-hidden text.
        if (el.hasAttribute("title") && !el.hasAttribute("data-keep-title")) {
          el.setAttribute("data-native-title", el.getAttribute("title"));
          el.removeAttribute("title");
        }
        el.addEventListener("mouseenter", function () { showCard(el); });
        el.addEventListener("mouseleave", scheduleHide);
        el.addEventListener("focus", function () { showCard(el); });
        el.addEventListener("blur", function () { if (activeTrigger === el) { scheduleHide(); } });
      });
    }
  })();

  // ---- destructive actions: <form data-confirm="message"> asks before submitting ----
  // (Inline onsubmit handlers are blocked by the Content-Security-Policy, so one listener here.)
  document.addEventListener("submit", function (event) {
    var form = event.target;
    var message = form && form.getAttribute && form.getAttribute("data-confirm");
    if (message && !window.confirm(message)) {
      event.preventDefault();
    }
  });

  // ---- forms (2.27.0, review item F1): a second submit while the first is on its way is ignored, so a double
  // click cannot create two records. Buttons are marked aria-disabled rather than disabled, because a disabled
  // submitter would drop its own name and value from the form data. The mark clears after 8 s (a response that
  // downloads a file leaves the page in place) and when the page comes back from the browser's history. ----
  function releaseForm(form) {
    form.removeAttribute("data-submitting");
    form.querySelectorAll("[data-submit-lock]").forEach(function (b) {
      b.removeAttribute("aria-disabled");
      b.removeAttribute("data-submit-lock");
    });
  }
  document.addEventListener("submit", function (event) {
    var form = event.target;
    if (event.defaultPrevented || !form || !form.getAttribute || (form.getAttribute("method") || "").toLowerCase() !== "post") { return; }
    if (form.hasAttribute("data-submitting")) { event.preventDefault(); return; }
    form.setAttribute("data-submitting", "");
    form.querySelectorAll("button[type=submit], button:not([type]), input[type=submit]").forEach(function (b) {
      b.setAttribute("aria-disabled", "true");
      b.setAttribute("data-submit-lock", "");
    });
    window.setTimeout(function () { releaseForm(form); }, 8000);
  });
  window.addEventListener("pageshow", function () {
    document.querySelectorAll("form[data-submitting]").forEach(releaseForm);
  });
  // After a failed save the summary of what to fix takes focus, and each of its links moves focus to its field.
  var summary = document.getElementById("form-errors");
  if (summary) {
    summary.focus();
    summary.querySelectorAll("a[href^='#']").forEach(function (link) {
      link.addEventListener("click", function (event) {
        var target = document.getElementById(link.getAttribute("href").slice(1));
        if (!target) { return; }
        event.preventDefault();
        target.focus();
        target.scrollIntoView({block: "center", behavior: reduceMotion ? "auto" : "smooth"});
      });
    });
  }

  // ---- flash message: shown in the page without script; here it becomes a toast that can be closed ----
  var flash = document.querySelector("main .flash");
  if (flash) {
    var holder = document.createElement("div");
    holder.className = "toasts";
    flash.classList.add("toast");
    var text = document.createElement("span");
    while (flash.firstChild) { text.appendChild(flash.firstChild); }
    flash.appendChild(text);
    var close = document.createElement("button");
    close.type = "button";
    close.className = "toast__close";
    close.setAttribute("aria-label", "Dismiss");
    close.textContent = "\u00d7";
    flash.appendChild(close);
    holder.appendChild(flash);
    body.appendChild(holder);
    var leave = function () {
      if (flash.classList.contains("is-leaving")) { return; }
      flash.classList.add("is-leaving");
      window.setTimeout(function () { holder.remove(); }, 200);
    };
    close.addEventListener("click", leave);
    var timer = window.setTimeout(leave, 8000);
    flash.addEventListener("mouseenter", function () { window.clearTimeout(timer); });
    flash.addEventListener("focusin", function () { window.clearTimeout(timer); });
  }

  // ---- Home: the one orchestrated arrival (the content is already visible; this only animates it in) ----
  var home = document.querySelector(".home");
  if (home) { home.classList.add("is-arriving"); }
  // 2.30.0: the sign-in panel and My items have one arrival each, the same way.
  document.querySelectorAll(".login, .my-items").forEach(function (screen) { screen.classList.add("is-arriving"); });

  // ---- help pages (2.31.0) ----
  // The header is the page's one arrival.
  document.querySelectorAll(".help-head").forEach(function (head) { head.classList.add("is-arriving"); });
  // "On this page" marks the section being read. Choosing a link in a disclosure closes it.
  var tocLinks = Array.prototype.slice.call(document.querySelectorAll("a[data-toc]"));
  if (tocLinks.length && "IntersectionObserver" in window) {
    var markSection = function (id) {
      tocLinks.forEach(function (link) {
        if (link.getAttribute("href") === "#" + id) { link.setAttribute("aria-current", "true"); }
        else { link.removeAttribute("aria-current"); }
      });
    };
    // The section marked is the first one, in page order, inside the band near the top of the window.
    var sectionList = Array.prototype.slice.call(document.querySelectorAll(".hsec[id]"));
    var inBand = {};
    var sectionSpy = new IntersectionObserver(function (entries) {
      entries.forEach(function (entry) { inBand[entry.target.id] = entry.isIntersecting; });
      for (var i = 0; i < sectionList.length; i++) {
        if (inBand[sectionList[i].id]) { markSection(sectionList[i].id); return; }
      }
    }, {rootMargin: "-90px 0px -65% 0px"});
    sectionList.forEach(function (section) { sectionSpy.observe(section); });
  }
  tocLinks.forEach(function (link) {
    link.addEventListener("click", function () {
      var holder = link.closest("details");
      if (holder) { holder.open = false; }
    });
  });
  // Looping figures play only while on screen, only when motion is allowed, and stop when paused. Without
  // script, or under reduced motion, they show their last frame and have no button.
  document.querySelectorAll("[data-loop]").forEach(function (figure) {
    var button = figure.querySelector("[data-loop-toggle]");
    var userPaused = false;
    var onScreen = false;
    var setPlaying = function (playing) {
      figure.classList.toggle("is-playing", playing);
      if (!button) { return; }
      button.querySelector("span").textContent = playing ? "Pause" : "Play";
      button.querySelector("use").setAttribute("href", "/static/icons/sprite.svg#" + (playing ? "i-pause" : "i-play"));
    };
    var update = function () { setPlaying(onScreen && !userPaused && !reduceMotion); };
    if (reduceMotion || !("IntersectionObserver" in window)) { setPlaying(false); return; }
    if (button) {
      button.hidden = false;
      button.addEventListener("click", function () { userPaused = figure.classList.contains("is-playing"); update(); });
    }
    new IntersectionObserver(function (entries) {
      entries.forEach(function (entry) { onScreen = entry.isIntersecting; update(); });
    }, {threshold: 0.35}).observe(figure);
  });
  // Copy on code blocks: the button stays hidden without script or without the clipboard.
  if (navigator.clipboard && window.isSecureContext !== false) {
    document.querySelectorAll("[data-copy]").forEach(function (button) {
      var block = button.closest(".code");
      var code = block && block.querySelector("pre code");
      if (!code) { return; }
      var label = button.querySelector("span");
      label.setAttribute("aria-live", "polite");
      button.hidden = false;
      button.addEventListener("click", function () {
        var done = function (text) {
          label.textContent = text;
          window.setTimeout(function () { label.textContent = "Copy"; }, 1600);
        };
        navigator.clipboard.writeText(code.textContent).then(function () { done("Copied"); }, function () { done("Copy failed"); });
      });
    });
  }

  // ---- list filter bar (2.25.0): a chip's remove link is a plain link to the list without that filter;
  // here the chip first leaves with a short animation. The result count ticks once as the page arrives. ----
  document.querySelectorAll("[data-chip-remove]").forEach(function (link) {
    link.addEventListener("click", function (event) {
      if (reduceMotion || event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) { return; }
      var chip = link.closest(".fchip");
      if (!chip) { return; }
      event.preventDefault();
      chip.classList.add("is-leaving");
      window.setTimeout(function () { window.location.assign(link.href); }, 150);
    });
  });
  // The Search button is hidden when script runs, and a hidden default button does not submit on Enter.
  document.querySelectorAll(".filterbar__form input[type=search]").forEach(function (input) {
    input.addEventListener("keydown", function (event) {
      if (event.key !== "Enter" || !input.form || event.isComposing) { return; }
      event.preventDefault();
      if (input.form.requestSubmit) { input.form.requestSubmit(); } else { input.form.submit(); }
    });
  });
  var resultCount = document.querySelector(".result__count output");
  if (resultCount && !reduceMotion) { resultCount.classList.add("is-ticking"); }

  // ---- filter builder (2.39.0): design call 27. The field list gains a search field that is a combobox over a
  // grouped listbox; a field, operator, back or chip link loads the next step in place (fetch, DOMParser,
  // importNode, replaceWith) instead of reloading the list; the value search filters the tick boxes as you type
  // and asks the server for its list only when the delivered list was capped. Each answer is checked against a
  // request counter, and a fetch that fails, is not 200, or carries no panel follows the link as an ordinary
  // page. Without script none of this is needed: the fields, operators and chips stay links and the values one
  // GET form. New nodes arrive only as importNode of the server's own panel, never as markup built from text.
  // The shared key handler already closes an open menu and returns focus to its summary, so there is no other.
  (function () {
    var rows = document.querySelectorAll("[data-builder]");
    if (!rows.length) { return; }
    var SPEAK = 400;   // the status line speaks once, 400 ms after the last keystroke
    var request = 0;   // an answer is only used while it is still the newest request

    function plural(word, n) { return n === 1 ? "1 " + word : n + " " + word + "s"; }
    function menuOf(row) { return row.querySelector("details[data-builder-menu]"); }
    function panelOf(row) { return row.querySelector("[data-builder-panel]"); }
    function say(row, text) {
      var line = row.querySelector("[data-builder-status]");
      if (line) { line.textContent = text; }
    }
    // An option counts while it and its group are shown.
    function fieldOptions(scope) {
      return Array.prototype.filter.call(scope.querySelectorAll('[role="option"]'), function (option) {
        if (option.hidden) { return false; }
        var group = option.closest('[role="group"]');
        return !group || !group.hidden;
      });
    }
    function setCurrent(panel, input, option) {
      panel.querySelectorAll('[role="option"]').forEach(function (other) {
        if (other !== option) { other.setAttribute("aria-selected", "false"); }
      });
      if (!option) {
        input.removeAttribute("aria-activedescendant");
        return;
      }
      option.setAttribute("aria-selected", "true");
      input.setAttribute("aria-activedescendant", option.id);
      option.scrollIntoView({block: "nearest"});
    }
    // Focus goes to the field search, or to the step's first control: an operator link, else the first box the
    // person can tick or type in.
    function focusTarget(panel) {
      var search = panel.querySelector("#fb-search");
      if (search && panel.querySelector("[data-builder-fields]")) { return search; }
      var op = panel.querySelector("[data-builder-op]");
      if (op) { return op; }
      var values = panel.querySelector("[data-builder-values]");
      if (!values) { return null; }
      return values.querySelector('input[type="checkbox"], input[type="text"], input[type="date"], input[type="number"]');
    }

    // 1. The field list: a combobox over a grouped listbox, filtered by every word typed.
    function enhanceFields(row, panel) {
      var menu = menuOf(row);
      var input = panel.querySelector("#fb-search");
      var list = panel.querySelector("[data-builder-fields]");
      if (!menu || !input || !list) { return; }
      input.hidden = false;
      input.setAttribute("role", "combobox");
      input.setAttribute("aria-controls", "fb-fields");
      input.setAttribute("aria-autocomplete", "list");
      input.setAttribute("aria-expanded", menu.open ? "true" : "false");
      list.setAttribute("role", "listbox");
      list.setAttribute("aria-labelledby", "fb-title");
      list.querySelectorAll("[data-builder-group]").forEach(function (group) {
        var label = group.querySelector(".fb-group__label");
        group.setAttribute("role", "group");
        if (label && label.id) { group.setAttribute("aria-labelledby", label.id); }
      });
      list.querySelectorAll("[data-builder-field]").forEach(function (link) {
        link.setAttribute("role", "option");
        link.setAttribute("aria-selected", "false");
        link.tabIndex = -1;
      });
      list.querySelectorAll("ul").forEach(function (items) {
        items.setAttribute("role", "presentation");
        items.querySelectorAll("li").forEach(function (item) { item.setAttribute("role", "presentation"); });
      });
      var timer = null;
      function filterFields() {
        var words = input.value.trim().toLowerCase().split(/\s+/).filter(Boolean);
        list.querySelectorAll("[data-builder-field]").forEach(function (link) {
          var text = link.getAttribute("data-text") || "";
          link.hidden = !words.every(function (word) { return text.indexOf(word) !== -1; });
        });
        list.querySelectorAll("[data-builder-group]").forEach(function (group) {
          group.hidden = !group.querySelector('[role="option"]:not([hidden])');
        });
        var options = fieldOptions(list);
        setCurrent(panel, input, options[0] || null);
        window.clearTimeout(timer);
        timer = window.setTimeout(function () { say(row, plural("field", options.length)); }, SPEAK);
      }
      input.addEventListener("input", filterFields);
      // Only these keys are taken; typing, deleting and the caret stay the browser's.
      input.addEventListener("keydown", function (event) {
        if (event.isComposing) { return; }
        var options = fieldOptions(list);
        var at = options.indexOf(panel.querySelector('[role="option"][aria-selected="true"]'));
        if (event.key === "ArrowDown" || event.key === "ArrowUp") {
          if (!options.length) { return; }
          event.preventDefault();
          var step = event.key === "ArrowDown" ? 1 : -1;
          setCurrent(panel, input, options[(at + step + options.length) % options.length]);
        } else if (event.key === "Home" || event.key === "End") {
          if (!options.length) { return; }
          event.preventDefault();
          setCurrent(panel, input, event.key === "Home" ? options[0] : options[options.length - 1]);
        } else if (event.key === "Enter") {
          var picked = at >= 0 ? options[at] : options[0];
          if (!picked) { return; }
          event.preventDefault();
          follow(row, picked.href, {});
        }
      });
    }

    // 4. The value search: filter the tick boxes at once, and ask the server for its list only when the
    // delivered one was capped. Ticks made before that swap are kept.
    function enhanceValues(row, panel) {
      var search = panel.querySelector("[data-builder-valsearch]");
      var values = panel.querySelector("[data-builder-values]");
      if (!search || !values || !search.form) { return; }
      var timer = null;
      function filterValues() {
        var text = search.value.trim().toLowerCase();
        var shown = 0;
        values.querySelectorAll(".fb-options").forEach(function (fieldset) {
          var inFieldset = 0;
          fieldset.querySelectorAll("label").forEach(function (label) {
            label.hidden = !!text && label.textContent.toLowerCase().indexOf(text) === -1;
            if (!label.hidden) { inFieldset += 1; }
          });
          fieldset.hidden = inFieldset === 0;
          shown += inFieldset;
        });
        return shown;
      }
      function keepTicks(form) {
        var ticks = [];
        form.querySelectorAll('input[type="checkbox"]').forEach(function (box) {
          if (box.checked) { ticks.push({name: box.name, value: box.value}); }
        });
        return ticks;
      }
      function reliveTicks(fresh, ticks) {
        var form = fresh.querySelector("[data-builder-values]");
        if (!form) { return; }
        ticks.forEach(function (tick) {
          var box = null;
          form.querySelectorAll('input[type="checkbox"]').forEach(function (other) {
            if (!box && other.name === tick.name && other.value === tick.value) { box = other; }
          });
          if (box) { box.checked = true; return; }
          // A tick the new list does not show still has to be applied, so it travels as a hidden field.
          var hidden = document.createElement("input");
          hidden.type = "hidden";
          hidden.name = tick.name;
          hidden.value = tick.value;
          form.appendChild(hidden);
        });
      }
      search.addEventListener("input", function () {
        var shown = filterValues();
        window.clearTimeout(timer);
        timer = window.setTimeout(function () { say(row, plural("value", shown)); }, SPEAK);
      });
      search.form.addEventListener("submit", function (event) {
        event.preventDefault();
        if (!values.hasAttribute("data-builder-truncated")) {
          say(row, plural("value", filterValues()));   // every value is already on the page
          return;
        }
        var ticks = keepTicks(values);
        var href = search.form.action + "?" + new URLSearchParams(new FormData(search.form)).toString();
        follow(row, href, {backToSearch: true, after: function (fresh) { reliveTicks(fresh, ticks); }});
      });
    }

    function enhancePanel(row) {
      var panel = panelOf(row);
      if (!panel) { return; }
      enhanceFields(row, panel);
      enhanceValues(row, panel);
    }

    // 3. Load the address of the next step and swap the panel for the one the server renders.
    function follow(row, href, options) {
      var mine = ++request;
      options = options || {};
      fetch(href, {credentials: "same-origin", headers: {Accept: "text/html"}})
        .then(function (response) {
          if (mine !== request) { return; }
          if (!response || response.status !== 200) { window.location.assign(href); return; }
          return response.text().then(function (text) {
            if (mine !== request) { return; }
            var doc = new DOMParser().parseFromString(text, "text/html");
            var next = doc.querySelector("[data-builder-panel]");
            if (!next) { window.location.assign(href); return; }
            swap(row, document.importNode(next, true), options, href);
          });
        })
        .catch(function () {
          if (mine !== request) { return; }
          window.location.assign(href);
        });
    }

    function swap(row, next, options, href) {
      var current = panelOf(row);
      if (!current) { window.location.assign(href); return; }
      current.replaceWith(next);
      var fresh = panelOf(row);
      if (options.after) { options.after(fresh); }
      enhancePanel(row);
      var menu = menuOf(row);
      if (options.openMenu && menu && !menu.open) { menu.open = true; }
      if (options.backToSearch) {
        var search = fresh.querySelector("[data-builder-valsearch]");
        if (search) {
          search.focus();
          var end = search.value.length;
          if (typeof search.setSelectionRange === "function") { search.setSelectionRange(end, end); }
        }
      } else {
        var target = focusTarget(fresh);
        if (target) { target.focus(); }
      }
      var title = fresh.querySelector(".add-filter__title");
      if (title) { say(row, title.textContent.trim()); }
    }

    Array.prototype.forEach.call(rows, function (row) {
      var menu = menuOf(row);
      var delivered = panelOf(row);
      if (!menu || !delivered) { return; }
      var initial = delivered.cloneNode(true);   // the panel exactly as the page was served
      var deliveredStep = menu.open && !delivered.querySelector("[data-builder-fields]");
      enhancePanel(row);

      menu.addEventListener("toggle", function () {
        var panel = panelOf(row);
        var search = panel.querySelector("#fb-search");
        if (menu.open) {
          if (search) { search.setAttribute("aria-expanded", "true"); }
          var target = focusTarget(panel);
          if (target) { target.focus(); }
          return;
        }
        if (search) { search.setAttribute("aria-expanded", "false"); }
        if (!deliveredStep) {
          panel.replaceWith(initial.cloneNode(true));
          enhancePanel(row);
        }
      });

      row.addEventListener("click", function (event) {
        if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) { return; }
        if (!event.target.closest) { return; }
        var link = event.target.closest("[data-builder-field], [data-builder-op], [data-builder-back], a.fchip__text");
        if (!link || link.tagName !== "A" || !link.href) { return; }
        event.preventDefault();
        var fromChip = link.classList.contains("fchip__text");
        if (fromChip && !menu.open) { menu.open = true; }
        follow(row, link.href, {openMenu: fromChip});
      });
    });
  })();

  // ---- tables: copy each column heading onto its cells so narrow screens can stack rows as cards ----
  document.querySelectorAll(".table-wrap > table").forEach(function (table) {
    if (table.classList.contains("is-cards")) { return; }  // DDR-018: a list of records lays out its own phone card
    var head = table.tHead && table.tHead.rows[0];
    if (!head) { return; }
    var labels = [];
    Array.prototype.forEach.call(head.cells, function (cell) {
      var span = cell.colSpan || 1;
      for (var i = 0; i < span; i++) { labels.push(cell.textContent.trim()); }
    });
    Array.prototype.forEach.call(table.tBodies, function (tbody) {
      Array.prototype.forEach.call(tbody.rows, function (row) {
        var col = 0;
        Array.prototype.forEach.call(row.cells, function (cell) {
          if (cell.colSpan === 1 && labels[col]) { cell.setAttribute("data-label", labels[col]); }
          col += cell.colSpan || 1;
        });
      });
    });
    table.classList.add("is-stackable");
  });

  // ---- DDR-020: a list too wide for its panel scrolls sideways with the tick box, ID and name pinned on the left.
  // Nothing changes while the columns fit. The wrapper gains is-overflowing only when they do not (many columns
  // chosen, a smaller window), is-scrolled once moved, and has-more while columns remain to the right.
  // A plain table keeps its look: it pins nothing, but a box of it that scrolls is a named keyboard stop too (#882). ----
  var wideQuery = window.matchMedia("(min-width: 761px)");
  function titleIndex(row) {
    var cells = row.cells;
    for (var i = 0; i < cells.length; i++) {
      if (cells[i].getAttribute("data-card") === "title" || cells[i].classList.contains("c-title")) { return i; }
    }
    for (var j = 0; j < cells.length; j++) {
      if (!cells[j].classList.contains("c-select") && cells[j].querySelector("a[href]")) { return j; }
    }
    return 0;
  }
  function fitTable(wrap) {
    var table = wrap.querySelector(":scope > table.list");
    var head = table && table.tHead && table.tHead.rows[0];
    var first = table && table.tBodies[0] && table.tBodies[0].rows[0];
    var rows = table ? Array.prototype.slice.call(table.rows) : [];
    rows.forEach(function (row) {
      Array.prototype.forEach.call(row.cells, function (cell) {
        if (cell.classList.contains("is-pinned")) {
          cell.classList.remove("is-pinned", "is-pinned-last");
          cell.style.left = "";
        }
      });
    });
    if (table && wideQuery.matches) { labelCutCells(wrap); }
    var over = !!(table && wideQuery.matches && wrap.scrollWidth > wrap.clientWidth + 1);
    wrap.classList.toggle("is-overflowing", over);
    if (!over || !head || !first) { updateEdges(wrap); return; }
    // Pin the tick box (when there is one) and the name. Columns between them, such as the ID, slide under the name.
    var title = titleIndex(first);
    var pins = [];
    if (title > 0 && first.cells[0].classList.contains("c-select")) { pins.push(0); }
    if (title <= 3) { pins.push(title); }
    var widths = pins.map(function (i) { return head.cells[i] ? head.cells[i].getBoundingClientRect().width : 0; });
    var total = widths.reduce(function (a, b) { return a + b; }, 0);
    if (pins.length && total <= wrap.clientWidth * 0.5) {
      rows.forEach(function (row) {
        var left = 0;
        pins.forEach(function (i, k) {
          var cell = row.cells[i];
          if (!cell || cell.colSpan > 1) { return; }
          cell.classList.add("is-pinned");
          cell.style.left = left + "px";
          if (k === pins.length - 1) { cell.classList.add("is-pinned-last"); }
          left += widths[k];
        });
      });
    }
    updateEdges(wrap);
  }
  function labelCutCells(wrap) {
    // A cell cut off with an ellipsis shows its full text on hover; screen readers already read the whole text.
    Array.prototype.forEach.call(wrap.querySelectorAll(":scope > table.list > tbody > tr > td"), function (cell) {
      if (cell.hasAttribute("data-cut")) { cell.removeAttribute("title"); cell.removeAttribute("data-cut"); }
      if (!cell.title && cell.scrollWidth > cell.clientWidth + 1) {
        cell.title = cell.textContent.replace(/\s+/g, " ").trim();
        cell.setAttribute("data-cut", "");
      }
    });
  }
  function scrollsSideways(wrap) {
    return wrap.scrollWidth > wrap.clientWidth + 1 && /auto|scroll/.test(window.getComputedStyle(wrap).overflowX);
  }
  function updateEdges(wrap) {
    var over = wrap.classList.contains("is-overflowing");
    wrap.classList.toggle("is-scrolled", over && wrap.scrollLeft > 0);
    wrap.classList.toggle("has-more", over && wrap.scrollLeft + wrap.clientWidth < wrap.scrollWidth - 1);
    // A long list scrolls inside its card (X7): fade the foot while rows remain below, so the cut-off row reads as "more".
    // Only a capped box fades: a table a few pixels taller than its box is not "more rows" (#628 recheck).
    var capped = window.getComputedStyle(wrap).maxHeight !== "none";
    wrap.classList.toggle("has-more-below", capped && wrap.scrollHeight > wrap.clientHeight + 1 &&
      wrap.scrollTop + wrap.clientHeight < wrap.scrollHeight - 1);
    // A box that scrolls can be scrolled from the keyboard: it takes focus as a named region (WCAG 2.1.1).
    var scrolls = (capped && wrap.scrollHeight > wrap.clientHeight + 1) || over || scrollsSideways(wrap);
    if (scrolls && !wrap.hasAttribute("tabindex")) {
      var card = wrap.closest(".card, section, fieldset"), heading = card && card.querySelector("h2, h3, legend");
      var caption = wrap.querySelector("caption");
      wrap.setAttribute("tabindex", "0");
      wrap.setAttribute("role", "region");
      wrap.setAttribute("aria-label", ((caption || heading) ? (caption || heading).textContent.replace(/\s+/g, " ").trim() : "Table"));
      wrap.setAttribute("data-scroll-focus", "");
    } else if (!scrolls && wrap.hasAttribute("data-scroll-focus")) {
      wrap.removeAttribute("tabindex"); wrap.removeAttribute("role"); wrap.removeAttribute("aria-label");
      wrap.removeAttribute("data-scroll-focus");
    }
  }
  // Every table box: a list may scroll sideways, and any long table (the Audit log, Owner confirmation) is capped.
  var wideWraps = Array.prototype.filter.call(document.querySelectorAll(".table-wrap"), function (wrap) {
    return !!wrap.querySelector(":scope > table");
  });
  wideWraps.forEach(function (wrap) {
    fitTable(wrap);
    wrap.addEventListener("scroll", function () { updateEdges(wrap); }, { passive: true });
  });
  if (wideWraps.length) {
    var refit = function () { wideWraps.forEach(fitTable); };
    if (window.ResizeObserver) {
      var pending = false;
      var observer = new ResizeObserver(function () {
        if (pending) { return; }
        pending = true;
        window.requestAnimationFrame(function () { pending = false; refit(); });
      });
      // The table as well as its box: a longer value widens the table while the box stays as it was.
      wideWraps.forEach(function (wrap) { observer.observe(wrap); observer.observe(wrap.querySelector(":scope > table")); });
    } else {
      window.addEventListener("resize", refit);
    }
    if (document.fonts && document.fonts.ready) { document.fonts.ready.then(refit); }
  }

  // ---- DDR-021: form sheets. A field shown only for some values (data-show-if="field:value", or "field:!value") is
  // hidden until then, unless it already holds a value. A sheet of three or more sections gains a Sections outline
  // beside it (or a row of chips above it when there is no room), with how many fields each section has filled. ----
  function fieldFilled(el) {
    if (el.type === "checkbox" || el.type === "radio") { return el.checked; }
    if (el.tagName === "SELECT") { return el.value !== "" && Array.prototype.some.call(el.options, function (o) { return o.value === ""; }); }
    return el.value.trim() !== "";
  }
  function sheetFields(scope) {
    return Array.prototype.filter.call(scope.querySelectorAll("input, select, textarea"), function (el) {
      if (/^(hidden|submit|button|reset|file)$/.test(el.type) || el.hasAttribute("data-sheet-skip")) { return false; }
      if (el.tagName === "SELECT" && !Array.prototype.some.call(el.options, function (o) { return o.value === ""; })) { return false; }
      return !el.closest(".field-hidden, .is-off, [hidden]");
    });
  }
  // A group of tick boxes or radio buttons counts as one field: those sharing a name, or a data-sheet-group.
  function sheetCounts(scope) {
    var fields = new Map();
    sheetFields(scope).forEach(function (el) {
      var choice = el.type === "checkbox" || el.type === "radio";
      var key = (choice && (el.getAttribute("data-sheet-group") || el.name)) || el;
      fields.set(key, fields.get(key) || fieldFilled(el));
    });
    return [Array.from(fields.values()).filter(Boolean).length, fields.size];
  }
  document.querySelectorAll("form [data-show-if]").forEach(function (cell) {
    // When a group opens or closes, the whole group (and its note) follows the same source field.
    var rule = cell.getAttribute("data-show-if").split(":");
    var source = document.getElementById(rule[0]);
    if (!source) { return; }
    var negate = rule[1].charAt(0) === "!";
    var wanted = negate ? rule[1].slice(1) : rule[1];
    var group = cell.getAttribute("data-show-group");
    function apply() {
      // A group that already holds a value stays open whatever the source says, so nothing saved is ever hidden.
      var held = !!group && Array.prototype.some.call(document.querySelectorAll('[data-show-group="' + group + '"]:not([data-show-if^="' + rule[0] + ':!"])'), function (c) {
        return Array.prototype.some.call(c.querySelectorAll("input, select, textarea"), fieldFilled);
      });
      var show = negate ? (source.value !== wanted && !held) : (source.value === wanted || held);
      cell.classList.toggle("is-off", !show);
    }
    source.addEventListener("change", apply);
    apply();
  });
  document.querySelectorAll("form.form-sheet").forEach(function (form) {
    var sections = Array.prototype.filter.call(form.children, function (el) {
      return el.tagName === "FIELDSET" && el.querySelector(":scope > legend");
    });
    var foot = form.querySelector(":scope > .form-actions");
    var total = foot ? document.createElement("span") : null;
    if (total) { total.className = "form-filled"; foot.appendChild(total); }
    var links = [];
    if (sections.length >= 3) {
      var wrap = document.createElement("div");
      wrap.className = "form-sheet-layout";
      form.parentNode.insertBefore(wrap, form);
      wrap.appendChild(form);
      var outline = document.createElement("nav");
      outline.className = "form-outline";
      outline.setAttribute("aria-label", "Form sections");
      var outlineTitle = document.createElement("p");
      outlineTitle.className = "form-outline__title";
      outlineTitle.setAttribute("aria-hidden", "true");
      outlineTitle.textContent = "Sections";
      outline.append(outlineTitle, document.createElement("ol"));
      var chips = document.createElement("nav");
      chips.className = "form-chips";
      chips.setAttribute("aria-label", "Jump to a form section");
      chips.hidden = true;
      sections.forEach(function (fs, i) {
        if (!fs.id) { fs.id = "form-section-" + (i + 1); }
        var title = Array.prototype.filter.call(fs.querySelector(":scope > legend").childNodes, function (n) {
          return n.nodeType === 3;
        }).map(function (n) { return n.textContent; }).join(" ").replace(/\s+/g, " ").trim();
        [outline.querySelector("ol"), chips].forEach(function (parent) {
          var a = document.createElement("a");
          a.href = "#" + fs.id;
          var name = document.createElement("span");
          name.textContent = title;
          var count = document.createElement("span");
          count.className = "form-outline-count";
          count.setAttribute("aria-hidden", "true");
          var spoken = document.createElement("span");
          spoken.className = "visually-hidden";
          a.append(name, count, spoken);
          if (parent.tagName === "OL") { var li = document.createElement("li"); li.appendChild(a); parent.appendChild(li); } else { parent.appendChild(a); }
          links.push({ section: fs, link: a, count: count, spoken: spoken });
        });
      });
      wrap.appendChild(outline);
      wrap.parentNode.insertBefore(chips, wrap);
      var narrow = function () {
        var tight = wrap.getBoundingClientRect().width < 1000;
        wrap.classList.toggle("is-narrow", tight);
        chips.hidden = !tight;
      };
      narrow();
      if (window.ResizeObserver) { new ResizeObserver(narrow).observe(wrap.parentNode); } else { window.addEventListener("resize", narrow); }
      var mark = function (fs) {
        links.forEach(function (l) { if (l.section === fs) { l.link.setAttribute("aria-current", "location"); } else { l.link.removeAttribute("aria-current"); } });
      };
      mark(sections[0]);
      if (window.IntersectionObserver) {
        // The topmost section in the reading band is the current one.
        var inBand = new Set();
        var seen = new IntersectionObserver(function (entries) {
          entries.forEach(function (e) { if (e.isIntersecting) { inBand.add(e.target); } else { inBand.delete(e.target); } });
          var first = sections.find(function (fs) { return inBand.has(fs); });
          if (first) { mark(first); }
        }, { rootMargin: "-20% 0px -70% 0px" });
        sections.forEach(function (fs) { seen.observe(fs); });
      }
    }
    function recount() {
      var sum = 0;
      var cache = new Map();
      sections.forEach(function (fs) {
        var counts = sheetCounts(fs);
        cache.set(fs, counts);
        sum += counts[0];
      });
      links.forEach(function (l) {
        var c = cache.get(l.section);
        l.count.textContent = c[0] + "/" + c[1];
        l.spoken.textContent = ", " + c[0] + " of " + c[1] + " filled";
        l.link.classList.toggle("has-values", c[0] > 0);
      });
      if (total) { total.textContent = sum + (sum === 1 ? " field filled" : " fields filled"); }
    }
    recount();
    form.addEventListener("input", recount);
    form.addEventListener("change", function () { window.requestAnimationFrame(recount); });
  });

  // ---- strips that scroll sideways (tabs, pills, chips): fade the edge that has more, and bring the current item into view.
  (function () {
    var strips = Array.prototype.slice.call(document.querySelectorAll(".tabs, .sugg-strip ul, .type-strip ul, .views, .form-chips"));
    if (!strips.length) { return; }
    function cue(strip) {
      var more = strip.scrollWidth > strip.clientWidth + 1;
      if (!more && strip.scrollLeft > 0) { strip.scrollLeft = 0; }
      strip.classList.toggle("cue-start", more && strip.scrollLeft > 1);
      strip.classList.toggle("cue-end", more && strip.scrollLeft + strip.clientWidth < strip.scrollWidth - 1);
    }
    function measureAll() {
      strips.forEach(cue);
    }
    strips.forEach(function (strip) {
      var current = strip.querySelector('[aria-current="page"], [aria-current="true"], .active, [aria-selected="true"]');
      if (current && strip.scrollWidth > strip.clientWidth + 1) {
        var left = current.offsetLeft - strip.offsetLeft;
        if (left + current.offsetWidth > strip.clientWidth) { strip.scrollLeft = left - 24; }
      }
      cue(strip);
      strip.addEventListener("scroll", function () { cue(strip); }, { passive: true });
    });
    if (window.ResizeObserver) {
      var ro = new ResizeObserver(function (entries) { entries.forEach(function (e) { cue(e.target); }); });
      strips.forEach(function (strip) { ro.observe(strip); });
    }
    // #951: a web font that arrives after first layout can narrow tabs without changing the strip's own box size.
    if (document.fonts && document.fonts.ready) {
      document.fonts.ready.then(function () {
        measureAll();
        window.requestAnimationFrame(measureAll);
      });
      if (typeof document.fonts.addEventListener === "function") {
        document.fonts.addEventListener("loadingdone", measureAll);
      }
    }
  })();

  // ---- trend graphs (14 Dec 2026): a crosshair and the day's figure on hover, touch and the arrow keys.
  // svg_charts.line(compact=True) writes every point as data-points ([x, y, day, value] in viewBox units) and a hidden
  // crosshair. Without script each chart is a picture with the same figures in its table. With script the chart is a
  // slider over the days, so a screen reader passes the arrow keys through and reads each day's value text; Escape
  // hides the read-out (WCAG 1.4.13).
  function fmtCount(n) { return Number(n).toLocaleString("en-GB"); }
  Array.prototype.forEach.call(document.querySelectorAll(".trend__chart svg[data-points]"), function (svg) {
    var pts;
    try { pts = JSON.parse(svg.getAttribute("data-points")); } catch (e) { return; }
    if (!pts || !pts.length) { return; }
    var box = svg.viewBox.baseVal, wrap = svg.parentNode;
    var hover = svg.querySelector(".chart__hover"), cross = svg.querySelector(".chart__cross");
    var halo = svg.querySelector(".chart__halo"), dot = svg.querySelector(".chart__dot");
    if (!hover || !cross) { return; }
    var tip = document.createElement("div");
    tip.className = "chart-tip"; tip.setAttribute("aria-hidden", "true");
    var tipDay = document.createElement("strong"), tipValue = document.createElement("span");
    tip.appendChild(tipDay); tip.appendChild(tipValue); wrap.appendChild(tip);
    svg.setAttribute("tabindex", "0");
    svg.setAttribute("role", "slider");
    svg.setAttribute("aria-valuemin", "1");
    svg.setAttribute("aria-valuemax", String(pts.length));
    var current = pts.length - 1;
    function valueText(i) {
      var p = pts[i], prev = i > 0 ? pts[i - 1] : null, diff = prev ? p[3] - prev[3] : 0;
      return fmtCount(p[3]) + (prev && diff ? " (" + (diff > 0 ? "+" : "−") + fmtCount(Math.abs(diff)) + " on the day before)" : "");
    }
    function setValue(i) {
      svg.setAttribute("aria-valuenow", String(i + 1));
      svg.setAttribute("aria-valuetext", pts[i][2] + ": " + valueText(i));
    }
    setValue(current);

    function show(i) {
      current = Math.max(0, Math.min(pts.length - 1, i));
      var p = pts[current];
      cross.setAttribute("x1", p[0]); cross.setAttribute("x2", p[0]);
      halo.setAttribute("cx", p[0]); halo.setAttribute("cy", p[1]);
      dot.setAttribute("cx", p[0]); dot.setAttribute("cy", p[1]);
      svg.classList.add("is-reading");
      tipDay.textContent = p[2];
      tipValue.textContent = valueText(current);
      var share = p[0] / box.width;
      tip.classList.toggle("is-left", share > 0.6);
      tip.style.setProperty("--tip-x", (share * 100).toFixed(1) + "%");
      tip.classList.add("is-shown");
      setValue(current);
    }
    function hide() { svg.classList.remove("is-reading"); tip.classList.remove("is-shown"); }
    // Escape that puts the read-out away is used up, so nothing under it closes as well (#872).
    function hideOnEscape(e) {
      var above = document.querySelector("dialog[open]");
      if (e.key !== "Escape" || e.defaultPrevented || above || !tip.classList.contains("is-shown")) { return; }
      e.preventDefault();
      hide();
    }
    function fromPointer(e) {
      var r = svg.getBoundingClientRect();
      var x = (e.clientX - r.left) / r.width * box.width, best = 0, gap = Infinity;
      for (var i = 0; i < pts.length; i++) {
        var d = Math.abs(pts[i][0] - x);
        if (d < gap) { gap = d; best = i; }
      }
      show(best);
    }
    svg.addEventListener("pointermove", fromPointer);
    svg.addEventListener("pointerdown", fromPointer);
    svg.addEventListener("pointerleave", function (e) { if (e.pointerType !== "touch") { hide(); } });
    svg.addEventListener("focus", function () { show(current); });
    svg.addEventListener("blur", hide);
    svg.addEventListener("keydown", function (e) {
      if (e.key === "ArrowLeft") { e.preventDefault(); show(current - 1); }
      else if (e.key === "ArrowRight") { e.preventDefault(); show(current + 1); }
      else if (e.key === "Home") { e.preventDefault(); show(0); }
      else if (e.key === "End") { e.preventDefault(); show(pts.length - 1); }
      else { hideOnEscape(e); }
    });
    document.addEventListener("keydown", hideOnEscape);
  });

  // ---- trend graphs: the source cross-check matrix shows one pair's card beside it (all of them without script) ----
  Array.prototype.forEach.call(document.querySelectorAll(".trend-gaps"), function (gaps) {
    var cells = gaps.querySelectorAll("[data-trend-pick]");
    if (!cells.length) { return; }
    gaps.classList.add("is-picking");
    function pick(id) {
      Array.prototype.forEach.call(gaps.querySelectorAll(".trend-gaps__cards > .card.trend"), function (c) {
        c.classList.toggle("is-picked", c.id === id);
      });
      Array.prototype.forEach.call(cells, function (a) {
        var on = a.getAttribute("data-trend-pick") === id;
        a.classList.toggle("is-current", on);
        if (on) { a.setAttribute("aria-current", "true"); } else { a.removeAttribute("aria-current"); }
      });
    }
    Array.prototype.forEach.call(cells, function (a) {
      a.addEventListener("click", function (e) { e.preventDefault(); pick(a.getAttribute("data-trend-pick")); });
    });
    // Start on the largest gap: the pair most worth a look.
    var start = cells[0], most = -1;
    Array.prototype.forEach.call(cells, function (a) {
      var n = parseInt((a.textContent || "").replace(/[^0-9]/g, ""), 10);
      if (!isNaN(n) && n > most) { most = n; start = a; }
    });
    var hash = window.location.hash.slice(1);
    pick(hash && gaps.querySelector("[data-trend-pick='" + hash.replace(/[^a-z0-9-]/gi, "") + "']") ? hash : start.getAttribute("data-trend-pick"));
  });

  // ==== studio build (issue 628): home ====
  // The first three figures switch the work queue in place. Every queue is already on the page; the links work without script.
  document.addEventListener("click", function (event) {
    var link = event.target.closest && event.target.closest("[data-home-queues] a[data-queue]");
    if (!link || event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    var chosen = document.getElementById("queue-" + link.getAttribute("data-queue"));
    if (!chosen) return;
    event.preventDefault();
    Array.prototype.forEach.call(document.querySelectorAll(".home-queue"), function (panel) { panel.hidden = panel !== chosen; });
    Array.prototype.forEach.call(link.parentNode.querySelectorAll("a[data-queue]"), function (other) {
      if (other === link) other.setAttribute("aria-current", "true"); else other.removeAttribute("aria-current");
    });
    if (window.history && history.replaceState) history.replaceState(null, "", link.getAttribute("href"));
  });
  // ==== end home ====

  // ==== studio build (issue 628): connectors ====
  // ==== end connectors ====

  // ==== studio build (issue 628): software ====
  // ==== end software ====

  // ==== studio build (issue 628): records ====
  // ==== end records ====

  // ---- command palette (2.32.0); 2.37.0 groups from /search/all: Ctrl+K or Cmd+K, or the top bar's search
  // button, opens <dialog data-palette>. Focus stays in the field (a combobox); arrow keys move the current
  // result (aria-activedescendant and aria-selected), Enter opens it, Escape closes and focus goes back where
  // it was. Go to and Help are filtered here; each type's results come as one group per type, built into
  // data-palette-results. Without script the plain search form stays (Staff only ever have that form). ----
  (function () {
    var palette = document.querySelector("dialog[data-palette]");
    if (!palette || typeof palette.showModal !== "function") { return; }
    var opener = document.querySelector("[data-palette-open]");
    var input = palette.querySelector("[data-palette-input]");
    var resultsBox = palette.querySelector("[data-palette-results]");
    var empty = palette.querySelector("[data-palette-empty]");
    var liveStatus = palette.querySelector("[data-palette-status]");
    var plainForm = document.querySelector(".appbar .search-form");
    var returnTo = null;
    var active = null;
    var request = 0;
    var timer = null;
    var search = null;  // the AbortController of the request in flight
    var statusTimer = null;
    var pending = false;
    var moved = false;  // manual selection since the last change to the field
    var preferred = null;

    if (opener) {
      if (plainForm) { plainForm.hidden = true; }
      opener.hidden = false;
      if (/Mac|iPhone|iPad/.test(navigator.platform || "")) {
        var keys = opener.querySelector("[data-palette-keys]");
        if (keys) { keys.textContent = "\u2318 K"; }
      }
      opener.addEventListener("click", function () { openPalette(); });
    }

    function visibleOptions() {
      return Array.prototype.filter.call(palette.querySelectorAll('[role="option"]'), function (option) {
        if (option.hidden) { return false; }
        var group = option.closest('[role="group"]');
        return !group || !group.hidden;
      });
    }
    function setActive(option) {
      if (active) { active.setAttribute("aria-selected", "false"); }
      active = option || null;
      if (active) {
        active.setAttribute("aria-selected", "true");
        input.setAttribute("aria-activedescendant", active.id);
        active.scrollIntoView({block: "nearest"});
      } else {
        input.removeAttribute("aria-activedescendant");
      }
    }
    function choose(option) {
      moved = true;
      setActive(option);
    }
    function announce() {
      window.clearTimeout(statusTimer);
      statusTimer = window.setTimeout(function () {
        var count = visibleOptions().length;
        liveStatus.textContent = count === 1 ? "1 result" : count + " results";
      }, 400);
    }
    function refresh() {
      palette.querySelectorAll("[data-palette-group]").forEach(function (group) {
        group.hidden = !group.querySelector('[role="option"]:not([hidden])');
      });
      var options = visibleOptions();
      empty.hidden = options.length > 0 || pending || !input.value.trim();
      if (!active || options.indexOf(active) === -1) { setActive(preferred || options[0]); }
      announce();
    }
    function option(id, href, className) {
      var link = document.createElement("a");
      link.href = href;
      link.id = id;
      link.setAttribute("role", "option");
      link.setAttribute("aria-selected", "false");
      link.tabIndex = -1;
      if (className) { link.className = className; }
      return link;
    }
    function textEl(tag, text, className) {
      var el = document.createElement(tag);
      el.textContent = text;
      if (className) { el.className = className; }
      return el;
    }
    function allowedLink(href) {
      // The search route supplies the scoped company and optional SaaS context.
      if (typeof href === "string" && /^\/software\/[a-f0-9]{64}\?company_id=[1-9][0-9]*(&delivery=saas)?$/.test(href)) { return true; }
      return typeof href === "string" && /^\/(assets\/[0-9]+|my-assets|teams\/[0-9]+|contracts\/[0-9]+|requests\/[0-9]+|licences\/[0-9]+|people\/[0-9]+|suppliers\/[0-9]+|(locations|search)\?[^#\s]*)$/.test(href);
    }
    function showGroups(groups, page) {
      while (resultsBox.firstChild) { resultsBox.removeChild(resultsBox.firstChild); }
      groups.forEach(function (group) {
        var kind = String(group.kind || "");
        if (!/^[a-z]+$/.test(kind)) { return; }
        var box = document.createElement("div");
        box.setAttribute("role", "group");
        box.setAttribute("aria-labelledby", "palette-g-r-" + kind);
        box.setAttribute("data-palette-group", "r-" + kind);
        var heading = textEl("div", String(group.label || ""), "palette__group");
        heading.id = "palette-g-r-" + kind;
        heading.setAttribute("role", "presentation");
        box.appendChild(heading);
        (Array.isArray(group.results) ? group.results : []).forEach(function (result, i) {
          if (!allowedLink(result.href)) { return; }
          var link = option("palette-r-" + kind + "-" + i, result.href);
          link.appendChild(textEl("span", String(result.label || "")));
          if (result.detail) { link.appendChild(textEl("small", String(result.detail))); }
          box.appendChild(link);
        });
        resultsBox.appendChild(box);
      });
      if (groups.length && allowedLink(page)) {
        var all = option("palette-r-all", page, "palette__all");
        all.appendChild(textEl("span", "See every result on the results page"));
        resultsBox.appendChild(all);
      }
    }
    function fetchGroups(query) {
      var mine = ++request;
      window.clearTimeout(timer);
      if (search) { search.abort(); }  // a superseded search is dropped, not left to queue behind the new one
      search = null;
      if (query.length < 2) {
        pending = false;
        showGroups([], "");
        return;
      }
      pending = true;
      timer = window.setTimeout(function () {
        search = window.AbortController ? new window.AbortController() : null;
        fetch("/search/all?q=" + encodeURIComponent(query), {credentials: "same-origin", headers: {Accept: "application/json"},
                                                             signal: search ? search.signal : undefined})
          .then(function (response) { return response.ok ? response.json() : Promise.reject(response.status); })
          .then(function (data) {
            if (mine !== request) { return; }
            pending = false;
            showGroups(Array.isArray(data.groups) ? data.groups : [], typeof data.page === "string" ? data.page : "");
            if (!moved) { setActive(null); }  // the top result becomes current unless the person chose another
            refresh();
          })
          .catch(function () {
            if (mine !== request) { return; }
            pending = false;
            showGroups([], "");
            refresh();
          });
      }, 150);
    }
    function filter() {
      var query = input.value.trim();
      var words = query.toLowerCase().replace(/\?$/, "").split(/\s+/).filter(Boolean);
      var phrase = words.join(" ");
      preferred = null;
      // Never submit a stale record when Enter beats the next search response.
      setActive(null);
      showGroups([], "");
      palette.querySelectorAll("[data-text]").forEach(function (link) {
        var text = link.getAttribute("data-text");
        link.hidden = !words.every(function (word) { return text.indexOf(word) !== -1; });
        if (!phrase || link.hidden || !link.dataset.page) { return; }
        if (link.dataset.page === phrase || (!preferred && link.dataset.tasks.split("|").includes(phrase))) {
          preferred = link;
        }
      });
      moved = false;
      fetchGroups(query);
      refresh();
    }
    function openPalette() {
      if (palette.open) { return; }
      returnTo = document.activeElement;
      // A modal dialog closes an open popover, so focus goes back to the popover's button rather than into it.
      var popover = returnTo && returnTo.closest("[popover]");
      if (popover) { returnTo = document.querySelector('[popovertarget="' + popover.id + '"]') || returnTo; }
      input.value = "";
      setActive(null);
      filter();
      palette.showModal();
      input.focus();
    }
    function go(link) {
      if (!link) { return; }
      palette.close();
      window.location.assign(link.href);
    }

    input.addEventListener("input", filter);
    input.addEventListener("keydown", function (event) {
      if (event.isComposing) { return; }
      var options = visibleOptions();
      var at = options.indexOf(active);
      if (event.key === "ArrowDown" || event.key === "ArrowUp") {
        event.preventDefault();
        if (!options.length) { return; }
        var step = event.key === "ArrowDown" ? 1 : -1;
        choose(options[(at + step + options.length) % options.length]);
      } else if (event.key === "Enter") {
        event.preventDefault();
        go(active);
      }
    });
    palette.addEventListener("mousemove", function (event) {
      var link = event.target.closest && event.target.closest('[role="option"]');
      if (link && link !== active) { choose(link); }
    });
    palette.addEventListener("click", function (event) {
      if (event.target === palette) { palette.close(); return; }
      var link = event.target.closest && event.target.closest('[role="option"]');
      if (link && !event.ctrlKey && !event.metaKey && !event.shiftKey) { palette.close(); }
    });
    // #887: the phone's Close button, and Tab kept between it and the field (the field alone on wider screens).
    var closer = palette.querySelector("[data-palette-close]");
    if (closer) { closer.addEventListener("click", function () { palette.close(); }); }
    palette.addEventListener("keydown", function (event) {
      if (event.key !== "Tab" || event.altKey || event.ctrlKey || event.metaKey) { return; }
      event.preventDefault();
      var stops = [input, closer].filter(function (el) { return el && isShown(el); });
      var at = stops.indexOf(document.activeElement);
      var next = at === -1 ? 0 : (at + (event.shiftKey ? stops.length - 1 : 1)) % stops.length;
      stops[next].focus();
    });
    palette.addEventListener("close", function () {
      if (palette.open) { return; }
      request++;
      window.clearTimeout(timer);
      window.clearTimeout(statusTimer);
      liveStatus.textContent = "";
      // The browser gives focus back itself, unless the control it came from has gone. Focus can then still read as
      // the closed palette's own field.
      var lost = document.activeElement === document.body || palette.contains(document.activeElement);
      if (returnTo && document.contains(returnTo) && lost) { returnTo.focus(); }
    });
    // Ctrl+K or Cmd+K: two keys, so no single-key shortcut (WCAG 2.1.4). Not while another dialog is open.
    document.addEventListener("keydown", function (event) {
      if (!(event.ctrlKey || event.metaKey) || event.altKey || event.shiftKey || (event.key || "").toLowerCase() !== "k") { return; }
      if (!palette.open && document.querySelector("dialog[open]")) { return; }
      event.preventDefault();
      if (palette.open) { palette.close(); } else { openPalette(); }
    });
  })();
})();
