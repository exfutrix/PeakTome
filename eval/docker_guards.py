"""Docker / Compose 静态护栏：不依赖本机 Docker daemon。"""
from __future__ import annotations

import re
from pathlib import Path

# 与 .env.example 对齐的关键注入字段（出现在 compose 或 Dockerfile ENV 中即可）
_REQUIRED_ENV_HINTS = (
    "PEAKTOME_API_KEY",
    "PEAKTOME_API_PORT",
    "QDRANT_URL",
    "PEAKTOME_MIN_VECTOR_SCORE",
)

# 仅拦截疑似真实硬编码；允许 ${...} 注入与文档占位 dev-peaktome / changeme
_SECRET_HARDCODE_RE = re.compile(
    r"(?i)(?:api[_-]?key|password|secret|token|bearer)\s*[:=]\s*['\"]?"
    r"(?!\$\{)"
    r"(?!-?dev-peaktome)"
    r"(?!changeme)"
    r"[a-z0-9_\-]{16,}",
)


def validate_deploy_files(root: Path) -> list[str]:
    """校验 Dockerfile + docker-compose.yml；返回问题列表（空=通过）。"""
    issues: list[str] = []
    root = Path(root)
    dockerfile = root / "Dockerfile"
    compose = root / "docker-compose.yml"
    env_example = root / ".env.example"

    if not dockerfile.is_file():
        issues.append("missing Dockerfile")
    if not compose.is_file():
        issues.append("missing docker-compose.yml")
    if not env_example.is_file():
        issues.append("missing .env.example")
        return issues

    env_text = env_example.read_text(encoding="utf-8")
    for key in _REQUIRED_ENV_HINTS:
        if key not in env_text:
            issues.append(f".env.example missing field {key}")

    if dockerfile.is_file():
        df = dockerfile.read_text(encoding="utf-8")
        if "fastapi" not in df.lower() and "uvicorn" not in df.lower() and "api.server" not in df:
            issues.append("Dockerfile should launch PeakTome FastAPI (uvicorn api.server)")
        if _SECRET_HARDCODE_RE.search(df):
            issues.append("Dockerfile appears to hardcode a secret")
        # 允许占位默认值，禁止疑似真实 sk- 密钥
        if re.search(r"sk-[a-zA-Z0-9]{20,}", df):
            issues.append("Dockerfile must not embed sk- API keys")

    if compose.is_file():
        raw = compose.read_text(encoding="utf-8")
        low = raw.lower()
        if "peaktome-api" not in low and "peaktome_api" not in low:
            issues.append("docker-compose.yml must define peaktome-api service")
        if "qdrant" not in low:
            issues.append("docker-compose.yml must define qdrant service")
        if "healthcheck" not in low:
            issues.append("docker-compose.yml should include healthcheck")
        if "volumes:" not in low:
            issues.append("docker-compose.yml should declare persistent volumes")
        if ".env" not in raw and "env_file" not in low:
            issues.append("docker-compose.yml should inject .env (env_file or equivalent)")
        for key in _REQUIRED_ENV_HINTS:
            if key not in raw:
                issues.append(f"docker-compose.yml should reference {key}")
        if _SECRET_HARDCODE_RE.search(raw):
            issues.append("docker-compose.yml appears to hardcode a secret")
        if re.search(r"sk-[a-zA-Z0-9]{20,}", raw):
            issues.append("docker-compose.yml must not embed sk- API keys")
        issues.extend(qdrant_healthcheck_issues(compose))
        # 保留独立 qdrant compose，不强制删除
        legacy = root / "docker-compose.qdrant.yml"
        if not legacy.is_file():
            issues.append("docker-compose.qdrant.yml should remain present (do not delete)")

    return issues


def qdrant_healthcheck_issues(compose_path: Path) -> list[str]:
    """断言 Qdrant healthcheck 为真实探活，禁止 `exit 0` 假通过。"""
    issues: list[str] = []
    path = Path(compose_path)
    if not path.is_file():
        return ["missing docker-compose.yml"]
    raw = path.read_text(encoding="utf-8")
    # 仅切到下一同级 service（缩进恰好两空格的 key），避免被 image:/ports: 截断
    # 使用 [:] 避免源码中出现「字母:\」被 secret_scan 误判为 Windows 绝对路径
    m = re.search(
        r"(?ms)^  qdrant[:]\s*\n(.*?)(?=^  [a-zA-Z0-9_-]+[:]\s*$|\Z)",
        raw,
    )
    block = m.group(0) if m else ""
    if not block:
        # 兼容无缩进变体：全文检索 qdrant 段落后 40 行
        lines = raw.splitlines()
        start = next(
            (i for i, ln in enumerate(lines) if re.match(r"^\s*qdrant[:]\s*$", ln)),
            -1,
        )
        block = "\n".join(lines[start : start + 40]) if start >= 0 else raw
    if "healthcheck" not in block.lower():
        issues.append("qdrant service missing healthcheck")
        return issues
    if re.search(r"(?i)exit\s+0", block):
        issues.append("qdrant healthcheck must not use fake `exit 0`")
    # 须探测端口或 readyz
    if "6333" not in block and "readyz" not in block.lower():
        issues.append("qdrant healthcheck should probe port 6333 or /readyz")
    return issues
