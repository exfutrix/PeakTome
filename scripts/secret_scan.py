"""发布前敏感信息扫描：API Key / Cookie / Token / 私钥 / 本地绝对路径。

只扫描会被提交的文件（尊重 .gitignore，包括 ! 例外规则），且绝不输出命中凭据原文。
用法：
    python scripts/secret_scan.py           # 命中即退出码 1
"""
from __future__ import annotations

import fnmatch
import re
import sys
from pathlib import Path

_PATTERNS: dict[str, re.Pattern[str]] = {
    "API Key (sk-)": re.compile(r"sk-[A-Za-z0-9_-]{16,}"),
    "Google Key": re.compile(r"AIza[0-9A-Za-z_-]{20,}"),
    "GitHub Token": re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}"),
    "GitHub Fine-Grained PAT": re.compile(r"github_pat_[A-Za-z0-9_]{20,}"),
    "AWS Key": re.compile(r"AKIA[0-9A-Z]{16}"),
    "HuggingFace Token": re.compile(r"hf_[A-Za-z0-9]{20,}"),
    "Slack Token": re.compile(r"xox[baprs]-[0-9A-Za-z-]{10,}"),
    "Private Key PEM": re.compile(
        r"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY(?: BLOCK)?-----"
    ),
    "Bearer Token": re.compile(
        r"(?i)authorization\s*[:=]\s*bearer\s+[A-Za-z0-9._~+/-]{20,}=*"
    ),
    "Cookie/Token": re.compile(
        r"(?i)(cookie|sessionid|session_id|msToken|ttwid|passport)\s*[:=]\s*[^\s\"'&]+"
    ),
}

_SKIP_DIRS = {
    ".git",
    ".venv",
    "tools",
    "ObsidianVault",
    "archive",
    "analysis_cache",
    "__pycache__",
    "node_modules",
    ".pytest_cache",
}


def _load_ignore_patterns(root: Path) -> list[str]:
    gi = root / ".gitignore"
    if not gi.exists():
        return []
    return [
        line.strip()
        for line in gi.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]


def _match_ignore_rule(rel: Path, rule: str) -> bool:
    p = rule.rstrip("/")
    if not p:
        return False
    if "/" not in p:
        # 无斜杠模式：匹配任意一层路径组件（文件或目录）
        return any(fnmatch.fnmatch(part, p) for part in rel.parts)
    s = rel.as_posix()
    # 含斜杠模式：匹配相对路径或目录前缀
    return fnmatch.fnmatch(s, p) or s.startswith(p + "/")


def _is_ignored(rel: Path, patterns: list[str]) -> bool:
    ignored = False
    for pat in patterns:
        neg = pat.startswith("!")
        rule = pat[1:] if neg else pat
        if _match_ignore_rule(rel, rule):
            ignored = not neg
    return ignored


def scan_text(text: str) -> list[str]:
    hits: list[str] = []
    for name, pat in _PATTERNS.items():
        if pat.search(text):
            hits.append(name)
    if re.search(r"[A-Za-z]:\\", text) or re.search(r"/home/[A-Za-z0-9_-]+/", text):
        hits.append("本地绝对路径")
    return hits


def scan_directory(root: Path) -> list[tuple[Path, list[str]]]:
    """扫描目录中未被 .gitignore 忽略的文件，返回 [(相对路径, 命中规则名列表)]。"""
    patterns = _load_ignore_patterns(root)
    results: list[tuple[Path, list[str]]] = []
    for p in sorted(root.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(root)
        if any(part in _SKIP_DIRS for part in rel.parts):
            continue
        if _is_ignored(rel, patterns):
            continue
        try:
            hits = scan_text(p.read_text(encoding="utf-8", errors="ignore"))
        except Exception:
            continue
        if hits:
            results.append((rel, hits))
    return results


def main() -> int:
    root = Path(__file__).resolve().parent.parent
    findings = scan_directory(root)
    for rel, hits in findings:
        print(f"[!] {rel}: {', '.join(hits)}")
    if findings:
        print(f"\n共 {len(findings)} 个文件命中疑似敏感信息，请处理后再发布。")
        return 1
    print("OK: 未发现敏感信息。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
