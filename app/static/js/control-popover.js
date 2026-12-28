/* Native buttons handle opening, Escape, light dismissal and focus traversal. */
(function () {
  "use strict";
  if (!("popover" in HTMLElement.prototype)) return;

  document.querySelectorAll("button.control-trigger[popovertarget]").forEach(function (trigger) {
    const panel = trigger.popoverTargetElement;
    if (!panel || !panel.matches(".control-popover[popover]")) return;

    function place() {
      const rect = trigger.getBoundingClientRect();
      const x = (rect.left + rect.right) / 2;
      const y = (rect.top + rect.bottom) / 2;
      const width = document.documentElement.clientWidth;
      const height = document.documentElement.clientHeight;
      panel.classList.toggle("is-left", x < width / 3);
      panel.classList.toggle("is-right", x > width * 2 / 3);
      // An old edge class can limit the visible height during resize.
      const clipped = panel.scrollHeight > panel.clientHeight;
      const fits = !clipped && panel.offsetHeight <= height * 0.6;
      panel.classList.toggle("is-above", fits && y > height * 2 / 3);
      panel.classList.toggle("is-below", fits && y < height / 3);
    }

    panel.addEventListener("toggle", function () {
      if (panel.matches(":popover-open")) {
        if (getComputedStyle(panel).getPropertyValue("--control-anchored").trim()) return;
        place();
        window.addEventListener("resize", place);
        window.addEventListener("scroll", place, true);
      } else {
        window.removeEventListener("resize", place);
        window.removeEventListener("scroll", place, true);
      }
    });

    panel.addEventListener("beforetoggle", function (event) {
      if (event.newState !== "closed") return;
      panel.querySelectorAll("form[data-popover-draft]").forEach(function (form) {
        HTMLFormElement.prototype.reset.call(form);
      });
    });

    panel.querySelectorAll("a[data-popover-cancel]").forEach(function (link) {
      link.addEventListener("click", function (event) {
        if (event.defaultPrevented || event.button !== 0 || event.ctrlKey || event.metaKey ||
            event.shiftKey || event.altKey || !panel.matches(":popover-open")) return;
        event.preventDefault();
        panel.hidePopover();
        trigger.focus();
      });
    });
  });
}());
