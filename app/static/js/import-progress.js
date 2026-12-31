/* CSP-safe polling for background CSV import progress (Wave 12, Item 11).
   Gracefully enhances the server-rendered <noscript><meta http-equiv="refresh"></noscript> fallback. */
(() => {
  const card = document.querySelector("[data-import-job-status]");
  if (!card) return;
  const url = card.getAttribute("data-import-job-status");
  if (!url) return;

  const labels = {
    queued: "Queued for worker",
    running: "Importing...",
    completed: "Completed",
    failed: "Failed",
    expired: "Expired",
  };

  function setText(field, value) {
    const el = card.querySelector(`[data-import-field="${field}"]`);
    if (el) el.textContent = String(value);
  }

  let delayMs = 2000;

  async function poll() {
    try {
      const resp = await fetch(url, {
        credentials: "same-origin",
        redirect: "manual",
        headers: { Accept: "application/json" },
      });
      if (resp.type === "opaqueredirect" || resp.status === 401 || resp.status === 403) {
        window.location.reload();
        return;
      }
      if (resp.status === 404) {
        return;
      }
      if (!resp.ok) {
        delayMs = Math.min(delayMs * 2, 15000);
        window.setTimeout(poll, delayMs);
        return;
      }
      const ctype = resp.headers.get("content-type") || "";
      if (!ctype.includes("application/json")) {
        window.location.reload();
        return;
      }
      delayMs = 2000;
      const data = await resp.json();
      setText("status", labels[data.status] || data.status);
      setText("processed", data.processed_rows);
      setText("total", data.total_rows);
      setText("created", data.created_count);
      setText("updated", data.updated_count);
      setText("unchanged", data.unchanged_count);
      setText("ambiguous", data.ambiguous_count);
      if (data.status === "completed" || data.status === "failed" || data.status === "expired") {
        window.location.reload();
        return;
      }
    } catch {
      delayMs = Math.min(delayMs * 2, 15000);
    }
    window.setTimeout(poll, delayMs);
  }

  window.setTimeout(poll, delayMs);
})();
