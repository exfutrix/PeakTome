/* PeakTome 浏览器页面提取器（运行于页面 MAIN world，零外部依赖） */
(function () {
  "use strict";

  function formatSrtTimeMs(ms) {
    const safe = Math.max(0, Math.floor(Number(ms) || 0));
    const hours = Math.floor(safe / 3600000);
    const rem1 = safe % 3600000;
    const minutes = Math.floor(rem1 / 60000);
    const rem2 = rem1 % 60000;
    const seconds = Math.floor(rem2 / 1000);
    const millis = rem2 % 1000;
    const pad2 = (n) => String(n).padStart(2, "0");
    const pad3 = (n) => String(n).padStart(3, "0");
    return `${pad2(hours)}:${pad2(minutes)}:${pad2(seconds)},${pad3(millis)}`;
  }

  function cuesToSrt(cues) {
    const blocks = [];
    let idx = 0;
    for (const c of cues || []) {
      const text = String(c.text || "").replace(/\r\n/g, "\n").replace(/\r/g, "\n").trim();
      if (!text) continue;
      const startMs = Math.max(0, Math.round(Number(c.startMs) || 0));
      let endMs = Math.round(Number(c.endMs) || 0);
      if (endMs <= startMs) endMs = startMs + 1500;
      idx += 1;
      blocks.push(`${idx}\n${formatSrtTimeMs(startMs)} --> ${formatSrtTimeMs(endMs)}\n${text}`);
    }
    return blocks.length ? blocks.join("\n\n") + "\n" : "";
  }

  function decodeHtmlEntities(str) {
    const el = document.createElement("textarea");
    el.innerHTML = String(str || "");
    return el.value;
  }

  function pickBestLangTrack(tracks, getLang, isAutoFn) {
    if (!Array.isArray(tracks) || !tracks.length) return null;
    const priorities = ["zh-hans", "zh-cn", "zh-hant", "zh-tw", "zh", "en", "en-us", "en-gb"];
    const scoreOf = (track) => {
      const lang = String(getLang(track) || "").toLowerCase().replace(/_/g, "-");
      let langRank = priorities.length + 10;
      for (let i = 0; i < priorities.length; i += 1) {
        if (lang === priorities[i] || lang.startsWith(priorities[i] + "-")) {
          langRank = i;
          break;
        }
      }
      const autoPenalty = isAutoFn(track) ? 1 : 0;
      return langRank * 10 + autoPenalty;
    };
    const sorted = tracks.slice().sort((a, b) => scoreOf(a) - scoreOf(b));
    return sorted[0] || null;
  }

  function parseYouTubeJson3(jsonData) {
    const events = Array.isArray(jsonData && jsonData.events) ? jsonData.events : [];
    const cues = [];
    for (const ev of events) {
      if (!ev || !Array.isArray(ev.segs)) continue;
      const text = ev.segs.map((s) => (s && s.utf8 ? String(s.utf8) : "")).join("").replace(/\s+/g, " ").trim();
      if (!text) continue;
      const startMs = Number(ev.tStartMs) || 0;
      const durMs = Number(ev.dDurationMs) || 2000;
      cues.push({ startMs, endMs: startMs + durMs, text });
    }
    return cuesToSrt(cues);
  }

  function parseYouTubeXml(xmlText) {
    if (!xmlText || !String(xmlText).trim()) return "";
    try {
      const parser = new DOMParser();
      const doc = parser.parseFromString(xmlText, "text/xml");
      const textNodes = Array.from(doc.getElementsByTagName("text"));
      if (textNodes.length) {
        const cues = textNodes.map((n) => {
          const startSec = parseFloat(n.getAttribute("start") || "0") || 0;
          const durSec = parseFloat(n.getAttribute("dur") || "2") || 2;
          const text = decodeHtmlEntities(n.textContent || "").replace(/\s+/g, " ").trim();
          return {
            startMs: Math.round(startSec * 1000),
            endMs: Math.round((startSec + durSec) * 1000),
            text,
          };
        });
        return cuesToSrt(cues);
      }
      // 兼容 timedtext srv3 格式：<p t="startMs" d="durMs"><s>text</s></p>
      const pNodes = Array.from(doc.getElementsByTagName("p"));
      if (pNodes.length) {
        const cues = pNodes.map((n) => {
          const startMs = parseInt(n.getAttribute("t") || "0", 10) || 0;
          const durMs = parseInt(n.getAttribute("d") || "2000", 10) || 2000;
          const text = decodeHtmlEntities(n.textContent || "").replace(/\s+/g, " ").trim();
          return { startMs, endMs: startMs + durMs, text };
        });
        return cuesToSrt(cues);
      }
      return "";
    } catch (_e) {
      return "";
    }
  }

  function findTranscriptParams(root) {
    if (!root || typeof root !== "object") return "";
    const stack = [root];
    const visited = new Set();
    while (stack.length) {
      const cur = stack.pop();
      if (!cur || typeof cur !== "object" || visited.has(cur)) continue;
      visited.add(cur);
      if (
        cur.getTranscriptEndpoint &&
        typeof cur.getTranscriptEndpoint === "object" &&
        typeof cur.getTranscriptEndpoint.params === "string" &&
        cur.getTranscriptEndpoint.params.trim()
      ) {
        return cur.getTranscriptEndpoint.params.trim();
      }
      if (Array.isArray(cur)) {
        for (let i = cur.length - 1; i >= 0; i -= 1) {
          stack.push(cur[i]);
        }
      } else {
        const vals = Object.values(cur);
        for (let i = vals.length - 1; i >= 0; i -= 1) {
          stack.push(vals[i]);
        }
      }
    }
    return "";
  }

  function parseInnertubeTranscript(jsonData) {
    if (!jsonData || typeof jsonData !== "object") return "";
    const segments = [];
    const stack = [jsonData];
    const visited = new Set();
    while (stack.length) {
      const cur = stack.pop();
      if (!cur || typeof cur !== "object" || visited.has(cur)) continue;
      visited.add(cur);
      if (cur.transcriptSegmentRenderer && typeof cur.transcriptSegmentRenderer === "object") {
        segments.push(cur.transcriptSegmentRenderer);
        continue;
      }
      if (Array.isArray(cur)) {
        for (let i = cur.length - 1; i >= 0; i -= 1) {
          stack.push(cur[i]);
        }
      } else {
        const vals = Object.values(cur);
        for (let i = vals.length - 1; i >= 0; i -= 1) {
          stack.push(vals[i]);
        }
      }
    }
    if (!segments.length) return "";
    const cues = [];
    for (let i = 0; i < segments.length; i += 1) {
      const seg = segments[i];
      const snippet = seg.snippet || {};
      let text = "";
      if (Array.isArray(snippet.runs)) {
        text = snippet.runs.map((r) => (r && r.text ? String(r.text) : "")).join("");
      } else if (typeof snippet.simpleText === "string") {
        text = snippet.simpleText;
      }
      text = text.replace(/\s+/g, " ").trim();
      if (!text) continue;
      const startMs = Math.max(0, Number(seg.startMs) || 0);
      let endMs = Number(seg.endMs) || 0;
      if (endMs <= startMs) {
        const nextStart = i + 1 < segments.length ? Number(segments[i + 1].startMs) || 0 : 0;
        endMs = nextStart > startMs ? nextStart : startMs + 2500;
      }
      cues.push({ startMs, endMs, text });
    }
    return cuesToSrt(cues);
  }

  function parseTimedtextRawToSrt(rawText) {
    if (!rawText || !String(rawText).trim()) return "";
    const trimmed = String(rawText).trim();
    if (trimmed.startsWith("{")) {
      try {
        const srt = parseYouTubeJson3(JSON.parse(trimmed));
        if (srt && srt.trim()) return srt;
      } catch (_e) {}
    }
    const xmlSrt = parseYouTubeXml(trimmed);
    return xmlSrt && xmlSrt.trim() ? xmlSrt : "";
  }

  async function fetchYouTubeSubtitlesSrt(track, options) {
    if (!track || !track.baseUrl) return "";
    const baseUrl = String(track.baseUrl);
    const hasFmt = /[?&]fmt=/i.test(baseUrl);
    const credentials = (options && options.credentials) || "include";

    try {
      const jsonUrl = hasFmt ? baseUrl : `${baseUrl}${baseUrl.includes("?") ? "&" : "?"}fmt=json3`;
      const jsonResp = await fetch(jsonUrl, { credentials });
      if (jsonResp.ok) {
        const srt = parseTimedtextRawToSrt(await jsonResp.text());
        if (srt) return srt;
      }
    } catch (_e) {
      // 回退默认格式
    }

    if (!hasFmt) {
      try {
        const xmlResp = await fetch(baseUrl, { credentials });
        if (xmlResp.ok) {
          const srt = parseTimedtextRawToSrt(await xmlResp.text());
          if (srt) return srt;
        }
      } catch (_e) {
        return "";
      }
    }
    return "";
  }

  async function fetchSubtitlesViaInnerTubeClients(videoId) {
    if (!videoId) return "";
    const apiKey = getYtCfgValue("INNERTUBE_API_KEY");
    const endpoint = apiKey
      ? `/youtubei/v1/player?key=${encodeURIComponent(String(apiKey))}&prettyPrint=false`
      : "/youtubei/v1/player?prettyPrint=false";

    const clients = [
      { clientName: "ANDROID", clientVersion: "20.10.38", hl: "zh-CN" },
      { clientName: "IOS", clientVersion: "20.10.4", hl: "zh-CN" },
    ];

    for (const client of clients) {
      for (const credMode of ["omit", "include"]) {
        try {
          const resp = await fetch(endpoint, {
            method: "POST",
            credentials: credMode,
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
              context: { client },
              videoId,
            }),
          });
          if (!resp.ok) continue;
          const rawText = await resp.text();
          if (!rawText || !rawText.trim().startsWith("{")) continue;
          const data = JSON.parse(rawText);
          const tracks =
            (data &&
              data.captions &&
              data.captions.playerCaptionsTracklistRenderer &&
              data.captions.playerCaptionsTracklistRenderer.captionTracks) ||
            [];
          if (!tracks.length) continue;
          const bestTrack = pickBestLangTrack(
            tracks,
            (t) => t && t.languageCode,
            (t) => Boolean(t && t.kind === "asr")
          );
          if (!bestTrack || !bestTrack.baseUrl) continue;
          const srt = await fetchYouTubeSubtitlesSrt(bestTrack, { credentials: credMode });
          if (srt) return srt;
        } catch (_e) {
          continue;
        }
      }
    }
    return "";
  }

  function readInterceptorCacheSrt(videoId) {
    try {
      const cache = window.__PEAKTOME_SUBTITLE_CACHE__;
      if (!cache || !cache[videoId] || !cache[videoId].text) return "";
      return parseTimedtextRawToSrt(cache[videoId].text);
    } catch (_e) {
      return "";
    }
  }

  async function fetchFromInterceptorCache(videoId) {
    const cached = readInterceptorCacheSrt(videoId);
    if (cached) return cached;

    let toggledBtn = null;
    let triggered = false;
    try {
      const player = typeof document !== "undefined" ? document.getElementById("movie_player") : null;
      if (player && typeof player.loadModule === "function") {
        try {
          player.loadModule("captions");
          triggered = true;
        } catch (_e) {}
      }
      const ccBtn =
        typeof document !== "undefined" && typeof document.querySelector === "function"
          ? document.querySelector(".ytp-subtitles-button")
          : null;
      if (ccBtn && ccBtn.getAttribute("aria-pressed") === "false" && typeof ccBtn.click === "function") {
        ccBtn.click();
        toggledBtn = ccBtn;
        triggered = true;
      }
      if (triggered) {
        const deadline = Date.now() + 2500;
        while (Date.now() < deadline) {
          await sleepMs(150);
          const srt = readInterceptorCacheSrt(videoId);
          if (srt) return srt;
        }
      }
    } catch (_e) {} finally {
      if (toggledBtn && toggledBtn.getAttribute("aria-pressed") === "true") {
        try {
          toggledBtn.click();
        } catch (_e) {}
      }
    }
    return readInterceptorCacheSrt(videoId);
  }

  function sleepMs(ms) {
    return new Promise((resolve) => setTimeout(resolve, ms));
  }

  function findSignedTimedtextUrl(videoId) {
    try {
      if (typeof performance === "undefined" || typeof performance.getEntriesByType !== "function") {
        return "";
      }
      const entries = performance.getEntriesByType("resource") || [];
      const matched = [];
      for (let i = 0; i < entries.length; i += 1) {
        const name = entries[i] && entries[i].name ? String(entries[i].name) : "";
        if (!name || !name.includes("/api/timedtext")) continue;
        try {
          const u = new URL(name);
          if (u.searchParams.get("v") !== videoId) continue;
          const hasPot = Boolean(u.searchParams.get("pot"));
          matched.push({
            url: name,
            hasPot,
            startTime: Number(entries[i].startTime) || 0,
            order: i,
          });
        } catch (_e) {}
      }
      if (!matched.length) return "";
      matched.sort((a, b) => {
        if (a.hasPot !== b.hasPot) return a.hasPot ? -1 : 1;
        if (b.startTime !== a.startTime) return b.startTime - a.startTime;
        return b.order - a.order;
      });
      return matched[0].url;
    } catch (_e) {
      return "";
    }
  }

  async function fetchFromPerformanceTimedtext(videoId) {
    let signedUrl = findSignedTimedtextUrl(videoId);
    if (signedUrl) {
      const srt = await fetchYouTubeSubtitlesSrt({ baseUrl: signedUrl });
      if (srt) return srt;
    }

    // 若未捕获到播放器请求，轻量触发一次字幕加载后立即恢复，避免干扰播放状态
    let toggledBtn = null;
    try {
      const ccBtn = document.querySelector(".ytp-subtitles-button");
      if (ccBtn && ccBtn.getAttribute("aria-pressed") === "false" && typeof ccBtn.click === "function") {
        ccBtn.click();
        toggledBtn = ccBtn;
        const deadline = Date.now() + 900;
        while (Date.now() < deadline) {
          await sleepMs(150);
          signedUrl = findSignedTimedtextUrl(videoId);
          if (signedUrl) break;
        }
      }
    } catch (_e) {} finally {
      if (toggledBtn && toggledBtn.getAttribute("aria-pressed") === "true") {
        try {
          toggledBtn.click();
        } catch (_e) {}
      }
    }

    if (signedUrl) {
      const srt = await fetchYouTubeSubtitlesSrt({ baseUrl: signedUrl });
      if (srt) return srt;
    }
    return "";
  }

  function parseDisplayClockToMs(clockStr) {
    const cleaned = String(clockStr || "").trim();
    const parts = cleaned.split(":").map((p) => parseInt(p, 10));
    if (parts.some((n) => Number.isNaN(n) || n < 0)) return null;
    if (parts.length === 2) {
      return (parts[0] * 60 + parts[1]) * 1000;
    }
    if (parts.length === 3) {
      return (parts[0] * 3600 + parts[1] * 60 + parts[2]) * 1000;
    }
    return null;
  }

  function readTranscriptSegmentsFromDom() {
    if (typeof document === "undefined" || typeof document.querySelectorAll !== "function") {
      return "";
    }
    const rawItems = [];
    const legacyNodes = Array.from(document.querySelectorAll("ytd-transcript-segment-renderer"));
    if (legacyNodes.length) {
      for (const node of legacyNodes) {
        const tsEl = node.querySelector(".segment-timestamp");
        const txtEl = node.querySelector(".segment-text");
        const startMs = parseDisplayClockToMs(tsEl ? tsEl.textContent : "");
        const text = String(txtEl ? txtEl.textContent : "").replace(/\s+/g, " ").trim();
        if (startMs !== null && text) {
          rawItems.push({ startMs, text });
        }
      }
    } else {
      const modernNodes = Array.from(document.querySelectorAll("transcript-segment-view-model"));
      for (const node of modernNodes) {
        const tsEl = node.querySelector(".ytwTranscriptSegmentViewModelTimestamp, [class*='Timestamp']");
        const txtEl = node.querySelector(".yt-core-attributed-string, [class*='SegmentText']");
        const startMs = parseDisplayClockToMs(tsEl ? tsEl.textContent : "");
        const text = String(txtEl ? txtEl.textContent : "").replace(/\s+/g, " ").trim();
        if (startMs !== null && text) {
          rawItems.push({ startMs, text });
        }
      }
    }
    if (!rawItems.length) return "";
    const cues = rawItems.map((item, i) => {
      const nextStart = i + 1 < rawItems.length ? rawItems[i + 1].startMs : 0;
      const endMs = nextStart > item.startMs ? nextStart : item.startMs + 2500;
      return { startMs: item.startMs, endMs, text: item.text };
    });
    return cuesToSrt(cues);
  }

  function findShowTranscriptButton() {
    if (typeof document === "undefined" || typeof document.querySelector !== "function") {
      return null;
    }
    const direct = document.querySelector("ytd-video-description-transcript-section-renderer button");
    if (direct) return direct;
    const buttons = Array.from(document.querySelectorAll("button"));
    for (const btn of buttons) {
      const label = `${btn.getAttribute("aria-label") || ""} ${btn.textContent || ""}`.toLowerCase();
      if (
        label.includes("show transcript") ||
        label.includes("显示转录稿") ||
        label.includes("内容转文字")
      ) {
        return btn;
      }
    }
    return null;
  }

  async function extractFromTranscriptDom() {
    // 1) 若页面已渲染转录面板，直接提取
    const existing = readTranscriptSegmentsFromDom();
    if (existing) return existing;

    // 2) 尚未渲染则自动定位并触发“显示转录稿 / Show transcript”按钮
    let btn = findShowTranscriptButton();
    if (!btn) {
      try {
        const expandBtn = document.querySelector("tp-yt-paper-button#expand, #expand");
        if (expandBtn && typeof expandBtn.click === "function") {
          expandBtn.click();
          await sleepMs(250);
          btn = findShowTranscriptButton();
        }
      } catch (_e) {}
    }
    if (!btn || typeof btn.click !== "function") return "";

    let openedByUs = false;
    try {
      btn.click();
      openedByUs = true;
      const deadline = Date.now() + 3600;
      while (Date.now() < deadline) {
        await sleepMs(200);
        const srt = readTranscriptSegmentsFromDom();
        if (srt) return srt;
      }
    } catch (_e) {
      return "";
    } finally {
      if (openedByUs) {
        try {
          const closeBtn = document.querySelector(
            'ytd-engagement-panel-section-list-renderer[target-id="engagement-panel-searchable-transcript"] #visibility-button button'
          );
          if (closeBtn && typeof closeBtn.click === "function") {
            closeBtn.click();
          }
        } catch (_e) {}
      }
    }
    return "";
  }

  function getCookieValue(cookieStr, names) {
    const raw = String(cookieStr || "");
    if (!raw) return "";
    const map = {};
    for (const part of raw.split(";")) {
      const idx = part.indexOf("=");
      if (idx <= 0) continue;
      const k = part.slice(0, idx).trim();
      const v = part.slice(idx + 1).trim();
      if (k && !(k in map)) map[k] = v;
    }
    for (const n of names) {
      if (map[n]) return map[n];
    }
    return "";
  }

  async function computeSapisidHash(sapisid, origin, timestampSec) {
    if (!sapisid || !origin) return "";
    if (typeof crypto === "undefined" || !crypto.subtle || typeof crypto.subtle.digest !== "function") {
      return "";
    }
    const ts =
      timestampSec !== undefined && timestampSec !== null
        ? Math.floor(Number(timestampSec))
        : Math.floor(Date.now() / 1000);
    const input = `${ts} ${sapisid} ${origin}`;
    const bytes = new TextEncoder().encode(input);
    const digest = await crypto.subtle.digest("SHA-1", bytes);
    const hex = Array.from(new Uint8Array(digest))
      .map((b) => b.toString(16).padStart(2, "0"))
      .join("");
    return `SAPISIDHASH ${ts}_${hex}`;
  }

  function getYtCfgValue(key) {
    try {
      if (window.ytcfg && typeof window.ytcfg.get === "function") {
        const val = window.ytcfg.get(key);
        if (val !== undefined && val !== null) return val;
      }
      if (window.ytcfg && window.ytcfg.data_ && window.ytcfg.data_[key] !== undefined) {
        return window.ytcfg.data_[key];
      }
    } catch (_e) {}
    return null;
  }

  async function resolveYouTubeInitialData(videoId) {
    try {
      const initData = window.ytInitialData;
      if (initData && typeof initData === "object") {
        const currentVid =
          initData.currentVideoEndpoint &&
          initData.currentVideoEndpoint.watchEndpoint &&
          initData.currentVideoEndpoint.watchEndpoint.videoId;
        if (!currentVid || currentVid === videoId) {
          const params = findTranscriptParams(initData);
          if (params) return initData;
        }
      }
    } catch (_e) {}

    try {
      const r = await fetch(window.location.href, { credentials: "include" });
      if (r.ok) {
        const html = await r.text();
        const parsed =
          extractJsonObjectAfterMarker(html, "var ytInitialData =") ||
          extractJsonObjectAfterMarker(html, "ytInitialData =");
        if (parsed && typeof parsed === "object") {
          return parsed;
        }
      }
    } catch (_e) {}
    return window.ytInitialData || null;
  }

  async function fetchYouTubeInnertubeTranscriptSrt(videoId) {
    const initData = await resolveYouTubeInitialData(videoId);
    const params = findTranscriptParams(initData);
    if (!params) return "";

    const apiKey = getYtCfgValue("INNERTUBE_API_KEY");
    const context = getYtCfgValue("INNERTUBE_CONTEXT");
    if (!apiKey || !context) return "";

    const headers = { "Content-Type": "application/json" };
    const origin =
      (window.location && window.location.origin) ||
      (window.location && window.location.href ? new URL(window.location.href).origin : "https://www.youtube.com");
    const sapisid = getCookieValue(typeof document !== "undefined" ? document.cookie : "", [
      "__Secure-3PAPISID",
      "SAPISID",
    ]);
    if (sapisid) {
      const authHash = await computeSapisidHash(sapisid, origin);
      if (authHash) {
        headers.Authorization = authHash;
        headers["X-Origin"] = origin;
      }
    }

    try {
      const resp = await fetch(
        `/youtubei/v1/get_transcript?key=${encodeURIComponent(String(apiKey))}&prettyPrint=false`,
        {
          method: "POST",
          credentials: "include",
          headers,
          body: JSON.stringify({ context, params }),
        }
      );
      if (!resp.ok) return "";
      const rawText = await resp.text();
      if (!rawText || !rawText.trim().startsWith("{")) return "";
      return parseInnertubeTranscript(JSON.parse(rawText));
    } catch (_e) {
      return "";
    }
  }

  function getYouTubeVideoId() {
    const u = new URL(window.location.href);
    const v = u.searchParams.get("v");
    if (v && /^[0-9A-Za-z_-]{11}$/.test(v)) return v;
    const m = u.pathname.match(/^\/(?:shorts|live|embed)\/([0-9A-Za-z_-]{11})/);
    return m ? m[1] : "";
  }

  function extractJsonObjectAfterMarker(html, marker) {
    const idx = html.indexOf(marker);
    if (idx === -1) return null;
    const start = html.indexOf("{", idx + marker.length);
    if (start === -1) return null;
    let depth = 0;
    let inStr = false;
    let escaped = false;
    for (let i = start; i < html.length; i += 1) {
      const ch = html[i];
      if (inStr) {
        if (escaped) {
          escaped = false;
        } else if (ch === "\\") {
          escaped = true;
        } else if (ch === '"') {
          inStr = false;
        }
        continue;
      }
      if (ch === '"') {
        inStr = true;
      } else if (ch === "{") {
        depth += 1;
      } else if (ch === "}") {
        depth -= 1;
        if (depth === 0) {
          try {
            return JSON.parse(html.slice(start, i + 1));
          } catch (_e) {
            return null;
          }
        }
      }
    }
    return null;
  }

  async function resolveYouTubePlayerResponse(videoId) {
    // 1) 优先从当前播放器实例获取（兼容 YouTube SPA 切换）
    try {
      const player = document.getElementById("movie_player");
      if (player && typeof player.getPlayerResponse === "function") {
        const resp = player.getPlayerResponse();
        if (resp && resp.videoDetails && resp.videoDetails.videoId === videoId) {
          return resp;
        }
      }
    } catch (_e) {}

    // 2) 其次检查页面全局 ytInitialPlayerResponse
    try {
      const initResp = window.ytInitialPlayerResponse;
      if (initResp && initResp.videoDetails && initResp.videoDetails.videoId === videoId) {
        return initResp;
      }
    } catch (_e) {}

    // 3) 兜底同源拉取当前页面 HTML 解析最新 ytInitialPlayerResponse
    try {
      const r = await fetch(window.location.href, { credentials: "include" });
      if (r.ok) {
        const html = await r.text();
        const parsed = extractJsonObjectAfterMarker(html, "ytInitialPlayerResponse =");
        if (parsed && parsed.videoDetails && parsed.videoDetails.videoId === videoId) {
          return parsed;
        }
      }
    } catch (_e) {}
    return null;
  }

  function stripRangeParamsLocal(urlStr) {
    // 与 interceptor.js 保持一致：仅移除分片参数，保留签名与 requiressl/ratebypass
    const fn = window.__PEAKTOME_STRIP_RANGE__;
    if (typeof fn === "function") {
      try {
        return fn(urlStr);
      } catch (_e) {}
    }
    try {
      const u = new URL(String(urlStr || ""), "https://www.youtube.com");
      ["range", "rn", "rbuf", "alr"].forEach(function (k) {
        u.searchParams.delete(k);
      });
      return u.href;
    } catch (_e) {
      return String(urlStr || "");
    }
  }

  function readYouTubeAudioStream(videoId) {
    // 1) 主世界缓存（interceptor.js 拦截 googlevideo videoplayback）
    try {
      const cache = window.__PEAKTOME_AUDIO_CACHE__ || {};
      const entry = cache[videoId];
      if (entry && typeof entry.url === "string" && entry.url) return entry.url;
    } catch (_e) {}

    // 2) 跨世界 dataset 同步（若 extractor 在 Isolated World 运行）
    try {
      const raw = document.documentElement && document.documentElement.getAttribute("data-peaktome-audio");
      if (raw) {
        const data = JSON.parse(raw);
        if (data && data.videoId === videoId && data.url) return data.url;
      }
    } catch (_e) {}

    // 3) 兜底 1：performance 资源扫描（mime=audio 的 videoplayback 请求）
    try {
      const entries = (typeof performance !== "undefined" && performance.getEntriesByType && performance.getEntriesByType("resource")) || [];
      for (let i = entries.length - 1; i >= 0; i--) {
        const name = entries[i] && entries[i].name;
        if (typeof name === "string" && name.indexOf("googlevideo.com/videoplayback") !== -1 && /[?&]mime=audio/i.test(name)) {
          return stripRangeParamsLocal(name);
        }
      }
    } catch (_e) {}

    // 4) 兜底 2：ytInitialPlayerResponse.streamingData.adaptiveFormats（SABR 流无 mime=audio）
    try {
      const initResp = window.ytInitialPlayerResponse;
      const fmts = initResp && initResp.streamingData && initResp.streamingData.adaptiveFormats;
      if (Array.isArray(fmts)) {
        for (const f of fmts) {
          if (f && typeof f.mimeType === "string" && f.mimeType.indexOf("audio/") === 0 && typeof f.url === "string" && f.url) {
            return stripRangeParamsLocal(f.url);
          }
        }
      }
    } catch (_e) {}

    return "";
  }

  async function extractYouTube(includeSubtitles) {
    const videoId = getYouTubeVideoId();
    if (!videoId) {
      return { supported: false, reason: "当前 YouTube 页面不是视频播放页" };
    }
    const pr = await resolveYouTubePlayerResponse(videoId);
    const details = (pr && pr.videoDetails) || {};
    const micro = (pr && pr.microformat && pr.microformat.playerMicroformatRenderer) || {};
    const tracks =
      (pr &&
        pr.captions &&
        pr.captions.playerCaptionsTracklistRenderer &&
        pr.captions.playerCaptionsTracklistRenderer.captionTracks) ||
      [];
    const bestTrack = pickBestLangTrack(
      tracks,
      (t) => t && t.languageCode,
      (t) => Boolean(t && t.kind === "asr")
    );

    const domTitle = (document.title || "").replace(/\s*-\s*YouTube\s*$/i, "").trim();
    const title = String(details.title || domTitle || "").trim();
    const author = String(details.author || "").trim();
    const description = String(details.shortDescription || "").slice(0, 1000).trim();
    const duration = Number(details.lengthSeconds) || 0;
    const publishTime = String(micro.publishDate || micro.uploadDate || "").slice(0, 10);

    let subtitlesSrt = "";
    let subtitleSource = "";
    let subtitleError = "";
    if (includeSubtitles) {
      // 引擎 1（首选）：MAIN world 调用 ANDROID / IOS InnerTube Player 接口
      subtitlesSrt = await fetchSubtitlesViaInnerTubeClients(videoId);
      if (subtitlesSrt) {
        subtitleSource = "innertube_mobile";
      }
      // 引擎 2（兜底）：document_start 被动拦截缓存 + 静默触发播放器字幕
      if (!subtitlesSrt) {
        subtitlesSrt = await fetchFromInterceptorCache(videoId);
        if (subtitlesSrt) {
          subtitleSource = "player_intercept";
        }
      }
      // 通道 3：复用播放器已签名的 performance timedtext 资源（优先带 pot=）
      if (!subtitlesSrt) {
        subtitlesSrt = await fetchFromPerformanceTimedtext(videoId);
        if (subtitlesSrt) {
          subtitleSource = "player_timedtext";
        }
      }
      // 通道 4：读取页面原生 Transcript 转录面板 DOM
      if (!subtitlesSrt) {
        subtitlesSrt = await extractFromTranscriptDom();
        if (subtitlesSrt) {
          subtitleSource = "transcript_dom";
        }
      }
      // 通道 5：保留 captionTracks.baseUrl + 补齐 SAPISIDHASH 的 get_transcript
      if (!subtitlesSrt && bestTrack) {
        subtitlesSrt = await fetchYouTubeSubtitlesSrt(bestTrack);
        if (subtitlesSrt) {
          subtitleSource = "caption_track";
        }
      }
      if (!subtitlesSrt) {
        subtitlesSrt = await fetchYouTubeInnertubeTranscriptSrt(videoId);
        if (subtitlesSrt) {
          subtitleSource = "innertube_transcript";
        }
      }
      if (!subtitlesSrt) {
        if (!pr) {
          subtitleError = "页面播放器数据未就绪或已切换视频，已转交本地 ASR 转写";
        } else if (bestTrack) {
          subtitleError = "多种字幕通道均未获取到有效字幕，已转交本地 ASR 转写";
        } else {
          subtitleError = "该视频无字幕轨，已转交本地 ASR 转写";
        }
      }
    }

    const hasTranscriptFallback = Boolean(findTranscriptParams(window.ytInitialData));
    const audioStreamUrl = readYouTubeAudioStream(videoId);
    const ua = typeof navigator !== "undefined" && navigator.userAgent ? navigator.userAgent : "";
    const mediaHeaders = { Referer: "https://www.youtube.com/", "User-Agent": ua };
    const useAudioStream = !subtitlesSrt && Boolean(audioStreamUrl);
    return {
      supported: true,
      platform: "youtube",
      url: `https://www.youtube.com/watch?v=${videoId}`,
      title,
      author,
      description,
      publish_time: publishTime,
      duration,
      has_subtitles: Boolean(bestTrack || hasTranscriptFallback),
      subtitle_lang: bestTrack ? String(bestTrack.languageCode || "") : "",
      subtitle_source: subtitleSource,
      subtitle_error: subtitleError,
      subtitles_srt: subtitlesSrt,
      has_media_url: useAudioStream,
      media_url: useAudioStream ? audioStreamUrl : "",
      media_headers: useAudioStream ? mediaHeaders : {},
      media_error:
        !subtitlesSrt && !audioStreamUrl
          ? "未捕获到音频流，请点击播放 1 秒后重试，或回退本地下载模式"
          : "",
    };
  }

  async function extractBilibili(includeSubtitles) {
    const u = new URL(window.location.href);
    const mBv = u.pathname.match(/\/video\/(BV[0-9A-Za-z]{10})/);
    const state = window.__INITIAL_STATE__ || {};
    const bvid = (mBv && mBv[1]) || String(state.bvid || "").trim();
    if (!bvid) {
      return { supported: false, reason: "当前 B 站页面不是视频播放页" };
    }

    const pParam = u.searchParams.get("p");
    const pNum = pParam && /^\d+$/.test(pParam) && Number(pParam) >= 2 ? Number(pParam) : null;
    const canonicalUrl = pNum
      ? `https://www.bilibili.com/video/${bvid}/?p=${pNum}`
      : `https://www.bilibili.com/video/${bvid}/`;

    const vdata = state.videoData || {};
    const domTitle = (document.title || "").replace(/_哔哩哔哩.*$/, "").trim();
    const title = String(vdata.title || domTitle || "").trim();
    const author = String((vdata.owner && vdata.owner.name) || "").trim();
    const description = String(vdata.desc || "").slice(0, 1000).trim();
    const duration = Number(vdata.duration) || 0;
    let publishTime = "";
    if (vdata.pubdate) {
      const d = new Date(Number(vdata.pubdate) * 1000);
      if (!Number.isNaN(d.getTime())) {
        publishTime = d.toISOString().slice(0, 10);
      }
    }

    let bestSub = null;
    const cid =
      (pNum && Array.isArray(vdata.pages) && vdata.pages[pNum - 1] && vdata.pages[pNum - 1].cid) ||
      vdata.cid ||
      "";
    if (cid) {
      try {
        const apiResp = await fetch(
          `https://api.bilibili.com/x/player/wbi/v2?bvid=${encodeURIComponent(bvid)}&cid=${encodeURIComponent(cid)}`,
          { credentials: "include" }
        );
        if (apiResp.ok) {
          const json = await apiResp.json();
          const list = (json && json.data && json.data.subtitle && json.data.subtitle.subtitles) || [];
          const usable = list.filter((s) => s && s.subtitle_url);
          bestSub = pickBestLangTrack(
            usable,
            (s) => s && s.lan,
            (s) => String((s && s.lan) || "").startsWith("ai-")
          );
        }
      } catch (_e) {
        bestSub = null;
      }
    }

    let subtitlesSrt = "";
    if (includeSubtitles && bestSub && bestSub.subtitle_url) {
      try {
        const subUrl = String(bestSub.subtitle_url).startsWith("//")
          ? `https:${bestSub.subtitle_url}`
          : String(bestSub.subtitle_url);
        const subResp = await fetch(subUrl);
        if (subResp.ok) {
          const subJson = await subResp.json();
          const body = Array.isArray(subJson && subJson.body) ? subJson.body : [];
          const cues = body.map((item) => ({
            startMs: Math.round((Number(item.from) || 0) * 1000),
            endMs: Math.round((Number(item.to) || 0) * 1000),
            text: String(item.content || "").trim(),
          }));
          subtitlesSrt = cuesToSrt(cues);
        }
      } catch (_e) {
        subtitlesSrt = "";
      }
    }

    return {
      supported: true,
      platform: "bilibili",
      url: canonicalUrl,
      title,
      author,
      description,
      publish_time: publishTime,
      duration,
      has_subtitles: Boolean(bestSub),
      subtitle_lang: bestSub ? String(bestSub.lan || "") : "",
      subtitles_srt: subtitlesSrt,
    };
  }

  function isDirectHttpMediaUrl(urlStr) {
    if (!urlStr || typeof urlStr !== "string") return false;
    const s = urlStr.trim();
    if (!s || /^blob:|^data:|^file:/i.test(s)) return false;
    try {
      const u = new URL(s);
      return u.protocol === "http:" || u.protocol === "https:";
    } catch (_e) {
      return false;
    }
  }

  function parseVttTimeToMs(ts) {
    const cleaned = String(ts || "").trim().replace(",", ".");
    const m = cleaned.match(/^(?:(\d{1,2}):)?(\d{1,2}):(\d{2})\.(\d{3})$/);
    if (!m) return null;
    const h = m[1] ? parseInt(m[1], 10) : 0;
    const min = parseInt(m[2], 10);
    const sec = parseInt(m[3], 10);
    const ms = parseInt(m[4], 10);
    return ((h * 3600 + min * 60 + sec) * 1000) + ms;
  }

  function parseWebVttToSrt(vttText) {
    if (!vttText || !String(vttText).trim()) return "";
    const raw = String(vttText).replace(/^\ufeff/, "").replace(/\r\n/g, "\n").replace(/\r/g, "\n");
    const lines = raw.split("\n");
    const cues = [];
    let i = 0;
    while (i < lines.length) {
      const line = lines[i].trim();
      if (!line || /^WEBVTT\b/i.test(line)) {
        i += 1;
        continue;
      }
      if (/^(?:NOTE(?:\s+.*)?|STYLE|REGION)$/i.test(line)) {
        i += 1;
        while (i < lines.length && lines[i].trim()) i += 1;
        continue;
      }
      const tsMatch = line.match(
        /^((?:\d{1,2}:)?\d{1,2}:\d{2}[.,]\d{3})\s*-->\s*((?:\d{1,2}:)?\d{1,2}:\d{2}[.,]\d{3})/
      );
      if (tsMatch) {
        const startMs = parseVttTimeToMs(tsMatch[1]);
        const endMs = parseVttTimeToMs(tsMatch[2]);
        i += 1;
        const textLines = [];
        while (i < lines.length && lines[i].trim()) {
          textLines.push(lines[i].trim());
          i += 1;
        }
        const cleanedText = textLines
          .join(" ")
          .replace(/<[^>]+>/g, "")
          .replace(/\s+/g, " ")
          .trim();
        if (startMs !== null && cleanedText) {
          cues.push({
            startMs,
            endMs: endMs !== null && endMs > startMs ? endMs : startMs + 2000,
            text: cleanedText,
          });
        }
        continue;
      }
      i += 1;
    }
    return cuesToSrt(cues);
  }

  function findActiveVideoElement() {
    if (typeof document === "undefined" || typeof document.querySelectorAll !== "function") {
      return null;
    }
    const videos = Array.from(document.querySelectorAll("video"));
    if (!videos.length) return null;
    if (videos.length === 1) return videos[0];

    const vh = (typeof window !== "undefined" && window.innerHeight) || 900;
    const vw = (typeof window !== "undefined" && window.innerWidth) || 1440;
    let best = videos[0];
    let bestScore = -1;
    for (const v of videos) {
      let score = 0;
      if (v.paused === false) score += 1000000;
      try {
        if (typeof v.getBoundingClientRect === "function") {
          const r = v.getBoundingClientRect();
          const ix = Math.max(0, Math.min(r.right, vw) - Math.max(r.left, 0));
          const iy = Math.max(0, Math.min(r.bottom, vh) - Math.max(r.top, 0));
          score += ix * iy;
        }
      } catch (_e) {}
      if (score > bestScore) {
        bestScore = score;
        best = v;
      }
    }
    return best;
  }

  function extractHttpMediaFromVideoEl(videoEl) {
    if (!videoEl) return { url: "", sawBlob: false };
    let sawBlob = false;
    const candidates = [];
    if (videoEl.currentSrc) candidates.push(String(videoEl.currentSrc));
    if (videoEl.src) candidates.push(String(videoEl.src));
    try {
      if (typeof videoEl.querySelectorAll === "function") {
        for (const s of Array.from(videoEl.querySelectorAll("source"))) {
          if (s && s.src) candidates.push(String(s.src));
        }
      }
    } catch (_e) {}
    for (const c of candidates) {
      if (/^blob:/i.test(c.trim())) {
        sawBlob = true;
        continue;
      }
      if (isDirectHttpMediaUrl(c)) {
        return { url: c.trim(), sawBlob };
      }
    }
    return { url: "", sawBlob };
  }

  function findMediaResourceInPerformance(patterns) {
    try {
      if (typeof performance === "undefined" || typeof performance.getEntriesByType !== "function") {
        return "";
      }
      const entries = performance.getEntriesByType("resource") || [];
      for (let i = entries.length - 1; i >= 0; i -= 1) {
        const name = entries[i] && entries[i].name ? String(entries[i].name) : "";
        if (!isDirectHttpMediaUrl(name)) continue;
        const low = name.toLowerCase();
        if (patterns.some((p) => low.includes(p))) {
          return name;
        }
      }
    } catch (_e) {}
    return "";
  }

  function findDouyinAwemeInObj(root, targetId) {
    if (!root || typeof root !== "object") return null;
    const stack = [root];
    const visited = new Set();
    let fallback = null;
    while (stack.length) {
      const cur = stack.pop();
      if (!cur || typeof cur !== "object" || visited.has(cur)) continue;
      visited.add(cur);
      const curId = String(cur.awemeId || cur.aweme_id || "").trim();
      if (curId && /^\d{15,22}$/.test(curId) && (cur.video || cur.desc || cur.authorInfo || cur.author)) {
        if (targetId && curId === targetId) return cur;
        if (!fallback) fallback = cur;
      }
      const vals = Array.isArray(cur) ? cur : Object.values(cur);
      for (let i = vals.length - 1; i >= 0; i -= 1) {
        if (vals[i] && typeof vals[i] === "object") stack.push(vals[i]);
      }
    }
    return fallback;
  }

  function extractDouyinMediaUrlFromAweme(aweme) {
    if (!aweme || typeof aweme !== "object") return "";
    const video = aweme.video || {};
    const lists = [
      video.playApi,
      video.play_addr && video.play_addr.url_list,
      video.playAddr,
      video.bit_rate && video.bit_rate[0] && video.bit_rate[0].play_addr && video.bit_rate[0].play_addr.url_list,
    ];
    for (const item of lists) {
      if (typeof item === "string" && isDirectHttpMediaUrl(item)) return item.trim();
      if (Array.isArray(item)) {
        for (const cand of item) {
          if (typeof cand === "string" && isDirectHttpMediaUrl(cand)) return cand.trim();
          if (cand && typeof cand.src === "string" && isDirectHttpMediaUrl(cand.src)) return cand.src.trim();
        }
      }
    }
    return "";
  }

  async function extractDouyin() {
    const u = new URL(window.location.href);
    const mPath = u.pathname.match(/\/(?:share\/)?(?:video|note)\/(\d{15,22})/);
    const modalId = u.searchParams.get("modal_id") || "";
    let awemeId = (mPath && mPath[1]) || (/^\d{15,22}$/.test(modalId) ? modalId : "");

    let renderData = null;
    try {
      const el = document.getElementById("RENDER_DATA");
      if (el && el.textContent) {
        renderData = JSON.parse(decodeURIComponent(el.textContent.trim()));
      }
    } catch (_e) {}

    const awemeObj =
      findDouyinAwemeInObj(renderData, awemeId) ||
      findDouyinAwemeInObj(window.__INITIAL_STATE__, awemeId);
    if (!awemeId && awemeObj) {
      awemeId = String(awemeObj.awemeId || awemeObj.aweme_id || "").trim();
    }

    const activeVideo = findActiveVideoElement();
    if (!awemeId && activeVideo) {
      try {
        const container =
          typeof activeVideo.closest === "function" ? activeVideo.closest("[data-e2e-vid]") : null;
        const vidAttr = container && container.getAttribute("data-e2e-vid");
        if (vidAttr && /^\d{15,22}$/.test(vidAttr)) awemeId = vidAttr;
      } catch (_e) {}
    }

    const fromVideo = extractHttpMediaFromVideoEl(activeVideo);
    let mediaUrl = fromVideo.url;
    if (!mediaUrl && awemeObj) {
      mediaUrl = extractDouyinMediaUrlFromAweme(awemeObj);
    }
    if (!mediaUrl) {
      mediaUrl = findMediaResourceInPerformance([
        "douyinvod.com",
        "bytevcloud.com",
        "/aweme/v1/play",
        "mime_type=video",
      ]);
    }

    if (!awemeId && !activeVideo && !mediaUrl) {
      return { supported: false, reason: "当前抖音页面未检测到正在播放的视频" };
    }

    const canonicalUrl = awemeId
      ? `https://www.douyin.com/video/${awemeId}`
      : window.location.href;
    const domTitle = (document.title || "").replace(/\s*-\s*抖音\s*$/, "").trim();
    const title = String((awemeObj && awemeObj.desc) || domTitle || "").trim();
    const author = String(
      (awemeObj && ((awemeObj.authorInfo && awemeObj.authorInfo.nickname) || (awemeObj.author && awemeObj.author.nickname))) ||
        ""
    ).trim();
    let duration = 0;
    if (awemeObj && awemeObj.video && awemeObj.video.duration) {
      const rawDur = Number(awemeObj.video.duration) || 0;
      duration = rawDur > 10000 ? Math.round(rawDur / 1000) : Math.round(rawDur);
    } else if (activeVideo && Number.isFinite(activeVideo.duration) && activeVideo.duration > 0) {
      duration = Math.round(activeVideo.duration);
    }

    const ua = typeof navigator !== "undefined" && navigator.userAgent ? navigator.userAgent : "";
    const mediaHeaders = { Referer: "https://www.douyin.com/" };
    if (ua) mediaHeaders["User-Agent"] = ua;

    return {
      supported: true,
      platform: "douyin",
      url: canonicalUrl,
      title,
      author,
      description: "",
      publish_time: "",
      duration,
      has_subtitles: false,
      has_media_url: Boolean(mediaUrl),
      media_url: mediaUrl,
      media_headers: mediaUrl ? mediaHeaders : {},
      media_error:
        !mediaUrl && fromVideo.sawBlob
          ? "暂未捕获到可直拉媒体流，可点击播放 1 秒后重试，或使用本地目录同步"
          : !mediaUrl
          ? "暂未捕获到可直拉媒体流，可点击播放 1 秒后重试，或使用本地目录同步"
          : "",
      subtitles_srt: "",
    };
  }

  function findTikTokItemStruct(root, targetId) {
    if (!root || typeof root !== "object") return null;
    const stack = [root];
    const visited = new Set();
    let fallback = null;
    while (stack.length) {
      const cur = stack.pop();
      if (!cur || typeof cur !== "object" || visited.has(cur)) continue;
      visited.add(cur);
      if (cur.id && cur.video && typeof cur.video === "object" && /^\d{10,22}$/.test(String(cur.id))) {
        if (targetId && String(cur.id) === targetId) return cur;
        if (!fallback) fallback = cur;
      }
      const vals = Array.isArray(cur) ? cur : Object.values(cur);
      for (let i = vals.length - 1; i >= 0; i -= 1) {
        if (vals[i] && typeof vals[i] === "object") stack.push(vals[i]);
      }
    }
    return fallback;
  }

  async function extractTikTok(includeSubtitles) {
    const u = new URL(window.location.href);
    const mPath = u.pathname.match(/\/(?:@[^/]+\/)?(?:video|v)\/(\d{10,22})/);
    let videoId = (mPath && mPath[1]) || "";

    let rehydration = null;
    try {
      const el =
        document.getElementById("__UNIVERSAL_DATA_FOR_REHYDRATION__") ||
        document.getElementById("SIGI_STATE");
      if (el && el.textContent) {
        rehydration = JSON.parse(el.textContent.trim());
      }
    } catch (_e) {}

    const item = findTikTokItemStruct(rehydration, videoId);
    if (!videoId && item && item.id) {
      videoId = String(item.id);
    }

    const activeVideo = findActiveVideoElement();
    if (!videoId && !activeVideo) {
      return { supported: false, reason: "当前 TikTok 页面未检测到正在播放的视频" };
    }

    const authorObj = (item && item.author) || {};
    const authorHandle = String(authorObj.uniqueId || "").trim();
    const author = String(authorObj.nickname || authorHandle || "").trim();
    const canonicalUrl =
      videoId && authorHandle
        ? `https://www.tiktok.com/@${authorHandle}/video/${videoId}`
        : videoId
        ? `https://www.tiktok.com/video/${videoId}`
        : window.location.href;

    const domTitle = (document.title || "").replace(/\s*\|\s*TikTok\s*$/i, "").trim();
    const title = String((item && item.desc) || domTitle || "").trim();
    const videoObj = (item && item.video) || {};
    const duration =
      Number(videoObj.duration) ||
      (activeVideo && Number.isFinite(activeVideo.duration) ? Math.round(activeVideo.duration) : 0);
    let publishTime = "";
    if (item && item.createTime) {
      const d = new Date(Number(item.createTime) * 1000);
      if (!Number.isNaN(d.getTime())) publishTime = d.toISOString().slice(0, 10);
    }

    // 1) 优先检测 TikTok 页面现成文本字幕（如 WebVTT）
    const subInfos = Array.isArray(videoObj.subtitleInfos) ? videoObj.subtitleInfos : [];
    const usableSubs = subInfos.filter((s) => s && isDirectHttpMediaUrl(s.Url || s.url));
    const bestSub = pickBestLangTrack(
      usableSubs,
      (s) => (s && (s.LanguageCodeName || s.languageCode || s.LanguageID)) || "",
      (s) => String((s && s.Source) || "").toUpperCase() === "ASR"
    );

    let subtitlesSrt = "";
    let subtitleSource = "";
    if (includeSubtitles && bestSub) {
      const subUrl = String(bestSub.Url || bestSub.url);
      try {
        const resp = await fetch(subUrl, { credentials: "include" });
        if (resp.ok) {
          const vtt = await resp.text();
          subtitlesSrt = parseWebVttToSrt(vtt);
          if (subtitlesSrt) subtitleSource = "tiktok_vtt";
        }
      } catch (_e) {
        subtitlesSrt = "";
      }
    }

    // 2) 媒体直链兜底（过滤 blob:）
    const fromVideo = extractHttpMediaFromVideoEl(activeVideo);
    let mediaUrl = fromVideo.url;
    if (!mediaUrl) {
      for (const cand of [videoObj.playAddr, videoObj.downloadAddr]) {
        if (typeof cand === "string" && isDirectHttpMediaUrl(cand)) {
          mediaUrl = cand.trim();
          break;
        }
      }
    }
    if (!mediaUrl) {
      mediaUrl = findMediaResourceInPerformance([
        "tiktokcdn",
        "tiktokv.com",
        "mime_type=video",
      ]);
    }

    const ua = typeof navigator !== "undefined" && navigator.userAgent ? navigator.userAgent : "";
    const mediaHeaders = { Referer: "https://www.tiktok.com/" };
    if (ua) mediaHeaders["User-Agent"] = ua;

    return {
      supported: true,
      platform: "tiktok",
      url: canonicalUrl,
      title,
      author,
      description: "",
      publish_time: publishTime,
      duration,
      has_subtitles: Boolean(bestSub),
      subtitle_lang: bestSub ? String(bestSub.LanguageCodeName || bestSub.languageCode || "") : "",
      subtitle_source: subtitleSource,
      subtitles_srt: subtitlesSrt,
      has_media_url: Boolean(mediaUrl),
      media_url: mediaUrl,
      media_headers: mediaUrl ? mediaHeaders : {},
      media_error:
        !bestSub && !mediaUrl
          ? "暂未捕获到可直拉媒体流，可点击播放 1 秒后重试"
          : "",
    };
  }

  window.__PEAKTOME_HELPERS__ = {
    formatSrtTimeMs,
    cuesToSrt,
    isDirectHttpMediaUrl,
    parseWebVttToSrt,
    findTranscriptParams,
    parseInnertubeTranscript,
    parseYouTubeJson3,
    parseYouTubeXml,
    parseTimedtextRawToSrt,
    fetchSubtitlesViaInnerTubeClients,
    readInterceptorCacheSrt,
    fetchFromInterceptorCache,
    findSignedTimedtextUrl,
    fetchFromPerformanceTimedtext,
    parseDisplayClockToMs,
    readTranscriptSegmentsFromDom,
    extractFromTranscriptDom,
    getCookieValue,
    computeSapisidHash,
    fetchYouTubeSubtitlesSrt,
    fetchYouTubeInnertubeTranscriptSrt,
  };

  window.__PEAKTOME_EXTRACT__ = async function (options) {
    const includeSubtitles = Boolean(options && options.includeSubtitles);
    const host = (window.location.hostname || "").toLowerCase();
    if (host === "youtube.com" || host.endsWith(".youtube.com") || host === "youtu.be") {
      return extractYouTube(includeSubtitles);
    }
    if (host === "bilibili.com" || host.endsWith(".bilibili.com")) {
      return extractBilibili(includeSubtitles);
    }
    if (
      host === "douyin.com" ||
      host.endsWith(".douyin.com") ||
      host === "iesdouyin.com" ||
      host.endsWith(".iesdouyin.com")
    ) {
      return extractDouyin();
    }
    if (host === "tiktok.com" || host.endsWith(".tiktok.com")) {
      return extractTikTok(includeSubtitles);
    }
    return { supported: false, reason: "当前页面不是支持的 YouTube / B 站 / 抖音 / TikTok 视频页" };
  };
})();
