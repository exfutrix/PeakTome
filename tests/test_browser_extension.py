"""Goal 4 子批次 B：Manifest V3 浏览器扩展结构合法性、最小权限与接口契约测试。"""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

from videokb.local_server import DEFAULT_LOCAL_PORT, validate_ingest_request
from videokb.pipeline import normalize_subtitles_to_srt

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

    popup_file = EXT_DIR / manifest["action"]["default_popup"]
    assert popup_file.is_file()
    assert (EXT_DIR / "popup.css").is_file()
    assert (EXT_DIR / "popup.js").is_file()
    assert (EXT_DIR / "extractor.js").is_file()


def test_browser_extension_endpoints_and_ui_copy_contract():
    popup_html = (EXT_DIR / "popup.html").read_text(encoding="utf-8")
    popup_js = (EXT_DIR / "popup.js").read_text(encoding="utf-8")
    extractor_js = (EXT_DIR / "extractor.js").read_text(encoding="utf-8")

    assert "收进 KnowReel" in popup_html
    assert "本地 KnowReel 未运行" in popup_html
    assert f"http://127.0.0.1:{DEFAULT_LOCAL_PORT}" in popup_js
    assert "/api/health" in popup_js
    assert "/api/ingest" in popup_js
    assert "已发送，后台生成笔记中" in popup_js
    assert "字幕提取为空" in popup_js
    assert "已回退本地下载模式" in popup_js
    assert "__KNOWREEL_EXTRACT__" in extractor_js
    assert "ytInitialPlayerResponse" in extractor_js
    assert "/youtubei/v1/get_transcript" in extractor_js
    assert "getTranscriptEndpoint" in extractor_js
    assert "INNERTUBE_API_KEY" in extractor_js
    assert "bilibili.com" in extractor_js


def test_browser_extension_js_syntax_and_srt_payload_contract():
    # 若环境装有 node，顺带执行纯语法检查（--check）
    node = shutil.which("node")
    if node:
        for js_name in ("extractor.js", "popup.js"):
            proc = subprocess.run(
                [node, "--check", str(EXT_DIR / js_name)],
                capture_output=True,
                text=True,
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
  const res = await sandbox.window.__KNOWREEL_EXTRACT__({ includeSubtitles: true });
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
