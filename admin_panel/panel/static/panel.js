(function () {
  function startMenu() {
    const toggle = document.getElementById("menu-toggle");
    const navigation = document.getElementById("workspace-navigation");
    if (!toggle || !navigation) return;

    function setExpanded(expanded) {
      toggle.setAttribute("aria-expanded", String(expanded));
      navigation.toggleAttribute("data-collapsed", !expanded);
    }

    setExpanded(false);
    toggle.hidden = false;
    toggle.addEventListener("click", () => setExpanded(navigation.hasAttribute("data-collapsed")));
    toggle.closest("header").addEventListener("keydown", (event) => {
      if (event.key !== "Escape" || !toggle.getClientRects().length) return;
      if (navigation.hasAttribute("data-collapsed")) return;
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

  function startHomeActivity() {
    const home = document.querySelector("[data-home-activity]");
    if (!home) return;
    const metrics = home.querySelectorAll("[data-analysis-gate]");
    let pending = false;

    async function refresh() {
      if (pending || document.hidden) return;
      pending = true;
      let activity = {};
      try {
        const response = await fetch(home.dataset.homeActivity, { signal: AbortSignal.timeout(8000) });
        if (response.ok) activity = await response.json();
      } catch { /* unavailable until the next successful update */ }
      for (const metric of metrics) {
        const count = activity[metric.dataset.analysisGate];
        const value = metric.querySelector("[data-analysis-count]");
        const display = count == null ? "—" : String(count);
        if (value.textContent !== display) value.textContent = display;
        metric.toggleAttribute("data-active", count > 0);
      }
      pending = false;
    }

    window.setInterval(refresh, 3000);
    document.addEventListener("visibilitychange", refresh);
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

  // TV page: one shared modal player; any [data-play] link opens its clip there. The links also work
  // without this script (they open the mp4 in a new tab), so a cached old panel.js never leaves them dead.
  document.addEventListener("click", (e) => {
    const trigger = e.target.closest("[data-play]");
    const dialog = document.getElementById("tv-player");
    if (!trigger || !dialog || typeof dialog.showModal !== "function") return;
    if (e.ctrlKey || e.metaKey || e.shiftKey || e.button === 1) return;
    e.preventDefault();
    const video = dialog.querySelector("video");
    dialog.querySelector("#tv-player-title").textContent = trigger.dataset.title || "Video";
    const open = dialog.querySelector("#tv-player-open");
    if (open) open.href = trigger.dataset.play;
    video.src = trigger.dataset.play;
    dialog.showModal();
    video.play().catch(() => {});
  });

  // TV page: [data-seek] jumps a spot's inline player to the moment the evidence was seen.
  document.addEventListener("click", (e) => {
    const seek = e.target.closest("[data-seek]");
    if (!seek) return;
    const video = document.getElementById(seek.dataset.video || "");
    if (!video) return;
    if (e.ctrlKey || e.metaKey || e.shiftKey || e.button === 1) return;
    e.preventDefault();
    const t = Math.max(0, parseFloat(seek.dataset.seek) || 0);
    if (video.readyState >= 1) video.currentTime = t;
    else video.addEventListener("loadedmetadata", () => { video.currentTime = t; }, { once: true });
    video.play().catch(() => {});
    video.scrollIntoView({ block: "nearest", behavior: "smooth" });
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
    startHomeActivity();
    revealFragment();
    startFeed();
  });
  window.addEventListener("hashchange", revealFragment);
})();
