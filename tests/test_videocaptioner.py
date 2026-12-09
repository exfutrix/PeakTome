"""Wave 0-C (F-15 + NEW-P1-02): VideoCaptionerTranscriber 单元测试（全 mock，零外部依赖/调用）。"""
from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from peaktome.transcription.videocaptioner import (
    DEFAULT_ASR_ENGINE,
    VideoCaptionerTranscriber,
    resolve_asr_engine_chain,
)


def _extract_out_path(cmd: list[str]) -> Path:
    idx = cmd.index("-o")
    return Path(cmd[idx + 1])


def _extract_engine(cmd: list[str]) -> str:
    idx = cmd.index("--asr")
    return str(cmd[idx + 1])


def test_videocaptioner_valid_srt_and_language_flag(tmp_path, monkeypatch):
    media = tmp_path / "demo.mp4"
    media.write_bytes(b"fake-video")
    out_dir = tmp_path / "out"
    seen_cmds: list[list[str]] = []

    def _fake_run(cmd, **kwargs):
        seen_cmds.append(list(cmd))
        out_path = _extract_out_path(cmd)
        out_path.write_text("1\n00:00:00,000 --> 00:00:03,000\n正常转写正文内容\n", encoding="utf-8")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", _fake_run)
    tr = VideoCaptionerTranscriber(engine="bijian", timeout=120)

    # language="auto" 时不传 --language
    res1 = tr.transcribe(media, language="auto", out_dir=out_dir)
    assert res1 == out_dir / "demo.srt"
    assert res1.is_file()
    assert "--language" not in seen_cmds[0]
    assert "--asr" in seen_cmds[0] and "bijian" in seen_cmds[0]

    # 非 auto 时传递 --language
    res2 = tr.transcribe(media, language="zh", out_dir=out_dir)
    assert res2 == out_dir / "demo.srt"
    assert "--language" in seen_cmds[1] and "zh" in seen_cmds[1]


def test_videocaptioner_rejects_zero_byte_and_timestamps_only_and_preserves_existing(tmp_path, monkeypatch):
    media = tmp_path / "clip.mp4"
    media.write_bytes(b"fake")
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    existing = out_dir / "clip.srt"
    existing.write_text("1\n00:00:00,000 --> 00:00:02,000\n原有有效字幕\n", encoding="utf-8")

    # 1) 0 字节产物 -> 抛出 RuntimeError，且不得覆写已有目标文件、不残留临时目录
    def _zero_byte_run(cmd, **kwargs):
        _extract_out_path(cmd).write_bytes(b"")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", _zero_byte_run)
    tr = VideoCaptionerTranscriber(engine="jianying")
    with pytest.raises(RuntimeError, match="0 字节"):
        tr.transcribe(media, out_dir=out_dir)
    assert "原有有效字幕" in existing.read_text(encoding="utf-8")
    assert [p for p in out_dir.iterdir() if p.name.startswith(".vc_")] == []

    # 2) 纯时间轴无有效正文 -> 拒绝且保留原文件
    def _ts_only_run(cmd, **kwargs):
        _extract_out_path(cmd).write_text("1\n00:00:00,000 --> 00:00:02,000\n   \n2\n00:00:02,000 --> 00:00:04,000\n...\n", encoding="utf-8")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", _ts_only_run)
    with pytest.raises(RuntimeError, match="无效"):
        tr.transcribe(media, out_dir=out_dir)
    assert "原有有效字幕" in existing.read_text(encoding="utf-8")

    # 3) 返回码 0 但未生成产物文件 -> 拒绝
    def _no_file_run(cmd, **kwargs):
        return SimpleNamespace(returncode=0, stdout="", stderr="no output written")

    monkeypatch.setattr(subprocess, "run", _no_file_run)
    with pytest.raises(RuntimeError, match="转写失败"):
        tr.transcribe(media, out_dir=out_dir)


def test_videocaptioner_redacts_secrets_in_stderr_and_propagates_timeout(tmp_path, monkeypatch):
    media = tmp_path / "sec.mp4"
    media.write_bytes(b"fake")
    out_dir = tmp_path / "out"
    fake_secret = "sk-" + "asrSecretLeakTest1234567890"

    def _fail_with_secret(cmd, **kwargs):
        return SimpleNamespace(
            returncode=1,
            stdout="",
            stderr=f"Authorization: Bearer {fake_secret} api_key={fake_secret}",
        )

    monkeypatch.setattr(subprocess, "run", _fail_with_secret)
    tr = VideoCaptionerTranscriber(engine="whisper-api", timeout=30)
    with pytest.raises(RuntimeError) as exc:
        tr.transcribe(media, out_dir=out_dir)
    assert fake_secret not in str(exc.value)
    assert "***" in str(exc.value)

    def _timeout_run(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=30)

    monkeypatch.setattr(subprocess, "run", _timeout_run)
    with pytest.raises(subprocess.TimeoutExpired):
        tr.transcribe(media, out_dir=out_dir)


def test_asr_default_config_is_bijian_and_parses_fallback_env(monkeypatch):
    from peaktome.config import load_config

    monkeypatch.delenv("ASR_ENGINE", raising=False)
    monkeypatch.delenv("ASR_FALLBACK_ENGINES", raising=False)
    cfg_default = load_config(load_dotenv=False)
    assert DEFAULT_ASR_ENGINE == "bijian"
    assert cfg_default.asr_engine == "bijian"
    assert cfg_default.asr_fallback_engines == ()

    monkeypatch.setenv("ASR_ENGINE", " JianYing ")
    monkeypatch.setenv("ASR_FALLBACK_ENGINES", " bijian , jianying , bijian , whisper-api ")
    cfg_custom = load_config(load_dotenv=False)
    assert cfg_custom.asr_engine == "jianying"
    assert cfg_custom.asr_fallback_engines == ("bijian", "jianying", "whisper-api")


def test_resolve_asr_engine_chain_order_and_dedup():
    assert resolve_asr_engine_chain("bijian") == ("bijian", "jianying")
    assert resolve_asr_engine_chain("jianying") == ("jianying", "bijian")
    assert resolve_asr_engine_chain("whisper-cpp") == ("whisper-cpp",)
    assert resolve_asr_engine_chain("whisper-api") == ("whisper-api",)
    assert resolve_asr_engine_chain("jianying", "bijian, jianying, whisper-api, bijian") == (
        "jianying",
        "bijian",
        "whisper-api",
    )
    assert resolve_asr_engine_chain("bijian", "none") == ("bijian",)
    assert resolve_asr_engine_chain("bijian", ("bijian",)) == ("bijian",)


def test_asr_primary_bijian_succeeds_without_fallback(tmp_path, monkeypatch, caplog):
    media = tmp_path / "ok.m4a"
    media.write_bytes(b"fake-audio")
    out_dir = tmp_path / "out"
    called_engines: list[str] = []

    def _ok_run(cmd, **kwargs):
        called_engines.append(_extract_engine(cmd))
        _extract_out_path(cmd).write_text(
            "1\n00:00:00,000 --> 00:00:03,000\n默认 bijian 主引擎一次转写成功。\n",
            encoding="utf-8",
        )
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", _ok_run)
    tr = VideoCaptionerTranscriber()
    assert tr.engine == "bijian"
    assert tr.engines == ("bijian", "jianying")

    with caplog.at_level("WARNING"):
        res = tr.transcribe(media, out_dir=out_dir)

    assert res == out_dir / "ok.srt"
    assert called_engines == ["bijian"]
    assert tr.last_used_engine == "bijian"
    assert "[ASR兜底]" not in caplog.text


def test_asr_jianying_ret_3512_falls_back_to_bijian_with_redacted_log(tmp_path, monkeypatch, caplog):
    media = tmp_path / "douyin.m4a"
    media.write_bytes(b"fake-audio")
    out_dir = tmp_path / "out"
    called_engines: list[str] = []
    fake_secret = "sk-" + "asrFallbackSecret987654321"

    def _run_with_3512_then_bijian(cmd, **kwargs):
        eng = _extract_engine(cmd)
        called_engines.append(eng)
        if eng == "jianying":
            return SimpleNamespace(
                returncode=1,
                stdout="",
                stderr=f"upstream ret: 3512 api_key={fake_secret}",
            )
        _extract_out_path(cmd).write_text(
            "1\n00:00:00,000 --> 00:00:04,000\n切换到 bijian 兜底转写成功。\n",
            encoding="utf-8",
        )
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", _run_with_3512_then_bijian)
    tr = VideoCaptionerTranscriber(engine="jianying")

    with caplog.at_level("WARNING"):
        res = tr.transcribe(media, out_dir=out_dir)

    assert res.is_file()
    assert called_engines == ["jianying", "bijian"]
    assert tr.last_used_engine == "bijian"
    assert "[ASR兜底]" in caplog.text
    assert "jianying" in caplog.text and "bijian" in caplog.text
    assert fake_secret not in caplog.text


def test_asr_empty_shell_subtitle_and_network_error_trigger_fallback(tmp_path, monkeypatch, caplog):
    media = tmp_path / "shell.m4a"
    media.write_bytes(b"fake-audio")
    out_dir = tmp_path / "out"
    called_engines: list[str] = []

    def _shell_then_network_then_ok(cmd, **kwargs):
        eng = _extract_engine(cmd)
        called_engines.append(eng)
        if eng == "jianying":
            _extract_out_path(cmd).write_text(
                "1\n00:00:00,000 --> 00:00:02,000\n   \n2\n00:00:02,000 --> 00:00:04,000\n...\n",
                encoding="utf-8",
            )
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if eng == "bijian":
            raise ConnectionError("network reset by peer")
        _extract_out_path(cmd).write_text(
            "1\n00:00:00,000 --> 00:00:04,000\n第三引擎兜底转写成功。\n",
            encoding="utf-8",
        )
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", _shell_then_network_then_ok)
    tr = VideoCaptionerTranscriber(
        engine="jianying",
        fallback_engines="bijian, whisper-api",
    )

    with caplog.at_level("WARNING"):
        res = tr.transcribe(media, out_dir=out_dir)

    assert res == out_dir / "shell.srt"
    assert called_engines == ["jianying", "bijian", "whisper-api"]
    assert tr.last_used_engine == "whisper-api"
    assert caplog.text.count("[ASR兜底]") == 2


def test_asr_all_engines_fail_raises_aggregated_redacted_error(tmp_path, monkeypatch):
    media = tmp_path / "allfail.m4a"
    media.write_bytes(b"fake-audio")
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    existing = out_dir / "allfail.srt"
    existing.write_text("1\n00:00:00,000 --> 00:00:02,000\n原有有效字幕\n", encoding="utf-8")
    fake_secret = "sk-" + "allFailSecretToken1234567"

    def _always_fail(cmd, **kwargs):
        eng = _extract_engine(cmd)
        if eng == "jianying":
            return SimpleNamespace(returncode=1, stdout="", stderr=f"ret: 3512 Bearer {fake_secret}")
        if eng == "bijian":
            _extract_out_path(cmd).write_bytes(b"")
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return SimpleNamespace(returncode=2, stdout="", stderr="quota exceeded")

    monkeypatch.setattr(subprocess, "run", _always_fail)
    tr = VideoCaptionerTranscriber(engine="jianying", fallback_engines="bijian, whisper-api")
    with pytest.raises(RuntimeError) as exc:
        tr.transcribe(media, out_dir=out_dir)

    msg = str(exc.value)
    assert "jianying -> bijian -> whisper-api" in msg
    assert "jianying:" in msg
    assert "bijian:" in msg
    assert "whisper-api:" in msg
    assert fake_secret not in msg
    assert "原有有效字幕" in existing.read_text(encoding="utf-8")
    assert [p for p in out_dir.iterdir() if p.name.startswith(".vc_")] == []


def test_pipeline_media_url_ingest_wires_asr_fallback_chain(tmp_path, monkeypatch):
    import peaktome.local_server as ls
    import peaktome.pipeline as pl
    from peaktome.config import Config

    cfg = Config(
        data_dir=tmp_path,
        archive_dir=tmp_path / "archive",
        vault_dir=tmp_path / "vault",
        db_path=tmp_path / "archive" / "sync_state.db",
        asr_engine="jianying",
        asr_fallback_engines=("bijian", "jianying"),
    )

    def _fake_download(url, headers, dest):
        dest.write_bytes(b"fake-mp4")
        return dest

    def _fake_ffmpeg(src, dst):
        dst.write_bytes(b"fake-m4a")
        return dst

    monkeypatch.setattr(ls, "validate_media_url", lambda u: (u, ""))
    monkeypatch.setattr(pl, "_download_media_url_to_file", _fake_download)
    monkeypatch.setattr(pl, "_extract_audio_with_ffmpeg", _fake_ffmpeg)

    called_engines: list[str] = []

    def _fake_vc_run(cmd, **kwargs):
        eng = _extract_engine(cmd)
        called_engines.append(eng)
        if eng == "jianying":
            return SimpleNamespace(returncode=1, stdout="", stderr="ret: 3512")
        _extract_out_path(cmd).write_text(
            "1\n00:00:01,000 --> 00:00:05,000\n这是一段用于验证管道 ASR 兜底切到 bijian 的完整中文转写正文，内容清晰完整。\n",
            encoding="utf-8",
        )
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", _fake_vc_run)

    class _MockProvider:
        name = "mock"

        def structured_json(self, messages, *, temperature=0.2):
            return {
                "category": "AI与大模型",
                "tags": ["PeakTome"],
                "one_line_takeaway": "ASR 自动兜底生成测试笔记",
                "core_points": ["默认切至 bijian", "jianying ret 3512 自动兜底"],
                "actionable_steps_or_code": "配置 ASR_FALLBACK_ENGINES",
                "structured_notes": "正文 [00:01]",
                "further_study": ["是否需要扩展更多引擎？"],
            }

        def chat(self, messages, *, temperature=0.2, response_format=None, model=None):
            return "# MOC"

    res = pl.run_ingest_payload(
        cfg,
        {
            "url": "https://www.douyin.com/video/7456789012345678901",
            "title": "ASR 兜底验证视频",
            "media_url": "https://cdn.example.test/stream.mp4",
        },
        provider=_MockProvider(),
    )
    assert called_engines == ["jianying", "bijian"]
    assert res["transcribed"] == 1
    assert res["notes"] == 1
