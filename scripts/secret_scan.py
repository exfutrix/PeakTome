"""发布前敏感信息扫描：API Key / Cookie / Token / 本地绝对路径 / 个人标识。

只扫描会被提交的文件（尊重 .gitignore）。
用法：
    python scripts/secret_scan.py           # 命中即退出码 1
"""
from __future__ import annotations

import fnmatch
import re
import sys
from pathlib import Path

_PATTERNS: dict[str, re.Pattern] = {
    "API Key (sk-)": re.compile(r"sk-[A-Za-z0-9_-]{16,}"),
    "Google Key": re.compile(r"AIza[0-9A-Za-z_-]{20,}"),
    "GitHub Token": re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}"),
    "AWS Key": re.compile(r"AKIA[0-9A-Z]{16}"),
    "Cookie/Token": re.compile(r"(?i)(cookie|sessionid|session_id|msToken|ttwid|passport)\s*[:=]\s*[^\s\"'&]+"),
}

_SKIP_DIRS = {".git", ".venv", "tools", "ObsidianVault", "archive", "__pycache__", "node_modules", ".pytest_cache"}


def _load_ignore_patterns(root: Path) -> list[str]:
    gi = root / ".gitignore"
    if not gi.exists():
        return []
    return [line.strip().rstrip("/") for line in gi.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.startswith("#")]


def _is_ignored(rel: Path, patterns: list[str]) -> bool:
    s = rel.as_posix()
    for pat in patterns:
        p = pat.rstrip("/")
        if not p:
            continue
        if "/" not in p:
            # 无斜杠模式：匹配任意一层路径组件（文件或目录）
            if any(fnmatch.fnmatch(part, p) for part in rel.parts):
                return True
            continue
        # 含斜杠模式：匹配相对路径或目录前缀
        if fnmatch.fnmatch(s, p) or s.startswith(p + "/"):
            return True
    return False


def scan_text(text: str) -> list[str]:
    hits = []
    for name, pat in _PATTERNS.items():
        if pat.search(text):
            hits.append(name)
    if re.search(r"[A-Za-z]:\\", text) or re.search(r"/home/[A-Za-z0-9_-]+/", text):
        hits.append("本地绝对路径")
    return hits


def main() -> int:
    root = Path(__file__).resolve().parent.parent
    patterns = _load_ignore_patterns(root)
    found = 0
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
            found += 1
            print(f"[!] {rel}: {', '.join(hits)}")
    if found:
        print(f"\n共 {found} 个文件命中疑似敏感信息，请处理后再发布。")
        return 1
    print("OK: 未发现敏感信息。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
