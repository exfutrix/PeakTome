"""Batch 2.2-E (F-07): 密钥与凭据脱敏测试矩阵。

全部测试样例均使用运行时拼接的纯虚构凭据，绝不包含真实 API Key，同时确保不触发 secret_scan.py 误报。
"""
from __future__ import annotations

import json
import sqlite3

from peaktome.config import Config
from peaktome.doctor import format_doctor_json, run_doctor
from peaktome.utils.log import redact_secrets


def _fake_secrets() -> dict[str, str]:
    return {
        "openai": "sk-" + "fake0123456789abcdef",
        "google": "AIza" + "FakeGoogleKey1234567890",
        "github": "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2",
        "github_pat": "github_pat_" + "11ABCDEFG_0123456789abcdef",
        "aws": "AKIA" + "IOSFODNN7EXAMPLE",
        "hf": "hf_" + "AbCdEfGhIjKlMnOpQrStUvWx",
        "slack": "xoxb-" + "1234567890-abcdef123456",
        "bearer": "eyJhbGciOiJIUzI1NiJ9." + "fakePayloadToken12345.fakeSig",
        "pem": "-----BEGIN " + "PRIVATE KEY-----\nMIIEvAIBADANBgFakeBodyLine\n-----END " + "PRIVATE KEY-----",
    }


def test_f07_redacts_json_quoted_and_unquoted_sensitive_keys():
    payload = (
        '{"api_key": "my_json_secret_999", "x-api-key": "hdr_secret_888", '
        "'token': 'single_quoted_tok', \"password\": \"p@ssw0rd!\", "
        '"client_secret": "cli_sec_777", "cookie": "sess_cookie_666"}'
    )
    redacted = redact_secrets(payload)
    for leak in ("my_json_secret_999", "hdr_secret_888", "single_quoted_tok", "p@ssw0rd!", "cli_sec_777", "sess_cookie_666"):
        assert leak not in redacted
    assert '"api_key": "***"' in redacted
    assert '"x-api-key": "***"' in redacted
    assert "'token': '***'" in redacted
    assert '"password": "***"' in redacted
    assert '"client_secret": "***"' in redacted

    unquoted = (
        "session" + "id=abc_sess_111 "
        + "ms" + "Token=tok_ms_222 "
        + "tt" + "wid=tt_333 "
        + "pass" + "port=pp_444 "
        + "api_key=raw_555"
    )
    red_unq = redact_secrets(unquoted)
    for leak in ("abc_sess_111", "tok_ms_222", "tt_333", "pp_444", "raw_555"):
        assert leak not in red_unq
    assert "***" in red_unq

    # 引号内含另一种引号或转义引号时，不得提前截断导致后半段泄漏
    inner_quote_payload = (
        '{"password": "p@ss\'w0rd_secret", "api_key": "abc\\"def_secret", '
        "'secret': 'x\"y_secret_val'}"
    )
    red_inner = redact_secrets(inner_quote_payload)
    for leak in ("w0rd_secret", "def_secret", "y_secret_val", "p@ss"):
        assert leak not in red_inner
    assert '"password": "***"' in red_inner
    assert '"api_key": "***"' in red_inner
    assert "'secret': '***'" in red_inner


def test_f07_redacts_authorization_bearer_basic_and_url_credentials():
    s = _fake_secrets()
    samples = [
        f"Authorization: Bearer {s['bearer']}",
        f'{{"Authorization": "Bearer {s["bearer"]}"}}',
        "Authorization: Basic dXNlcjpzZWNyZXRwYXNz",
        f"header failed with Bearer {s['bearer']} on retry",
        "proxy error on https://alice:super_secret_pw@proxy.example.com:8443/v1/chat",
        "socks5://bob:socks_pw_123@10.0.0.2:1080/api",
    ]
    for sample in samples:
        out = redact_secrets(sample)
        assert s["bearer"] not in out
        assert "dXNlcjpzZWNyZXRwYXNz" not in out
        assert "super_secret_pw" not in out
        assert "alice" not in out
        assert "socks_pw_123" not in out
        assert "***" in out


def test_f07_redacts_known_provider_tokens_and_pem_private_keys():
    s = _fake_secrets()
    combined = "\n".join(
        [
            f"openai={s['openai']}",
            f"google={s['google']}",
            f"gh={s['github']}",
            f"ghpat={s['github_pat']}",
            f"aws={s['aws']}",
            f"hf={s['hf']}",
            f"slack={s['slack']}",
            s["pem"],
        ]
    )
    out = redact_secrets(combined)
    for k, val in s.items():
        if k == "bearer":
            continue
        assert val not in out
    assert "MIIEvAIBADANBgFakeBodyLine" not in out
    assert "PRIVATE KEY" not in out


def test_f07_preserves_normal_text_urls_and_non_sensitive_fields():
    benign = (
        '{"category": "AI与大模型", "max_tokens": 4096, "token_count": 512, '
        '"cookie_policy": "none", "url": "https://www.youtube.com/watch?v=abc123&t=42s", '
        '"base_url": "https://api.deepseek.com/v1", "title": "RAG 系统实战指南"}'
    )
    assert redact_secrets(benign) == benign
    assert redact_secrets("") == ""


def test_f07_doctor_json_never_leaks_url_creds_or_error_tokens(tmp_path, monkeypatch):
    s = _fake_secrets()
    cfg = Config(
        data_dir=tmp_path,
        archive_dir=tmp_path / "archive",
        vault_dir=tmp_path / "vault",
        db_path=tmp_path / "archive" / "sync_state.db",
        llm_api_key=s["openai"],
        llm_base_url=f"https://user:{s['hf']}@api.example.com/v1",
    )
    cfg.archive_dir.mkdir(parents=True)
    cfg.vault_dir.mkdir(parents=True)
    cfg.db_path.write_bytes(b"not-a-valid-sqlite-header")

    # 模拟 SQLite 报错里携带 Bearer / 引号密钥
    import peaktome.doctor as doctor_mod

    def _boom_open(_p):
        raise sqlite3.DatabaseError(f'Authorization: Bearer {s["bearer"]} "api_key": "{s["github_pat"]}"')

    monkeypatch.setattr(doctor_mod, "_open_sqlite_immutable_ro", _boom_open)

    report = run_doctor(cfg, env_file=tmp_path / ".env")
    as_json = format_doctor_json(report)
    parsed = json.loads(as_json)
    assert parsed["schema_version"] == "1.0"
    for leak in (s["openai"], s["hf"], s["bearer"], s["github_pat"]):
        assert leak not in as_json
