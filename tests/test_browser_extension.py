"""Goal 4 子批次 B：Manifest V3 浏览器扩展结构合法性、最小权限与接口契约测试。"""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

from peaktome.local_server import DEFAULT_LOCAL_PORT, validate_ingest_request
from peaktome.pipeline import normalize_subtitles_to_srt

EXT_DIR = Path(__file__).resolve().parent.parent / "browser-extension"


def test_browser_extension_manifest_v3_and_minimal_permissions():
    manifest_path = EXT_DIR / "manifest.json"
    assert manifest_path.is_file()

    # 零构建约束：不得引入 package.json 或 node_modules
    assert not (EXT_DIR / "package.json").exists()
    assert not (EXT_DIR / "node_modules").exists()

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["manifest_version"] == 3
    assert manifest["name"]
    assert manifest["version"]

    # 权限严格最小化：仅 activeTab + scripting，主机权限仅限 127.0.0.1
    assert set(manifest["permissions"]) == {"activeTab", "scripting"}
    assert manifest["host_permissions"] == ["http://127.0.0.1/*"]

    # content_scripts 注册 document_start MAIN world 拦截器
    cs = manifest.get("content_scripts") or []
    assert len(cs) == 1
    assert cs[0]["matches"] == ["*://*.youtube.com/*"]
    assert cs[0]["js"] == ["interceptor.js"]
    assert cs[0]["run_at"] == "document_start"
    assert cs[0]["world"] == "MAIN"

    popup_file = EXT_DIR / manifest["action"]["default_popup"]
    assert popup_file.is_file()
    assert (EXT_DIR / "popup.css").is_file()
    assert (EXT_DIR / "popup.js").is_file()
    assert (EXT_DIR / "extractor.js").is_file()
    assert (EXT_DIR / "interceptor.js").is_file()


def test_browser_extension_endpoints_and_ui_copy_contract():
    popup_html = (EXT_DIR / "popup.html").read_text(encoding="utf-8")
    popup_js = (EXT_DIR / "popup.js").read_text(encoding="utf-8")
    extractor_js = (EXT_DIR / "extractor.js").read_text(encoding="utf-8")

    assert "收进 PeakTome" in popup_html
    assert "本地 PeakTome 未运行" in popup_html
    assert f"http://127.0.0.1:{DEFAULT_LOCAL_PORT}" in popup_js
    assert "/api/health" in popup_js
    assert "/api/ingest" in popup_js
    assert "已发送，后台生成笔记中" in popup_js
    assert "已回退至本地下载与 ASR 队列" in popup_js
    assert "已通过移动端接口直投字幕" in popup_js
    assert "已通过播放器拦截直投字幕" in popup_js
    assert "已通过播放器字幕直投" in popup_js
    assert "已通过页面转录稿直投字幕" in popup_js
    assert "__PEAKTOME_EXTRACT__" in extractor_js
    assert "ytInitialPlayerResponse" in extractor_js
    assert "/youtubei/v1/get_transcript" in extractor_js
    assert "getTranscriptEndpoint" in extractor_js
    assert "INNERTUBE_API_KEY" in extractor_js
    assert "SAPISIDHASH" in extractor_js
    assert "ytd-transcript-segment-renderer" in extractor_js
    assert "bilibili.com" in extractor_js


def test_browser_extension_js_syntax_and_srt_payload_contract():
    # 若环境装有 node，顺带执行纯语法检查（--check）
    node = shutil.which("node")
    if node:
        for js_name in ("interceptor.js", "extractor.js", "popup.js"):
            proc = subprocess.run(
                [node, "--check", str(EXT_DIR / js_name)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
            assert proc.returncode == 0, f"{js_name} 语法检查失败: {proc.stderr}"

    # 验证扩展构造的标准载荷 100% 通过后端 validate_ingest_request 与 normalize_subtitles_to_srt
    sample_ext_payload = {
        "url": "https://www.youtube.com/watch?v=DIq0g3bZ7Bk",
        "title": "Sample YouTube Title",
        "author": "ChannelName",
        "description": "Video description",
        "publish_time": "2026-12-01",
        "duration": 612,
        "subtitles_srt": (
            "1\n00:00:00,000 --> 00:00:03,500\nWelcome to the architecture walkthrough.\n\n"
            "2\n00:00:03,500 --> 00:00:07,200\nToday we cover local-first knowledge pipelines.\n"
        ),
    }
    cleaned, err = validate_ingest_request(sample_ext_payload)
    assert err == ""
    assert cleaned is not None
    assert cleaned["platform"] == "youtube"
    srt = normalize_subtitles_to_srt(cleaned["subtitles_srt"])
    assert "00:00:00,000 --> 00:00:03,500" in srt
    assert "local-first knowledge pipelines" in srt


def test_youtube_extractor_falls_back_to_innertube_get_transcript_when_baseurl_empty():
    """验证当 captionTracks.baseUrl 返回空响应时，extractor.js 自动走 /youtubei/v1/get_transcript 兜底。"""
    node = shutil.which("node")
    if not node:
        return

    extractor_code = (EXT_DIR / "extractor.js").read_text(encoding="utf-8")
    harness = r"""
const fs = require("fs");
const vm = require("vm");

const fetchCalls = [];
const sandbox = {
  URL,
  Date,
  console,
  document: {
    title: "Test YT Video - YouTube",
    getElementById: () => null,
    createElement: () => ({ innerHTML: "", value: "" }),
  },
  window: {
    location: {
      href: "https://www.youtube.com/watch?v=KRPaYW5KEO8",
      hostname: "www.youtube.com",
    },
    ytInitialPlayerResponse: {
      videoDetails: {
        videoId: "KRPaYW5KEO8",
        title: "Test YT Video",
        author: "TestChannel",
        shortDescription: "Desc",
        lengthSeconds: "120",
      },
      captions: {
        playerCaptionsTracklistRenderer: {
          captionTracks: [
            { languageCode: "en", baseUrl: "https://www.youtube.com/api/timedtext?v=KRPaYW5KEO8&lang=en" },
          ],
        },
      },
    },
    ytInitialData: {
      currentVideoEndpoint: { watchEndpoint: { videoId: "KRPaYW5KEO8" } },
      engagementPanels: [
        {
          engagementPanelSectionListRenderer: {
            content: {
              continuationItemRenderer: {
                continuationEndpoint: {
                  getTranscriptEndpoint: { params: "MOCK_TRANSCRIPT_PARAMS_123" },
                },
              },
            },
          },
        },
      ],
    },
    ytcfg: {
      get: (k) => {
        if (k === "INNERTUBE_API_KEY") return "MOCK_KEY";
        if (k === "INNERTUBE_CONTEXT") return { client: { clientName: "WEB" } };
        return null;
      },
    },
  },
  fetch: async (url, opts) => {
    fetchCalls.push({ url: String(url), method: (opts && opts.method) || "GET", credentials: opts && opts.credentials });
    // 模拟 captionTracks.baseUrl 返回 200 空响应（YouTube 常见反爬行为）
    if (String(url).includes("/api/timedtext")) {
      return { ok: true, text: async () => "" };
    }
    // 模拟站内 Innertube get_transcript 成功返回带时间戳字幕
    if (String(url).includes("/youtubei/v1/get_transcript")) {
      const body = JSON.parse(opts.body);
      if (body.params !== "MOCK_TRANSCRIPT_PARAMS_123") {
        return { ok: false, text: async () => "" };
      }
      return {
        ok: true,
        text: async () => JSON.stringify({
          actions: [{
            updateEngagementPanelAction: {
              content: {
                transcriptRenderer: {
                  body: {
                    transcriptBodyRenderer: {
                      cueGroups: [
                        {
                          transcriptCueGroupRenderer: {
                            cues: [{
                              transcriptSegmentRenderer: {
                                startMs: "1000",
                                endMs: "4500",
                                snippet: { runs: [{ text: "First fallback line." }] },
                              },
                            }],
                          },
                        },
                        {
                          transcriptCueGroupRenderer: {
                            cues: [{
                              transcriptSegmentRenderer: {
                                startMs: "4500",
                                endMs: "8000",
                                snippet: { runs: [{ text: "Second fallback line." }] },
                              },
                            }],
                          },
                        },
                      ],
                    },
                  },
                },
              },
            },
          }],
        }),
      };
    }
    return { ok: false, text: async () => "" };
  },
};
sandbox.globalThis = sandbox;
sandbox.location = sandbox.window.location;
vm.createContext(sandbox);
vm.runInContext(process.env.EXTRACTOR_CODE, sandbox);

(async () => {
  const res = await sandbox.window.__PEAKTOME_EXTRACT__({ includeSubtitles: true });
  console.log(JSON.stringify({ res, fetchCalls }));
})();
"""
    import os

    env = os.environ.copy()
    env["EXTRACTOR_CODE"] = extractor_code
    proc = subprocess.run(
        [node, "-e", harness],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    assert proc.returncode == 0, f"Node harness failed: {proc.stderr}"
    out = json.loads(proc.stdout)
    res = out["res"]
    fetch_calls = out["fetchCalls"]

    assert res["supported"] is True
    assert res["subtitle_source"] == "innertube_transcript"
    assert res["subtitle_error"] == ""
    assert "00:00:01,000 --> 00:00:04,500" in res["subtitles_srt"]
    assert "First fallback line." in res["subtitles_srt"]
    assert "Second fallback line." in res["subtitles_srt"]
    # 确认先尝试了 timedtext baseUrl（带 credentials: include），空响应后走 POST /youtubei/v1/get_transcript
    assert any("/api/timedtext" in c["url"] and c["credentials"] == "include" for c in fetch_calls)
    assert any("/youtubei/v1/get_transcript" in c["url"] and c["method"] == "POST" for c in fetch_calls)


def test_youtube_extractor_channel1_performance_pot_url():
    """通道 1：优先命中 performance 中包含 pot= 的最新 /api/timedtext 资源链接。"""
    node = shutil.which("node")
    if not node:
        return

    import os

    extractor_code = (EXT_DIR / "extractor.js").read_text(encoding="utf-8")
    harness = r"""
const vm = require("vm");
const fetched = [];
const sandbox = {
  URL,
  Date,
  setTimeout,
  console,
  performance: {
    getEntriesByType: (t) => {
      if (t !== "resource") return [];
      return [
        { name: "https://www.youtube.com/api/timedtext?v=KRPaYW5KEO8&lang=en", startTime: 100 },
        { name: "https://www.youtube.com/api/timedtext?v=OTHER123456&lang=en&pot=wrongvid", startTime: 200 },
        { name: "https://www.youtube.com/api/timedtext?v=KRPaYW5KEO8&lang=en&pot=OLD_POT", startTime: 150 },
        { name: "https://www.youtube.com/api/timedtext?v=KRPaYW5KEO8&lang=en&pot=FRESH_POT&fmt=json3", startTime: 300 },
      ];
    },
  },
  document: {
    title: "Pot Test - YouTube",
    getElementById: () => null,
    querySelector: () => null,
    querySelectorAll: () => [],
    createElement: () => ({ innerHTML: "", value: "" }),
  },
  window: {
    location: {
      href: "https://www.youtube.com/watch?v=KRPaYW5KEO8",
      hostname: "www.youtube.com",
      origin: "https://www.youtube.com",
    },
    ytInitialPlayerResponse: {
      videoDetails: { videoId: "KRPaYW5KEO8", title: "Pot Test", author: "A", lengthSeconds: "60" },
      captions: { playerCaptionsTracklistRenderer: { captionTracks: [] } },
    },
  },
  fetch: async (url, opts) => {
    fetched.push({ url: String(url), credentials: opts && opts.credentials });
    if (String(url).includes("pot=FRESH_POT")) {
      return {
        ok: true,
        text: async () => JSON.stringify({
          events: [{ tStartMs: 2000, dDurationMs: 3000, segs: [{ utf8: "Signed pot subtitle." }] }],
        }),
      };
    }
    return { ok: true, text: async () => "" };
  },
};
sandbox.globalThis = sandbox;
sandbox.location = sandbox.window.location;
vm.createContext(sandbox);
vm.runInContext(process.env.EXTRACTOR_CODE, sandbox);

(async () => {
  const res = await sandbox.window.__PEAKTOME_EXTRACT__({ includeSubtitles: true });
  console.log(JSON.stringify({ res, fetched }));
})();
"""
    env = os.environ.copy()
    env["EXTRACTOR_CODE"] = extractor_code
    proc = subprocess.run([node, "-e", harness], env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)
    assert proc.returncode == 0, f"Node harness failed: {proc.stderr}"
    out = json.loads(proc.stdout)
    assert out["res"]["subtitle_source"] == "player_timedtext"
    assert "00:00:02,000 --> 00:00:05,000" in out["res"]["subtitles_srt"]
    assert "Signed pot subtitle." in out["res"]["subtitles_srt"]
    timedtext_calls = [c for c in out["fetched"] if "/api/timedtext" in c["url"]]
    assert len(timedtext_calls) == 1
    assert "pot=FRESH_POT" in timedtext_calls[0]["url"]
    assert timedtext_calls[0]["credentials"] == "include"


def test_youtube_extractor_channel2_transcript_dom_extraction():
    """通道 2：点击原生 Show transcript 按钮并从 DOM 段落提取标准 SRT 后恢复面板原状。"""
    node = shutil.which("node")
    if not node:
        return

    import os

    extractor_code = (EXT_DIR / "extractor.js").read_text(encoding="utf-8")
    harness = r"""
const vm = require("vm");
let panelOpen = false;
let closedBack = false;

const fakeSegments = [
  {
    querySelector: (sel) => {
      if (sel === ".segment-timestamp") return { textContent: "0:05" };
      if (sel === ".segment-text") return { textContent: "First DOM transcript line" };
      return null;
    },
  },
  {
    querySelector: (sel) => {
      if (sel === ".segment-timestamp") return { textContent: "1:02:10" };
      if (sel === ".segment-text") return { textContent: "Second DOM transcript line" };
      return null;
    },
  },
];

const showBtn = {
  getAttribute: () => "Show transcript",
  textContent: "Show transcript",
  click: () => { panelOpen = true; },
};
const closeBtn = {
  click: () => { closedBack = true; panelOpen = false; },
};

const sandbox = {
  URL,
  Date,
  setTimeout,
  console,
  performance: { getEntriesByType: () => [] },
  document: {
    title: "DOM Test - YouTube",
    getElementById: () => null,
    querySelector: (sel) => {
      if (sel === "ytd-video-description-transcript-section-renderer button") return showBtn;
      if (sel.includes("engagement-panel-searchable-transcript")) return closeBtn;
      return null;
    },
    querySelectorAll: (sel) => {
      if (sel === "ytd-transcript-segment-renderer") return panelOpen ? fakeSegments : [];
      return [];
    },
    createElement: () => ({ innerHTML: "", value: "" }),
  },
  window: {
    location: {
      href: "https://www.youtube.com/watch?v=KRPaYW5KEO8",
      hostname: "www.youtube.com",
      origin: "https://www.youtube.com",
    },
    ytInitialPlayerResponse: {
      videoDetails: { videoId: "KRPaYW5KEO8", title: "DOM Test", author: "B", lengthSeconds: "4000" },
      captions: { playerCaptionsTracklistRenderer: { captionTracks: [] } },
    },
  },
  fetch: async () => ({ ok: true, text: async () => "" }),
};
sandbox.globalThis = sandbox;
sandbox.location = sandbox.window.location;
vm.createContext(sandbox);
vm.runInContext(process.env.EXTRACTOR_CODE, sandbox);

(async () => {
  const res = await sandbox.window.__PEAKTOME_EXTRACT__({ includeSubtitles: true });
  console.log(JSON.stringify({ res, closedBack }));
})();
"""
    env = os.environ.copy()
    env["EXTRACTOR_CODE"] = extractor_code
    proc = subprocess.run([node, "-e", harness], env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)
    assert proc.returncode == 0, f"Node harness failed: {proc.stderr}"
    out = json.loads(proc.stdout)
    assert out["res"]["subtitle_source"] == "transcript_dom"
    assert out["closedBack"] is True
    assert "00:00:05,000 --> 01:02:10,000" in out["res"]["subtitles_srt"]
    assert "First DOM transcript line" in out["res"]["subtitles_srt"]
    assert "01:02:10,000 --> 01:02:12,500" in out["res"]["subtitles_srt"]
    assert "Second DOM transcript line" in out["res"]["subtitles_srt"]


def test_youtube_extractor_channel3_sapisidhash_computation_and_header():
    """通道 3：校验 SAPISIDHASH 算法与 Python hashlib.sha1 一致，并填入 get_transcript 请求头。"""
    node = shutil.which("node")
    if not node:
        return

    import hashlib
    import os

    ts = 1700000000
    sid = "TEST_SID_VALUE"
    origin = "https://www.youtube.com"
    expected_sha1 = hashlib.sha1(f"{ts} {sid} {origin}".encode("utf-8")).hexdigest()
    expected_auth = f"SAPISIDHASH {ts}_{expected_sha1}"

    extractor_code = (EXT_DIR / "extractor.js").read_text(encoding="utf-8")
    harness = r"""
const vm = require("vm");
const webcrypto = require("crypto").webcrypto;

const sentHeaders = [];
const sandbox = {
  URL,
  Date,
  TextEncoder,
  Uint8Array,
  crypto: webcrypto,
  setTimeout,
  console,
  performance: { getEntriesByType: () => [] },
  document: {
    cookie: "OTHER=1; SAPISID=TEST_SID_VALUE",
    title: "Hash Test - YouTube",
    getElementById: () => null,
    querySelector: () => null,
    querySelectorAll: () => [],
    createElement: () => ({ innerHTML: "", value: "" }),
  },
  window: {
    location: {
      href: "https://www.youtube.com/watch?v=KRPaYW5KEO8",
      hostname: "www.youtube.com",
      origin: "https://www.youtube.com",
    },
    ytInitialData: {
      currentVideoEndpoint: { watchEndpoint: { videoId: "KRPaYW5KEO8" } },
      engagementPanels: [{ getTranscriptEndpoint: { params: "P_OK" } }],
    },
    ytcfg: {
      get: (k) => (k === "INNERTUBE_API_KEY" ? "K1" : k === "INNERTUBE_CONTEXT" ? { client: {} } : null),
    },
  },
  fetch: async (url, opts) => {
    if (String(url).includes("/youtubei/v1/get_transcript")) {
      sentHeaders.push(opts.headers);
      return {
        ok: true,
        text: async () => JSON.stringify({
          actions: [{
            transcriptSegmentRenderer: {
              startMs: "0",
              endMs: "2000",
              snippet: { simpleText: "Authed line" },
            },
          }],
        }),
      };
    }
    return { ok: true, text: async () => "" };
  },
};
sandbox.globalThis = sandbox;
sandbox.location = sandbox.window.location;
vm.createContext(sandbox);
vm.runInContext(process.env.EXTRACTOR_CODE, sandbox);

(async () => {
  const hashVal = await sandbox.window.__PEAKTOME_HELPERS__.computeSapisidHash(
    "TEST_SID_VALUE",
    "https://www.youtube.com",
    1700000000
  );
  const srt = await sandbox.window.__PEAKTOME_HELPERS__.fetchYouTubeInnertubeTranscriptSrt("KRPaYW5KEO8");
  console.log(JSON.stringify({ hashVal, srt, sentHeaders }));
})();
"""
    env = os.environ.copy()
    env["EXTRACTOR_CODE"] = extractor_code
    proc = subprocess.run([node, "-e", harness], env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)
    assert proc.returncode == 0, f"Node harness failed: {proc.stderr}"
    out = json.loads(proc.stdout)
    assert out["hashVal"] == expected_auth
    assert "Authed line" in out["srt"]
    assert len(out["sentHeaders"]) == 1
    assert out["sentHeaders"][0]["Authorization"].startswith("SAPISIDHASH ")
    assert out["sentHeaders"][0]["X-Origin"] == origin


def test_youtube_extractor_engine1_android_innertube_player():
    """引擎 1：MAIN world 调用 ANDROID InnerTube /youtubei/v1/player 解析字幕轨并转标准 SRT。"""
    node = shutil.which("node")
    if not node:
        return

    import os

    extractor_code = (EXT_DIR / "extractor.js").read_text(encoding="utf-8")
    harness = r"""
const vm = require("vm");
const calls = [];
const sandbox = {
  URL,
  Date,
  setTimeout,
  console,
  performance: { getEntriesByType: () => [] },
  document: {
    title: "Android Test - YouTube",
    getElementById: () => null,
    querySelector: () => null,
    querySelectorAll: () => [],
    createElement: () => ({ innerHTML: "", value: "" }),
  },
  window: {
    location: {
      href: "https://www.youtube.com/watch?v=KRPaYW5KEO8",
      hostname: "www.youtube.com",
      origin: "https://www.youtube.com",
    },
    ytInitialPlayerResponse: {
      videoDetails: { videoId: "KRPaYW5KEO8", title: "Android Test", author: "Ch", lengthSeconds: "90" },
      captions: { playerCaptionsTracklistRenderer: { captionTracks: [] } },
    },
  },
  fetch: async (url, opts) => {
    const u = String(url);
    calls.push({ url: u, method: (opts && opts.method) || "GET", credentials: opts && opts.credentials });
    if (u.includes("/youtubei/v1/player")) {
      const body = JSON.parse(opts.body);
      if (body.context && body.context.client && body.context.client.clientName === "ANDROID") {
        return {
          ok: true,
          text: async () => JSON.stringify({
            captions: {
              playerCaptionsTracklistRenderer: {
                captionTracks: [
                  { languageCode: "en", baseUrl: "https://www.youtube.com/api/timedtext?v=KRPaYW5KEO8&lang=en" },
                  { languageCode: "zh-Hans", baseUrl: "https://www.youtube.com/api/timedtext?v=KRPaYW5KEO8&lang=zh-Hans" },
                ],
              },
            },
          }),
        };
      }
    }
    if (u.includes("lang=zh-Hans")) {
      return {
        ok: true,
        text: async () => JSON.stringify({
          events: [
            { tStartMs: 1200, dDurationMs: 2800, segs: [{ utf8: "移动端接口直投中文字幕。" }] },
          ],
        }),
      };
    }
    return { ok: true, text: async () => "" };
  },
};
sandbox.globalThis = sandbox;
sandbox.location = sandbox.window.location;
vm.createContext(sandbox);
vm.runInContext(process.env.EXTRACTOR_CODE, sandbox);

(async () => {
  const res = await sandbox.window.__PEAKTOME_EXTRACT__({ includeSubtitles: true });
  console.log(JSON.stringify({ res, calls }));
})();
"""
    env = os.environ.copy()
    env["EXTRACTOR_CODE"] = extractor_code
    proc = subprocess.run([node, "-e", harness], env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)
    assert proc.returncode == 0, f"Node harness failed: {proc.stderr}"
    out = json.loads(proc.stdout)
    assert out["res"]["subtitle_source"] == "innertube_mobile"
    assert "00:00:01,200 --> 00:00:04,000" in out["res"]["subtitles_srt"]
    assert "移动端接口直投中文字幕。" in out["res"]["subtitles_srt"]
    assert out["calls"][0]["url"].startswith("/youtubei/v1/player")
    assert out["calls"][0]["credentials"] == "omit"


def test_youtube_interceptor_caches_fetch_and_xhr_and_extractor_consumes():
    """引擎 2：interceptor.js 拦截 fetch 与 XHR /api/timedtext 缓存（最多 5 条）并由 extractor 消费转 SRT。"""
    node = shutil.which("node")
    if not node:
        return

    import os

    interceptor_code = (EXT_DIR / "interceptor.js").read_text(encoding="utf-8")
    extractor_code = (EXT_DIR / "extractor.js").read_text(encoding="utf-8")
    harness = r"""
const vm = require("vm");

class FakeXHR {
  constructor() {
    this._listeners = {};
    this.status = 200;
    this.responseText = "";
  }
  addEventListener(ev, fn) {
    this._listeners[ev] = this._listeners[ev] || [];
    this._listeners[ev].push(fn);
  }
  open(method, url) {
    this._url = url;
  }
  send() {
    if (String(this._url).includes("v=XHRVID00001")) {
      this.responseText = JSON.stringify({
        events: [{ tStartMs: 5000, dDurationMs: 2500, segs: [{ utf8: "Intercepted via XHR." }] }],
      });
    } else {
      this.responseText = JSON.stringify({
        events: [{ tStartMs: 1000, dDurationMs: 2000, segs: [{ utf8: "LRU filler entry." }] }],
      });
    }
    for (const fn of (this._listeners.load || [])) {
      fn.call(this);
    }
  }
}

const sandbox = {
  URL,
  Date,
  setTimeout,
  console,
  performance: { getEntriesByType: () => [] },
  document: {
    title: "Intercept Test - YouTube",
    getElementById: () => null,
    querySelector: () => null,
    querySelectorAll: () => [],
    createElement: () => ({ innerHTML: "", value: "" }),
  },
  window: {
    location: {
      href: "https://www.youtube.com/watch?v=XHRVID00001",
      hostname: "www.youtube.com",
      origin: "https://www.youtube.com",
    },
    XMLHttpRequest: FakeXHR,
    fetch: async (url) => {
      if (String(url).includes("v=FETCHVID001")) {
        const body = JSON.stringify({
          events: [{ tStartMs: 3000, dDurationMs: 2000, segs: [{ utf8: "Intercepted via fetch." }] }],
        });
        return { ok: true, clone: () => ({ text: async () => body }), text: async () => body };
      }
      return { ok: true, clone: () => ({ text: async () => "" }), text: async () => "" };
    },
    ytInitialPlayerResponse: {
      videoDetails: { videoId: "XHRVID00001", title: "Intercept Test", author: "Ch", lengthSeconds: "60" },
      captions: { playerCaptionsTracklistRenderer: { captionTracks: [] } },
    },
  },
};
sandbox.fetch = (...args) => sandbox.window.fetch(...args);
sandbox.XMLHttpRequest = sandbox.window.XMLHttpRequest;
sandbox.globalThis = sandbox;
sandbox.location = sandbox.window.location;
vm.createContext(sandbox);
vm.runInContext(process.env.INTERCEPTOR_CODE, sandbox);
vm.runInContext(process.env.EXTRACTOR_CODE, sandbox);

(async () => {
  // 1) 通过 fetch 拦截缓存 1 条并等待微任务落盘
  await sandbox.window.fetch("https://www.youtube.com/api/timedtext?v=FETCHVID001&lang=en&fmt=json3");
  await new Promise((r) => setTimeout(r, 15));
  // 2) 通过 XHR 拦截缓存 5 条（共 6 条，验证 LRU 最多保留 5 条，最早的 FETCHVID001 被淘汰）
  for (const vid of ["FILLVID0001", "FILLVID0002", "FILLVID0003", "FILLVID0004", "XHRVID00001"]) {
    const x = new sandbox.window.XMLHttpRequest();
    x.open("GET", `https://www.youtube.com/api/timedtext?v=${vid}&lang=en&fmt=json3`);
    x.send();
  }
  await new Promise((r) => setTimeout(r, 30));
  const cacheKeys = Object.keys(sandbox.window.__PEAKTOME_SUBTITLE_CACHE__);
  const res = await sandbox.window.__PEAKTOME_EXTRACT__({ includeSubtitles: true });
  console.log(JSON.stringify({ cacheKeys, res }));
})();
"""
    env = os.environ.copy()
    env["INTERCEPTOR_CODE"] = interceptor_code
    env["EXTRACTOR_CODE"] = extractor_code
    proc = subprocess.run([node, "-e", harness], env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)
    assert proc.returncode == 0, f"Node harness failed: {proc.stderr}"
    out = json.loads(proc.stdout)
    assert len(out["cacheKeys"]) == 5
    assert "FETCHVID001" not in out["cacheKeys"]
    assert "XHRVID00001" in out["cacheKeys"]
    assert out["res"]["subtitle_source"] == "player_intercept"
    assert "00:00:05,000 --> 00:00:07,500" in out["res"]["subtitles_srt"]
    assert "Intercepted via XHR." in out["res"]["subtitles_srt"]


def test_douyin_extractor_detail_modal_and_blob_filtering():
    """抖音网页版：支持详情页与 ?modal_id= 浮层提取，过滤 blob: 并提取真实 https 媒体直链。"""
    node = shutil.which("node")
    if not node:
        return

    import os

    extractor_code = (EXT_DIR / "extractor.js").read_text(encoding="utf-8")
    harness = r"""
const vm = require("vm");

async function runCase(href, videoSrc, renderDataObj, perfEntries) {
  const sandbox = {
    URL,
    Date,
    console,
    navigator: { userAgent: "MockUA/1.0" },
    performance: { getEntriesByType: () => perfEntries || [] },
    document: {
      title: "抖音测试 - 抖音",
      getElementById: (id) => {
        if (id === "RENDER_DATA" && renderDataObj) {
          return { textContent: encodeURIComponent(JSON.stringify(renderDataObj)) };
        }
        return null;
      },
      querySelectorAll: (sel) => {
        if (sel === "video" && videoSrc) {
          return [{ currentSrc: videoSrc, src: videoSrc, paused: false, duration: 45.6, querySelectorAll: () => [] }];
        }
        return [];
      },
      createElement: () => ({ innerHTML: "", value: "" }),
    },
    window: {
      location: { href, hostname: "www.douyin.com", origin: "https://www.douyin.com" },
    },
  };
  sandbox.globalThis = sandbox;
  sandbox.location = sandbox.window.location;
  vm.createContext(sandbox);
  vm.runInContext(process.env.EXTRACTOR_CODE, sandbox);
  return sandbox.window.__PEAKTOME_EXTRACT__({ includeSubtitles: true });
}

(async () => {
  // 1) 浮层 ?modal_id= 播放页：video 为 blob:，从 RENDER_DATA 提取真实 https 直链
  const modalRes = await runCase(
    "https://www.douyin.com/discover?modal_id=7123456789012345678",
    "blob:https://www.douyin.com/fake-mse-id",
    {
      aweme: {
        detail: {
          awemeId: "7123456789012345678",
          desc: "浮层视频标题",
          authorInfo: { nickname: "测试博主" },
          video: { duration: 45000, playApi: "https://v26-web.douyinvod.com/real_stream.mp4" },
        },
      },
    },
    []
  );

  // 2) 详情页仅检测到 blob: 且无直链 -> 必须过滤 blob: 并给出明确提示
  const blobOnlyRes = await runCase(
    "https://www.douyin.com/video/7123456789012345679",
    "blob:https://www.douyin.com/only-blob",
    null,
    []
  );
  console.log(JSON.stringify({ modalRes, blobOnlyRes }));
})();
"""
    env = os.environ.copy()
    env["EXTRACTOR_CODE"] = extractor_code
    proc = subprocess.run([node, "-e", harness], env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)
    assert proc.returncode == 0, f"Node harness failed: {proc.stderr}"
    out = json.loads(proc.stdout)

    m = out["modalRes"]
    assert m["supported"] is True
    assert m["platform"] == "douyin"
    assert m["url"] == "https://www.douyin.com/video/7123456789012345678"
    assert m["title"] == "浮层视频标题"
    assert m["author"] == "测试博主"
    assert m["has_media_url"] is True
    assert m["media_url"] == "https://v26-web.douyinvod.com/real_stream.mp4"
    assert m["media_headers"]["Referer"] == "https://www.douyin.com/"

    b = out["blobOnlyRes"]
    assert b["supported"] is True
    assert b["has_media_url"] is False
    assert b["media_url"] == ""
    assert "暂未捕获到可直拉媒体流" in b["media_error"]


def test_tiktok_extractor_prefers_webvtt_subtitles_and_falls_back_to_media_url():
    """TikTok 网页版：有 WebVTT 字幕时优先转 SRT 直投，无字幕时提取真实 https 媒体直链。"""
    node = shutil.which("node")
    if not node:
        return

    import os

    extractor_code = (EXT_DIR / "extractor.js").read_text(encoding="utf-8")
    harness = r"""
const vm = require("vm");

async function runTikTok(withSubs) {
  const rehydration = {
    __DEFAULT_SCOPE__: {
      "webapp.video-detail": {
        itemInfo: {
          itemStruct: {
            id: "7300000000000000001",
            desc: "TikTok Knowledge Clip",
            createTime: 1700000000,
            author: { uniqueId: "alice", nickname: "Alice" },
            video: {
              duration: 65,
              playAddr: "https://v16-webapp.tiktok.com/real_video.mp4",
              subtitleInfos: withSubs
                ? [{ LanguageCodeName: "eng-US", Url: "https://v16-webapp.tiktok.com/sub.vtt", Source: "MT" }]
                : [],
            },
          },
        },
      },
    },
  };
  const sandbox = {
    URL,
    Date,
    console,
    navigator: { userAgent: "MockUA/1.0" },
    performance: { getEntriesByType: () => [] },
    document: {
      title: "TikTok Knowledge Clip | TikTok",
      getElementById: (id) =>
        id === "__UNIVERSAL_DATA_FOR_REHYDRATION__" ? { textContent: JSON.stringify(rehydration) } : null,
      querySelectorAll: () => [],
      createElement: () => ({ innerHTML: "", value: "" }),
    },
    window: {
      location: {
        href: "https://www.tiktok.com/@alice/video/7300000000000000001",
        hostname: "www.tiktok.com",
        origin: "https://www.tiktok.com",
      },
    },
    fetch: async () => ({
      ok: true,
      text: async () => "WEBVTT\n\n00:00:01.000 --> 00:00:04.200\nHello from TikTok VTT.\n",
    }),
  };
  sandbox.globalThis = sandbox;
  sandbox.location = sandbox.window.location;
  vm.createContext(sandbox);
  vm.runInContext(process.env.EXTRACTOR_CODE, sandbox);
  return sandbox.window.__PEAKTOME_EXTRACT__({ includeSubtitles: true });
}

(async () => {
  const withSubRes = await runTikTok(true);
  const mediaOnlyRes = await runTikTok(false);
  console.log(JSON.stringify({ withSubRes, mediaOnlyRes }));
})();
"""
    env = os.environ.copy()
    env["EXTRACTOR_CODE"] = extractor_code
    proc = subprocess.run([node, "-e", harness], env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)
    assert proc.returncode == 0, f"Node harness failed: {proc.stderr}"
    out = json.loads(proc.stdout)

    s = out["withSubRes"]
    assert s["platform"] == "tiktok"
    assert s["url"] == "https://www.tiktok.com/@alice/video/7300000000000000001"
    assert s["subtitle_source"] == "tiktok_vtt"
    assert "00:00:01,000 --> 00:00:04,200" in s["subtitles_srt"]
    assert "Hello from TikTok VTT." in s["subtitles_srt"]

    m = out["mediaOnlyRes"]
    assert m["has_subtitles"] is False
    assert m["has_media_url"] is True
    assert m["media_url"] == "https://v16-webapp.tiktok.com/real_video.mp4"
    assert m["media_headers"]["Referer"] == "https://www.tiktok.com/"




def test_youtube_extractor_spa_video_id_mismatch_fetches_latest_tracks():
    """SPA 切换视频后旧 ytInitialPlayerResponse.videoId 与地址栏 v= 不一致时，应走 innertube 获取最新字幕轨。"""
    node = shutil.which("node")
    if not node:
        return

    import os

    extractor_code = (EXT_DIR / "extractor.js").read_text(encoding="utf-8")
    harness = r"""
const vm = require("vm");
const calls = [];
const sandbox = {
  URL, Date, setTimeout, console,
  performance: { getEntriesByType: () => [] },
  document: {
    title: "New Video - YouTube",
    getElementById: () => null,
    querySelector: () => null,
    querySelectorAll: () => [],
    createElement: () => ({ innerHTML: "", value: "" }),
  },
  window: {
    location: {
      href: "https://www.youtube.com/watch?v=NEWVIDEO001",
      hostname: "www.youtube.com",
      origin: "https://www.youtube.com",
    },
    ytInitialPlayerResponse: {
      videoDetails: { videoId: "OLDVIDEO001", title: "Old Video", author: "Old", lengthSeconds: "60" },
      captions: { playerCaptionsTracklistRenderer: { captionTracks: [] } },
    },
  },
  fetch: async (url, opts) => {
    const u = String(url);
    calls.push({ url: u, method: (opts && opts.method) || "GET" });
    if (u.includes("/youtubei/v1/player")) {
      const body = JSON.parse(opts.body);
      if (body.context && body.context.client && body.context.client.clientName === "ANDROID") {
        return {
          ok: true,
          text: async () => JSON.stringify({
            captions: { playerCaptionsTracklistRenderer: { captionTracks: [
              { languageCode: "en", baseUrl: "https://www.youtube.com/api/timedtext?v=NEWVIDEO001&lang=en" },
            ] } },
          }),
        };
      }
    }
    if (u.includes("lang=en")) {
      return { ok: true, text: async () => JSON.stringify({ events: [
        { tStartMs: 1000, dDurationMs: 2000, segs: [{ utf8: "最新字幕内容（SPA 切换后）" }] },
      ] }) };
    }
    return { ok: true, text: async () => "" };
  },
};
sandbox.globalThis = sandbox;
sandbox.location = sandbox.window.location;
vm.createContext(sandbox);
vm.runInContext(process.env.EXTRACTOR_CODE, sandbox);
(async () => {
  const res = await sandbox.window.__PEAKTOME_EXTRACT__({ includeSubtitles: true });
  console.log(JSON.stringify({ res, calls }));
})();
"""
    env = os.environ.copy()
    env["EXTRACTOR_CODE"] = extractor_code
    proc = subprocess.run([node, "-e", harness], env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)
    assert proc.returncode == 0, f"Node harness failed: {proc.stderr}"
    out = json.loads(proc.stdout)
    assert out["res"]["subtitle_source"] == "innertube_mobile"
    assert "最新字幕内容（SPA 切换后）" in out["res"]["subtitles_srt"]
    assert out["res"]["title"] == "New Video"



def test_youtube_audio_stream_range_params_stripped():
    """interceptor.js 捕获 YouTube 音频流时移除 range/rn/rbuf 分片参数，保留签名。"""
    node = shutil.which("node")
    if not node:
        return

    import os

    interceptor_code = (EXT_DIR / "interceptor.js").read_text(encoding="utf-8")
    harness = r"""
const vm = require("vm");
const sandbox = {
  URL, Date, console,
  window: {
    location: { href: "https://www.youtube.com/watch?v=ABC123DEF45", origin: "https://www.youtube.com", hostname: "www.youtube.com" },
    ytInitialPlayerResponse: { videoDetails: { videoId: "ABC123DEF45" } },
    fetch: async () => ({ ok: true, clone: () => ({ text: async () => "" }) }),
  },
};
sandbox.globalThis = sandbox;
sandbox.location = sandbox.window.location;
vm.createContext(sandbox);
vm.runInContext(process.env.INTERCEPTOR_CODE, sandbox);
sandbox.window.fetch("https://rr1---sn-xxx.googlevideo.com/videoplayback?expire=1&id=o-AbC&itag=140&mime=audio%2Fmp4&signature=SIG&range=0-99999&rn=1&rbuf=0&alr=yes&requiressl=yes&ratebypass=yes");
console.log(JSON.stringify(sandbox.window.__PEAKTOME_AUDIO_CACHE__ || {}));
"""
    env = os.environ.copy()
    env["INTERCEPTOR_CODE"] = interceptor_code
    proc = subprocess.run([node, "-e", harness], env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)
    assert proc.returncode == 0, proc.stderr
    cache = json.loads(proc.stdout)
    entry = cache.get("ABC123DEF45") or {}
    url = entry.get("url") or ""
    assert url, "音频流未按 videoId 缓存"
    assert "range=" not in url
    assert "rn=" not in url
    assert "rbuf=" not in url
    assert "alr=" not in url
    assert "ratebypass=" in url
    assert "requiressl=" in url
    assert "signature=SIG" in url  # 签名与鉴权参数保留




def test_youtube_audio_stream_fetch_request_object():
    """fetch(new Request(url)) 也能被拦截并按 videoId 缓存音频流。"""
    node = shutil.which("node")
    if not node:
        return

    import os

    interceptor_code = (EXT_DIR / "interceptor.js").read_text(encoding="utf-8")
    harness = r"""
const vm = require("vm");
const sandbox = {
  URL, Date, console,
  window: {
    location: { href: "https://www.youtube.com/watch?v=REQ12345678", origin: "https://www.youtube.com", hostname: "www.youtube.com" },
    ytInitialPlayerResponse: { videoDetails: { videoId: "REQ12345678" } },
    fetch: async () => ({ ok: true, clone: () => ({ text: async () => "" }) }),
  },
};
sandbox.globalThis = sandbox;
sandbox.location = sandbox.window.location;
vm.createContext(sandbox);
vm.runInContext(process.env.INTERCEPTOR_CODE, sandbox);
sandbox.window.fetch(new Request("https://rr1---sn.googlevideo.com/videoplayback?mime=audio/mp4&signature=REQ&range=0-9&rn=1&rbuf=0"));
console.log(JSON.stringify(sandbox.window.__PEAKTOME_AUDIO_CACHE__ || {}));
"""
    env = os.environ.copy()
    env["INTERCEPTOR_CODE"] = interceptor_code
    proc = subprocess.run([node, "-e", harness], env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)
    assert proc.returncode == 0, proc.stderr
    cache = json.loads(proc.stdout)
    entry = cache.get("REQ12345678") or {}
    url = entry.get("url") or ""
    assert url, "Request 对象投递未按 videoId 缓存"
    assert "signature=REQ" in url
    assert "range=" not in url


def test_youtube_extractor_streamingdata_fallback():
    """无 mime=audio 的 SABR 流时，从 streamingData.adaptiveFormats 兜底音频轨。"""
    node = shutil.which("node")
    if not node:
        return

    import os

    extractor_code = (EXT_DIR / "extractor.js").read_text(encoding="utf-8")
    harness = r"""
const vm = require("vm");
const sandbox = {
  URL, Date, setTimeout, console,
  performance: { getEntriesByType: () => [] },
  document: {
    title: "Fallback Video - YouTube",
    getElementById: () => null,
    querySelector: () => null,
    querySelectorAll: () => [],
    createElement: () => ({ innerHTML: "", value: "" }),
    documentElement: { getAttribute: () => null },
  },
  window: {
    location: { href: "https://www.youtube.com/watch?v=ABC123DEF45", hostname: "www.youtube.com", origin: "https://www.youtube.com" },
    ytInitialPlayerResponse: {
      videoDetails: { videoId: "ABC123DEF45", title: "Fallback Video", author: "A", lengthSeconds: "60" },
      streamingData: { adaptiveFormats: [
        { mimeType: "video/mp4", url: "" },
        { mimeType: "audio/mp4; codecs=mp4a", url: "https://rr1---sn.googlevideo.com/videoplayback?mime=audio/mp4&signature=AUDIO_SIG&range=0-999&rn=1&rbuf=0&alr=yes&requiressl=yes" },
      ] },
    },
  },
  fetch: async () => ({ ok: true, text: async () => "" }),
};
sandbox.globalThis = sandbox;
sandbox.location = sandbox.window.location;
vm.createContext(sandbox);
vm.runInContext(process.env.EXTRACTOR_CODE, sandbox);
(async () => {
  const res = await sandbox.window.__PEAKTOME_EXTRACT__({ includeSubtitles: true });
  console.log(JSON.stringify(res));
})();
"""
    env = os.environ.copy()
    env["EXTRACTOR_CODE"] = extractor_code
    proc = subprocess.run([node, "-e", harness], env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)
    assert proc.returncode == 0, proc.stderr
    res = json.loads(proc.stdout)
    assert res.get("has_media_url") is True
    media_url = res.get("media_url") or ""
    assert "AUDIO_SIG" in media_url
    assert "range=" not in media_url
    assert "rn=" not in media_url
    assert "rbuf=" not in media_url
    assert "alr=" not in media_url



def test_popup_youtube_no_subtitle_no_media_submits_ingest():
    node = shutil.which("node")
    if not node:
        return

    import os

    popup_code = (EXT_DIR / "popup.js").read_text(encoding="utf-8")
    harness = r"""
const vm = require("vm");
const fetchCalls = [];
const els = {};
["health-badge","offline-panel","unsupported-panel","unsupported-reason","video-panel","platform-badge","subtitle-badge","video-title","video-author","send-btn","retry-btn","status-msg"].forEach(id => {
  els[id] = {
    classList: { add(){}, remove(){} },
    textContent: "", disabled: false, className: "",
    _handlers: {},
    addEventListener(ev, fn) { this._handlers[ev] = fn; },
  };
});
const fullData = {
  supported: true, platform: "youtube",
  url: "https://www.youtube.com/watch?v=ABC123DEF45",
  title: "T", author: "A", description: "", publish_time: "", duration: 0,
  has_subtitles: false, subtitles_srt: "", subtitle_source: "", subtitle_error: "该视频无字幕轨",
  has_media_url: false, media_url: "", media_headers: {}, media_error: "未捕获到音频流",
};
const sandbox = {
  URL, Date, setTimeout, clearTimeout, AbortController, console,
  fetch: async (url, opts) => {
    const u = String(url);
    if (u.includes("/api/health")) {
      return { ok: true, json: async () => ({ status: "ok", version: "0.1.0" }) };
    }
    fetchCalls.push({ url: u, body: opts && opts.body ? String(opts.body) : "" });
    return { status: 202, json: async () => ({ has_subtitles: false, has_media_url: false }) };
  },
  document: { getElementById: (id) => els[id] },
  chrome: {
    scripting: { executeScript: async (arg) => (arg.files ? [{}] : [{ result: fullData }]) },
    tabs: { query: async () => [{ id: 1, url: "https://www.youtube.com/watch?v=ABC123DEF45" }] },
  },
};
sandbox.globalThis = sandbox;
vm.createContext(sandbox);
vm.runInContext(process.env.POPUP_CODE, sandbox);
(async () => {
  await new Promise(r => setTimeout(r, 100));
  await els["send-btn"]._handlers.click();
  await new Promise(r => setTimeout(r, 100));
  console.log(JSON.stringify(fetchCalls));
})();
"""
    env = os.environ.copy()
    env["POPUP_CODE"] = popup_code
    proc = subprocess.run([node, "-e", harness], env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)
    assert proc.returncode == 0, proc.stderr
    calls = json.loads(proc.stdout)
    assert len(calls) == 1, f"应提交一次 /api/ingest，实际 {len(calls)}"
    assert "/api/ingest" in calls[0]["url"]
    assert "youtube.com/watch?v=ABC123DEF45" in calls[0]["body"]
    assert "media_url" not in calls[0]["body"]  # 不附带 media_url
