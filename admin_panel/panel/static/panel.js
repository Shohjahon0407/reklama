(function () {
  function startMenu() {
    const toggle = document.getElementById("menu-toggle");
    const sidebar = document.getElementById("workspace-sidebar");
    if (!toggle || !sidebar) return;

    function setExpanded(expanded) {
      toggle.setAttribute("aria-expanded", String(expanded));
      sidebar.toggleAttribute("data-collapsed", !expanded);
    }

    setExpanded(false);
    toggle.hidden = false;
    toggle.addEventListener("click", () => setExpanded(sidebar.hasAttribute("data-collapsed")));
    sidebar.addEventListener("keydown", (event) => {
      if (event.key !== "Escape" || !toggle.getClientRects().length) return;
      setExpanded(false);
      toggle.focus();
    });
  }

  function revealFragment() {
    const target = document.getElementById(location.hash.slice(1));
    if (!target) return;

    let disclosure = target.closest("details");
    let opened = false;
    while (disclosure) {
      if (!disclosure.open) {
        disclosure.open = true;
        opened = true;
      }
      disclosure = disclosure.parentElement.closest("details");
    }
    if (opened) target.scrollIntoView();
  }

  function dedupe(body) {
    const seen = new Set();
    for (const row of Array.from(body.querySelectorAll(":scope > [data-item]"))) {
      if (seen.has(row.dataset.item)) row.remove();
      else seen.add(row.dataset.item);
    }
  }

  // Insert fresh and edited posts above older rows in the current feed.
  function startFeed() {
    const body = document.getElementById("feed-rows");
    const box = document.getElementById("autorefresh");
    if (!body || !box) return;
    let cursor = body.dataset.cursor || "";
    const url = body.dataset.newUrl;
    const stamp = document.getElementById("feed-refreshed");
    box.checked = localStorage.getItem("panel.autorefresh") === "1";
    box.addEventListener("change", () => localStorage.setItem("panel.autorefresh", box.checked ? "1" : "0"));
    setInterval(async () => {
      if (!box.checked || document.hidden) return;
      const sep = url.includes("?") ? "&" : "?";
      try {
        const resp = await fetch(url + sep + "after=" + encodeURIComponent(cursor), { credentials: "same-origin" });
        if (!resp.ok) return;
        cursor = resp.headers.get("X-Feed-Cursor") || cursor;
        const html = (await resp.text()).trim();
        if (stamp) {
          stamp.textContent = new Date().toLocaleTimeString("uz-UZ", { hour12: false, timeZone: "Asia/Tashkent" });
        }
        if (!html) return;
        document.getElementById("feed-empty")?.remove();
        body.insertAdjacentHTML("afterbegin", html);
        dedupe(body);
      } catch (e) { /* the next tick retries */ }
    }, 20000);
  }

  // Every action button sends the operator's name from the header field.
  document.addEventListener("htmx:configRequest", (e) => {
    const field = document.getElementById("operator");
    if (field && e.detail.verb === "post") e.detail.parameters.operator = field.value;
  });

  // TV page: one shared modal player; any [data-play] button opens its clip.
  document.addEventListener("click", (e) => {
    const trigger = e.target.closest("[data-play]");
    const dialog = document.getElementById("tv-player");
    if (!trigger || !dialog) return;
    const video = dialog.querySelector("video");
    dialog.querySelector("#tv-player-title").textContent = trigger.dataset.title || "Video";
    video.src = trigger.dataset.play;
    dialog.showModal();
    video.play().catch(() => {});
  });
  document.addEventListener("close", (e) => {
    if (e.target.id !== "tv-player") return;
    const video = e.target.querySelector("video");
    video.pause();
    video.removeAttribute("src");
    video.load();
  }, true);

  document.addEventListener("DOMContentLoaded", () => {
    startMenu();
    revealFragment();
    startFeed();
  });
  window.addEventListener("hashchange", revealFragment);
})();
