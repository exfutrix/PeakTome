/* KnowReel YouTube 播放器字幕被动拦截器（document_start / MAIN world，零外部依赖） */
(function () {
  "use strict";

  if (window.__KNOWREEL_INTERCEPTOR_INSTALLED__) return;
  window.__KNOWREEL_INTERCEPTOR_INSTALLED__ = true;

  const MAX_CACHE_ENTRIES = 5;
  const cache = (window.__KNOWREEL_SUBTITLE_CACHE__ = window.__KNOWREEL_SUBTITLE_CACHE__ || {});
  const lruOrder = [];

  function extractVideoIdFromTimedtextUrl(urlStr) {
    try {
      const u = new URL(String(urlStr || ""), window.location.origin || "https://www.youtube.com");
      if (!u.pathname.includes("/api/timedtext")) return null;
      const vid = u.searchParams.get("v") || "";
      if (!vid) return null;
      return {
        videoId: vid,
        lang: u.searchParams.get("lang") || "",
        url: u.href,
      };
    } catch (_e) {
      return null;
    }
  }

  function storeSubtitleCache(meta, rawText) {
    if (!meta || !meta.videoId) return;
    const text = String(rawText || "").trim();
    if (text.length < 10) return;

    const vid = meta.videoId;
    cache[vid] = {
      text,
      url: meta.url,
      lang: meta.lang,
      updatedAt: Date.now(),
    };
    const existingIdx = lruOrder.indexOf(vid);
    if (existingIdx !== -1) {
      lruOrder.splice(existingIdx, 1);
    }
    lruOrder.push(vid);
    while (lruOrder.length > MAX_CACHE_ENTRIES) {
      const oldest = lruOrder.shift();
      if (oldest && oldest !== vid) {
        delete cache[oldest];
      }
    }
  }

  // 1) 轻量包装 window.fetch
  if (typeof window.fetch === "function") {
    const origFetch = window.fetch;
    window.fetch = function (input, init) {
      const reqUrl =
        typeof input === "string"
          ? input
          : input && typeof input.url === "string"
          ? input.url
          : "";
      const meta = reqUrl.includes("/api/timedtext") ? extractVideoIdFromTimedtextUrl(reqUrl) : null;
      const promise = origFetch.apply(this, arguments);
      if (meta && promise && typeof promise.then === "function") {
        promise
          .then((resp) => {
            if (!resp || !resp.ok || typeof resp.clone !== "function") return;
            return resp
              .clone()
              .text()
              .then((txt) => storeSubtitleCache(meta, txt))
              .catch(() => {});
          })
          .catch(() => {});
      }
      return promise;
    };
  }

  // 2) 轻量包装 XMLHttpRequest
  if (typeof window.XMLHttpRequest === "function" && window.XMLHttpRequest.prototype) {
    const proto = window.XMLHttpRequest.prototype;
    const origOpen = proto.open;
    const origSend = proto.send;

    if (typeof origOpen === "function" && typeof origSend === "function") {
      proto.open = function (_method, url) {
        try {
          this.__knowreel_url__ = typeof url === "string" ? url : String(url || "");
        } catch (_e) {}
        return origOpen.apply(this, arguments);
      };

      proto.send = function () {
        try {
          const reqUrl = this.__knowreel_url__ || "";
          const meta = reqUrl.includes("/api/timedtext") ? extractVideoIdFromTimedtextUrl(reqUrl) : null;
          if (meta && typeof this.addEventListener === "function") {
            this.addEventListener("load", function () {
              try {
                if (this.status >= 200 && this.status < 300 && typeof this.responseText === "string") {
                  storeSubtitleCache(meta, this.responseText);
                }
              } catch (_e) {}
            });
          }
        } catch (_e) {}
        return origSend.apply(this, arguments);
      };
    }
  }
})();
