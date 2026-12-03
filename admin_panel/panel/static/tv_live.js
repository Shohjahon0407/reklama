// TV live page: plays the panel's relayed itv.uz archive playlist with hls.js (native HLS where available).
(function () {
  function start() {
    const video = document.getElementById("tv-live-video");
    const status = document.getElementById("tv-live-status");
    if (!video) return;
    const src = video.dataset.src;
    const say = (text) => { if (status) status.textContent = text; };
    let hls = null;
    let retry = 0;

    function load() {
      if (window.Hls && window.Hls.isSupported()) {
        if (hls) hls.destroy();
        hls = new window.Hls({ liveSyncDurationCount: 3, manifestLoadingMaxRetry: 4, levelLoadingMaxRetry: 4 });
        hls.on(window.Hls.Events.MANIFEST_PARSED, () => { retry = 0; say("efirda"); video.play().catch(() => {}); });
        hls.on(window.Hls.Events.ERROR, (_e, data) => {
          if (!data.fatal) return;
          retry += 1;
          say(`uzildi, qayta ulanmoqda (${retry})…`);
          if (data.type === window.Hls.ErrorTypes.MEDIA_ERROR) { hls.recoverMediaError(); return; }
          setTimeout(load, Math.min(30000, 3000 * retry));
        });
        hls.loadSource(src);
        hls.attachMedia(video);
      } else if (video.canPlayType("application/vnd.apple.mpegurl")) {
        video.src = src;
        video.addEventListener("loadedmetadata", () => say("efirda"), { once: true });
      } else {
        say("brauzer HLS'ni qo'llamaydi");
      }
    }
    video.addEventListener("playing", () => say("efirda"));
    video.addEventListener("waiting", () => say("yuklanmoqda…"));
    load();
  }
  document.addEventListener("DOMContentLoaded", start);
})();
