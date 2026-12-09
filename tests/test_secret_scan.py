"""scripts/secret_scan.py 单元测试（使用纯合成样例，不触碰真实凭据）。"""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest


def _load_secret_scan():
    script_path = Path(__file__).resolve().parent.parent / "scripts" / "secret_scan.py"
    spec = importlib.util.spec_from_file_location("secret_scan_module", script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


scanner = _load_secret_scan()


def test_detects_github_fine_grained_pat():
    fake_pat = "github_pat_" + "11AAAAAAA0123456789abc" + "_" + "Z" * 40
    hits = scanner.scan_text(f"token = {fake_pat}\n")
    assert "GitHub Fine-Grained PAT" in hits


def test_detects_classic_github_token():
    fake_ghp = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1L2"
    hits = scanner.scan_text(f"GH_TOKEN={fake_ghp}")
    assert "GitHub Token" in hits


@pytest.mark.parametrize(
    "header",
    [
        "-----BEGIN " + "PRIVATE KEY-----",
        "-----BEGIN " + "ENCRYPTED PRIVATE KEY-----",
        "-----BEGIN " + "RSA PRIVATE KEY-----",
        "-----BEGIN " + "EC PRIVATE KEY-----",
        "-----BEGIN " + "DSA PRIVATE KEY-----",
        "-----BEGIN " + "OPENSSH PRIVATE KEY-----",
        "-----BEGIN " + "PGP PRIVATE KEY BLOCK-----",
    ],
)
def test_detects_pem_private_key_headers(header: str):
    hits = scanner.scan_text(f"{header}\nMIIEvAIBADANBgkqhkiG9w0BAQEF...\n")
    assert "Private Key PEM" in hits


def test_detects_additional_credential_patterns():
    fake_sk = "sk-" + "proj-AbCdEf1234567890XyZ"
    fake_hf = "hf_" + "AbCdEfGhIjKlMnOpQrStUvWx"
    fake_slack = "xoxb-" + "1234567890-abcdef123456"
    fake_bearer = "Authorization: Bearer " + "eyJhbGciOiJIUzI1NiJ9.payload.sig"
    fake_aws = "AKIA" + "0123456789ABCDEF"

    assert "API Key (sk-)" in scanner.scan_text(fake_sk)
    assert "HuggingFace Token" in scanner.scan_text(fake_hf)
    assert "Slack Token" in scanner.scan_text(fake_slack)
    assert "Bearer Token" in scanner.scan_text(fake_bearer)
    assert "AWS Key" in scanner.scan_text(fake_aws)


def test_normal_docs_and_placeholders_do_not_false_positive():
    doc_samples = [
        "LLM_API_KEY=sk-在此填写你的密钥",
        "常见前缀包括 `sk-...`、`AIza...`、`ghp_` 与 `github_pat_`。",
        "不要提交 PEM 私钥（如 RSA / EC / OPENSSH PRIVATE KEY）。",
        "Authorization: Bearer <your-token>",
        "-----BEGIN CERTIFICATE-----\nMIIB...\n-----END CERTIFICATE-----",
        "-----BEGIN PUBLIC KEY-----\nMIIB...\n-----END PUBLIC KEY-----",
        "Windows: %LOCALAPPDATA%/peaktome | Linux: ~/.local/share/peaktome",
        "cookie 字段请保存在密码管理器，不要提交到仓库。",
    ]
    for sample in doc_samples:
        assert scanner.scan_text(sample) == [], f"文档示例不应误报: {sample!r}"


def test_gitignore_negation_scans_env_example_and_skips_env(tmp_path):
    (tmp_path / ".gitignore").write_text(
        ".env\n.env.*\n!.env.example\n*.db-wal\ncookies.txt\n",
        encoding="utf-8",
    )
    fake_pat = "github_pat_" + "99BBBBBBB0123456789xyz" + "_" + "Y" * 32
    # 被忽略的 .env 与 cookies.txt 不触发扫描
    (tmp_path / ".env").write_text(f"TOKEN={fake_pat}\n", encoding="utf-8")
    (tmp_path / "cookies.txt").write_text("session" + "id=abc123\n", encoding="utf-8")
    # !.env.example 会被扫描：若混入真实格式密钥则命中
    (tmp_path / ".env.example").write_text(f"TOKEN={fake_pat}\n", encoding="utf-8")

    findings = scanner.scan_directory(tmp_path)
    rels = [rel.as_posix() for rel, _ in findings]
    assert rels == [".env.example"]
    assert "GitHub Fine-Grained PAT" in findings[0][1]
    # 确认输出结果不泄漏敏感原文
    for _, hit_names in findings:
        for name in hit_names:
            assert fake_pat not in name
