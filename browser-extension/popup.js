(function () {
  "use strict";

  const LOCAL_BASE_URL = "http://127.0.0.1:17865";
  const HEALTH_URL = `${LOCAL_BASE_URL}/api/health`;
  const INGEST_URL = `${LOCAL_BASE_URL}/api/ingest`;

  const healthBadge = document.getElementById("health-badge");
  const offlinePanel = document.getElementById("offline-panel");
  const unsupportedPanel = document.getElementById("unsupported-panel");
  const unsupportedReason = document.getElementById("unsupported-reason");
  const videoPanel = document.getElementById("video-panel");
  const platformBadge = document.getElementById("platform-badge");
  const subtitleBadge = document.getElementById("subtitle-badge");
  const videoTitle = document.getElementById("video-title");
  const videoAuthor = document.getElementById("video-author");
  const sendBtn = document.getElementById("send-btn");
  const retryBtn = document.getElementById("retry-btn");
  const statusMsg = document.getElementById("status-msg");

  let activeTabId = null;
  let previewInfo = null;

  function showOnly(panel) {
    offlinePanel.classList.add("hidden");
    unsupportedPanel.classList.add("hidden");
    videoPanel.classList.add("hidden");
    if (panel) panel.classList.remove("hidden");
  }

  function setStatus(text, isError) {
    statusMsg.textContent = text;
    statusMsg.classList.remove("hidden", "status-ok", "status-err");
    statusMsg.classList.add(isError ? "status-err" : "status-ok");
  }

  async function checkLocalHealth() {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 2500);
    try {
      const resp = await fetch(HEALTH_URL, { method: "GET", signal: controller.signal });
      if (!resp.ok) return null;
      const data = await resp.json();
      if (data && data.status === "ok") return data;
      return null;
    } catch (_e) {
      return null;
    } finally {
      clearTimeout(timer);
    }
  }

  async function runPageExtractor(tabId, includeSubtitles) {
    await chrome.scripting.executeScript({
      target: { tabId },
      world: "MAIN",
      files: ["extractor.js"],
    });
    const results = await chrome.scripting.executeScript({
      target: { tabId },
      world: "MAIN",
      func: (inc) => {
        if (typeof window.__PEAKTOME_EXTRACT__ === "function") {
          return window.__PEAKTOME_EXTRACT__({ includeSubtitles: inc });
        }
        return { supported: false, reason: "页面提取器初始化失败" };
      },
      args: [Boolean(includeSubtitles)],
    });
    return (results && results[0] && results[0].result) || { supported: false, reason: "未能读取当前页面信息" };
  }

  async function initPopup() {
    statusMsg.classList.add("hidden");
    healthBadge.textContent = "检测中…";
    healthBadge.className = "badge badge-muted";

    const health = await checkLocalHealth();
    if (!health) {
      healthBadge.textContent = "未连接";
      healthBadge.className = "badge badge-off";
      showOnly(offlinePanel);
      return;
    }

    healthBadge.textContent = `在线 v${health.version || "0.1.0"}`;
    healthBadge.className = "badge badge-ok";

    const tabs = await chrome.tabs.query({ active: true, currentWindow: true });
    const tab = tabs && tabs[0];
    if (!tab || !tab.id || !tab.url || !/^https?:\/\//i.test(tab.url)) {
      unsupportedReason.textContent = "当前页面不是支持的 YouTube / B 站 / 抖音 / TikTok 视频页。";
      showOnly(unsupportedPanel);
      return;
    }

    activeTabId = tab.id;
    try {
      previewInfo = await runPageExtractor(activeTabId, false);
    } catch (_e) {
      unsupportedReason.textContent = "无法读取当前页面（请确认在 YouTube / B 站 / 抖音 / TikTok 视频页打开）。";
      showOnly(unsupportedPanel);
      return;
    }

    if (!previewInfo || !previewInfo.supported) {
      unsupportedReason.textContent = (previewInfo && previewInfo.reason) || "当前页面不是支持的 YouTube / B 站 / 抖音 / TikTok 视频页。";
      showOnly(unsupportedPanel);
      return;
    }

    const platformNames = {
      youtube: "YouTube",
      bilibili: "Bilibili",
      douyin: "抖音",
      tiktok: "TikTok",
    };
    platformBadge.textContent = platformNames[previewInfo.platform] || previewInfo.platform;
    if (previewInfo.has_subtitles) {
      const langNote = previewInfo.subtitle_lang ? `（${previewInfo.subtitle_lang}）` : "";
      subtitleBadge.textContent = `✓ 已检测到字幕（直投笔记）${langNote}`;
      subtitleBadge.className = "tag tag-ok";
    } else if (previewInfo.has_media_url) {
      subtitleBadge.textContent = "✓ 已捕获媒体直链（本地拉流转写）";
      subtitleBadge.className = "tag tag-ok";
    } else if (previewInfo.platform === "douyin" || previewInfo.platform === "tiktok") {
      subtitleBadge.textContent = "未捕获到直拉媒体流";
      subtitleBadge.className = "tag tag-muted";
      if (previewInfo.media_error) {
        setStatus(previewInfo.media_error, true);
      }
    } else {
      subtitleBadge.textContent = "无现成字幕（将由本地自动提取）";
      subtitleBadge.className = "tag tag-muted";
      if (previewInfo.media_error) {
        setStatus(previewInfo.media_error, true);
      }
    }

    videoTitle.textContent = previewInfo.title || previewInfo.url;
    videoAuthor.textContent = previewInfo.author ? `作者：${previewInfo.author}` : "";
    sendBtn.disabled = false;
    sendBtn.textContent = "收进 PeakTome";
    showOnly(videoPanel);
  }

  sendBtn.addEventListener("click", async () => {
    if (!activeTabId) return;
    sendBtn.disabled = true;
    sendBtn.textContent = "提取并发送中…";
    statusMsg.classList.add("hidden");

    try {
      const fullData = await runPageExtractor(activeTabId, true);
      if (!fullData || !fullData.supported || !fullData.url) {
        setStatus("提取视频信息失败，请刷新页面后重试。", true);
        sendBtn.disabled = false;
        sendBtn.textContent = "收进 PeakTome";
        return;
      }

      const payload = {
        url: fullData.url,
        title: fullData.title || "",
        author: fullData.author || "",
        description: fullData.description || "",
        publish_time: fullData.publish_time || "",
        duration: Number(fullData.duration) || 0,
      };
      if (fullData.subtitles_srt && fullData.subtitles_srt.trim()) {
        payload.subtitles_srt = fullData.subtitles_srt;
      }
      if (fullData.media_url && fullData.media_url.trim()) {
        payload.media_url = fullData.media_url.trim();
        if (fullData.media_headers && typeof fullData.media_headers === "object") {
          payload.media_headers = fullData.media_headers;
        }
      }

      // 抖音/TikTok 若既无字幕也无直链，直接明确提示用户而非静默发送失败
      if (
        (fullData.platform === "douyin" || fullData.platform === "tiktok") &&
        !payload.subtitles_srt &&
        !payload.media_url
      ) {
        setStatus(
          fullData.media_error || "暂未捕获到可直拉媒体流，可点击播放 1 秒后重试，或使用本地目录同步",
          true
        );
        sendBtn.disabled = false;
        sendBtn.textContent = "收进 PeakTome";
        return;
      }

      const resp = await fetch(INGEST_URL, {
        method: "POST",
        headers: { "Content-Type": "application/json; charset=utf-8" },
        body: JSON.stringify(payload),
      });

      if (resp.status === 202) {
        const ack = await resp.json();
        if (ack.has_subtitles) {
          const srcMap = {
            innertube_mobile: "（已通过移动端接口直投字幕，跳过下载与 ASR）",
            player_intercept: "（已通过播放器拦截直投字幕，跳过下载与 ASR）",
            player_timedtext: "（已通过播放器字幕直投，跳过下载与 ASR）",
            transcript_dom: "（已通过页面转录稿直投字幕，跳过下载与 ASR）",
            innertube_transcript: "（已通过站内转录接口直投字幕，跳过下载与 ASR）",
            tiktok_vtt: "（已通过 TikTok 字幕直投，跳过下载与 ASR）",
            caption_track: "（已附带字幕，跳过下载与 ASR）",
          };
          const srcHint = srcMap[fullData.subtitle_source] || "（已附带字幕，跳过下载与 ASR）";
          setStatus(`已发送，后台生成笔记中…${srcHint}`, false);
        } else if (ack.has_media_url) {
          setStatus("已发送，后台拉流转写并生成笔记中…（已捕获媒体直链）", false);
        } else {
          const reason = fullData.subtitle_error
            ? `（${fullData.subtitle_error}）`
            : "";
          setStatus(`字幕提取为空${reason}，已回退本地下载模式`, true);
        }
        sendBtn.textContent = "已发送 ✓";
      } else {
        const errData = await resp.json().catch(() => ({}));
        setStatus(`发送失败：${errData.error || `HTTP ${resp.status}`}`, true);
        sendBtn.disabled = false;
        sendBtn.textContent = "收进 PeakTome";
      }
    } catch (_e) {
      setStatus("无法连接本地 PeakTome，请确认 peaktome watch 正在运行。", true);
      sendBtn.disabled = false;
      sendBtn.textContent = "收进 PeakTome";
    }
  });

  retryBtn.addEventListener("click", () => {
    initPopup();
  });

  initPopup();
})();
