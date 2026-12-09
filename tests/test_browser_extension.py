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
    assert "__KNOWREEL_EXTRACT__" in extractor_js
    assert "ytInitialPlayerResponse" in extractor_js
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
