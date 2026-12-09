/* KnowReel 浏览器页面提取器（运行于页面 MAIN world，零外部依赖） */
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

  async function fetchYouTubeSubtitlesSrt(track) {
    if (!track || !track.baseUrl) return "";
    const baseUrl = String(track.baseUrl);
    try {
      const sep = baseUrl.includes("?") ? "&" : "?";
      const jsonResp = await fetch(`${baseUrl}${sep}fmt=json3`, { credentials: "include" });
      if (jsonResp.ok) {
        const rawText = await jsonResp.text();
        if (rawText && rawText.trim().startsWith("{")) {
          const srt = parseYouTubeJson3(JSON.parse(rawText));
          if (srt && srt.trim()) return srt;
        }
      }
    } catch (_e) {
      // 回退 XML 格式
    }
    try {
      const xmlResp = await fetch(baseUrl, { credentials: "include" });
      if (xmlResp.ok) {
        const xmlText = await xmlResp.text();
        if (xmlText && xmlText.trim()) {
          const srt = parseYouTubeXml(xmlText);
          if (srt && srt.trim()) return srt;
        }
      }
    } catch (_e) {
      return "";
    }
    return "";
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

    try {
      const resp = await fetch(
        `/youtubei/v1/get_transcript?key=${encodeURIComponent(String(apiKey))}&prettyPrint=false`,
        {
          method: "POST",
          credentials: "include",
          headers: { "Content-Type": "application/json" },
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
      if (bestTrack) {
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
        subtitleError = bestTrack
          ? "captionTracks 返回空响应且站内 get_transcript 未获取到字幕"
          : "当前视频未提供可用字幕轨道";
      }
    }

    const hasTranscriptFallback = Boolean(findTranscriptParams(window.ytInitialData));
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

  window.__KNOWREEL_HELPERS__ = {
    formatSrtTimeMs,
    cuesToSrt,
    findTranscriptParams,
    parseInnertubeTranscript,
    parseYouTubeJson3,
    parseYouTubeXml,
    fetchYouTubeSubtitlesSrt,
    fetchYouTubeInnertubeTranscriptSrt,
  };

  window.__KNOWREEL_EXTRACT__ = async function (options) {
    const includeSubtitles = Boolean(options && options.includeSubtitles);
    const host = (window.location.hostname || "").toLowerCase();
    if (host === "youtube.com" || host.endsWith(".youtube.com") || host === "youtu.be") {
      return extractYouTube(includeSubtitles);
    }
    if (host === "bilibili.com" || host.endsWith(".bilibili.com")) {
      return extractBilibili(includeSubtitles);
    }
    return { supported: false, reason: "当前页面不是支持的 YouTube / B 站视频页" };
  };
})();
