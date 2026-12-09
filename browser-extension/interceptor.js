/* PeakTome YouTube 播放器字幕被动拦截器（document_start / MAIN world，零外部依赖） */
(function () {
  "use strict";

  if (window.__PEAKTOME_INTERCEPTOR_INSTALLED__) return;
  window.__PEAKTOME_INTERCEPTOR_INSTALLED__ = true;

  const MAX_CACHE_ENTRIES = 5;
  const cache = (window.__PEAKTOME_SUBTITLE_CACHE__ = window.__PEAKTOME_SUBTITLE_CACHE__ || {});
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

  // 音频流缓存（无字幕视频直投，绕过 yt-dlp 机器人风控）
  const audioCache = (window.__PEAKTOME_AUDIO_CACHE__ = window.__PEAKTOME_AUDIO_CACHE__ || {});

  function getCurrentVideoId() {
    try {
      const u = new URL(window.location.href);
      const v = u.searchParams.get("v");
      if (v && /^[0-9A-Za-z_-]{11}$/.test(v)) return v;
      const initResp = window.ytInitialPlayerResponse;
      if (initResp && initResp.videoDetails && initResp.videoDetails.videoId) {
        return String(initResp.videoDetails.videoId);
      }
    } catch (_e) {}
    return "";
  }

  function stripRangeParams(urlStr) {
    // 移除分片/字节区间控制参数，保留签名与鉴权参数，使后端能拉取完整音频流
    try {
      const u = new URL(String(urlStr || ""), window.location.origin || "https://www.youtube.com");
      ["range", "rn", "rbuf", "initcwndbps", "ratebypass", "requiressl"].forEach(function (k) {
        u.searchParams.delete(k);
      });
      return u.href;
    } catch (_e) {
      return String(urlStr || "");
    }
  }

  function isAudioStreamUrl(urlStr) {
    const s = String(urlStr || "");
    return s.indexOf("googlevideo.com/videoplayback") !== -1 && /[?&]mime=audio/i.test(s);
  }

  function storeAudioStream(urlStr) {
    if (!isAudioStreamUrl(urlStr)) return;
    const vid = getCurrentVideoId();
    if (!vid) return;
    audioCache[vid] = { url: stripRangeParams(urlStr), updatedAt: Date.now() };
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
      if (isAudioStreamUrl(reqUrl)) storeAudioStream(reqUrl);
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
          this.__peaktome_url__ = typeof url === "string" ? url : String(url || "");
        } catch (_e) {}
        return origOpen.apply(this, arguments);
      };

      proto.send = function () {
        try {
          const reqUrl = this.__peaktome_url__ || "";
          const meta = reqUrl.includes("/api/timedtext") ? extractVideoIdFromTimedtextUrl(reqUrl) : null;
          if (isAudioStreamUrl(reqUrl)) storeAudioStream(reqUrl);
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
