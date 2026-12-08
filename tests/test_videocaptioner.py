"""Wave 0-C (F-15 + NEW-P1-02): VideoCaptionerTranscriber 单元测试（全 mock，零外部依赖/调用）。"""
from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from videokb.transcription.videocaptioner import VideoCaptionerTranscriber


def _extract_out_path(cmd: list[str]) -> Path:
    idx = cmd.index("-o")
    return Path(cmd[idx + 1])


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
