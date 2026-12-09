"""PeakTome 只读诊断工具（peaktome doctor）。

严格只读安全边界：
- 绝不创建、修改或删除任何文件、目录、数据库、锁文件、WAL/SHM 或 Restore Journal。
- 绝不执行数据库迁移、备份、恢复、清理、下载、ASR 或 LLM API 调用。
- 绝不扫描或读取 Obsidian Vault 内的笔记文件内容，仅检查 Vault 路径、可读性与基础目录结构。
- 绝不输出任何 API Key、Cookie、Token、密码或其部分内容/长度。
- 退出码约定：
  - 0：PASS 或 WARN（无阻断性失败，系统可用或仅含非阻断警告）
  - 1：FAIL（存在明确阻断性问题）
  - 2：UNKNOWN（无 FAIL，但存在因安全或环境限制无法可靠判断的检查项）
"""
from __future__ import annotations

import importlib.util
import json
import os
import platform
import sqlite3
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

import peaktome.providers  # noqa: F401 - 确保内置 Provider 已注册
from peaktome import __version__ as PEAKTOME_VERSION
from peaktome.config import Config
from peaktome.providers.base import _PROVIDERS as REGISTERED_PROVIDERS
from peaktome.storage.backup import restore_journal_path
from peaktome.storage.db import (
    REQUIRED_ITEMS_COLUMNS,
    SUPPORTED_USER_VERSION,
    is_audio_only_path,
)
from peaktome.utils.log import redact_secrets
from peaktome.utils.paths import is_windows_reserved_name

CheckStatus = Literal["PASS", "WARN", "INFO", "FAIL", "UNKNOWN"]
DOCTOR_SCHEMA_VERSION = "1.0"
MIN_PYTHON_VERSION = (3, 11)
REQUIRED_DEPENDENCIES: tuple[tuple[str, str], ...] = (
    ("openai", "openai"),
    ("yaml", "PyYAML"),
    ("json_repair", "json-repair"),
)


@dataclass(frozen=True)
class DoctorCheck:
    """单项只读诊断结果。"""

    id: str
    category: str
    name: str
    status: CheckStatus
    message: str
    suggestion: str = ""

    def to_dict(self) -> dict[str, str]:
        return {
            "id": self.id,
            "category": self.category,
            "name": self.name,
            "status": self.status,
            "message": self.message,
            "suggestion": self.suggestion,
        }


@dataclass(frozen=True)
class DoctorReport:
    """完整只读诊断报告。"""

    peaktome_version: str
    checks: tuple[DoctorCheck, ...]
    schema_version: str = DOCTOR_SCHEMA_VERSION

    @property
    def total_count(self) -> int:
        return len(self.checks)

    @property
    def pass_count(self) -> int:
        return sum(1 for c in self.checks if c.status == "PASS")

    @property
    def warn_count(self) -> int:
        return sum(1 for c in self.checks if c.status == "WARN")

    @property
    def info_count(self) -> int:
        return sum(1 for c in self.checks if c.status == "INFO")

    @property
    def fail_count(self) -> int:
        return sum(1 for c in self.checks if c.status == "FAIL")

    @property
    def unknown_count(self) -> int:
        return sum(1 for c in self.checks if c.status == "UNKNOWN")

    @property
    def overall_status(self) -> CheckStatus:
        if self.fail_count > 0:
            return "FAIL"
        if self.unknown_count > 0:
            return "UNKNOWN"
        if self.warn_count > 0:
            return "WARN"
        return "PASS"

    @property
    def exit_code(self) -> int:
        status = self.overall_status
        if status == "FAIL":
            return 1
        if status == "UNKNOWN":
            return 2
        return 0

    @property
    def next_steps(self) -> tuple[str, ...]:
        steps: list[str] = []
        seen: set[str] = set()
        # 按严重程度优先排序：FAIL -> UNKNOWN -> WARN
        for target_status in ("FAIL", "UNKNOWN", "WARN"):
            for c in self.checks:
                if c.status == target_status and c.suggestion and c.suggestion not in seen:
                    seen.add(c.suggestion)
                    steps.append(c.suggestion)
        if not steps:
            steps.append("所有检查均已通过，可正常运行 peaktome 命令。")
        return tuple(steps)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "peaktome_version": self.peaktome_version,
            "overall_status": self.overall_status,
            "exit_code": self.exit_code,
            "summary": {
                "total": self.total_count,
                "pass": self.pass_count,
                "warn": self.warn_count,
                "info": self.info_count,
                "fail": self.fail_count,
                "unknown": self.unknown_count,
            },
            "checks": [c.to_dict() for c in self.checks],
            "next_steps": list(self.next_steps),
        }


def _safe_url_display(raw_url: str) -> tuple[bool, str]:
    """校验 URL 合法性并剥离任何 userinfo/query/fragment，防止意外泄露凭据。"""
    u = (raw_url or "").strip()
    if not u:
        return False, ""
    parsed = urlsplit(u)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False, ""
    host = parsed.hostname
    if parsed.port is not None:
        host = f"{host}:{parsed.port}"
    return True, f"{parsed.scheme}://{host}"


def _has_parent_traversal(p: Path) -> bool:
    return ".." in p.parts


def _has_reserved_path_component(p: Path) -> bool:
    for part in p.parts:
        # 跳过驱动器根目录或 POSIX 根路径
        if not part or part in ("/", "\\") or part.endswith(":\\") or part.endswith(":/") or part.endswith(":"):
            continue
        if is_windows_reserved_name(part):
            return True
    return False


def _is_within_dir(candidate: Path, root: Path) -> bool:
    try:
        return candidate.resolve(strict=False).is_relative_to(root.resolve(strict=False))
    except (OSError, ValueError):
        return False


def _can_scan_dir(path: Path) -> bool:
    """只读测试目录是否可打开枚举（绝不读取其中任何文件内容，绝不创建任何文件）。"""
    if not os.access(path, os.R_OK):
        return False
    try:
        with os.scandir(path):
            return True
    except OSError:
        return False


def _open_sqlite_immutable_ro(db_path: Path) -> sqlite3.Connection:
    """以绝对只读不可变 URI 模式连接 SQLite，绝不创建 -wal / -shm 或修改任何字节。"""
    uri = db_path.resolve().as_uri() + "?mode=ro&immutable=1"
    conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    return conn


def _check_environment() -> list[DoctorCheck]:
    checks: list[DoctorCheck] = []

    # 1. Python 版本
    py_ver = sys.version_info
    py_ver_str = f"{py_ver.major}.{py_ver.minor}.{py_ver.micro}"
    if (py_ver.major, py_ver.minor) >= MIN_PYTHON_VERSION:
        checks.append(
            DoctorCheck(
                id="env.python_version",
                category="environment",
                name="Python 版本",
                status="PASS",
                message=f"Python {py_ver_str}（满足 >= {MIN_PYTHON_VERSION[0]}.{MIN_PYTHON_VERSION[1]} 要求）",
            )
        )
    else:
        checks.append(
            DoctorCheck(
                id="env.python_version",
                category="environment",
                name="Python 版本",
                status="FAIL",
                message=f"Python {py_ver_str} 低于最低要求 >= {MIN_PYTHON_VERSION[0]}.{MIN_PYTHON_VERSION[1]}",
                suggestion="请升级至 Python 3.11 或更高版本后重新安装依赖。",
            )
        )

    # 2. PeakTome（peaktome）版本
    checks.append(
        DoctorCheck(
            id="env.peaktome_version",
            category="environment",
            name="PeakTome 版本",
            status="PASS",
            message=f"peaktome {PEAKTOME_VERSION}（SQLite 运行时 {sqlite3.sqlite_version}）",
        )
    )

    # 3. 必需依赖
    missing_deps: list[str] = []
    present_deps: list[str] = []
    for mod_name, pkg_name in REQUIRED_DEPENDENCIES:
        if importlib.util.find_spec(mod_name) is None:
            missing_deps.append(pkg_name)
        else:
            present_deps.append(pkg_name)
    if not missing_deps:
        checks.append(
            DoctorCheck(
                id="env.required_dependencies",
                category="environment",
                name="必需依赖",
                status="PASS",
                message=f"必需依赖均可用：{', '.join(present_deps)}",
            )
        )
    else:
        checks.append(
            DoctorCheck(
                id="env.required_dependencies",
                category="environment",
                name="必需依赖",
                status="FAIL",
                message=f"缺少必需依赖：{', '.join(missing_deps)}",
                suggestion="请执行 `pip install -e .` 安装项目必需依赖。",
            )
        )

    # 4. 操作系统与平台兼容性提示
    sys_name = platform.system() or os.name
    sys_rel = platform.release()
    if sys_name == "Windows":
        checks.append(
            DoctorCheck(
                id="env.platform_compatibility",
                category="environment",
                name="操作系统与平台兼容性",
                status="PASS",
                message=f"Windows {sys_rel}（已启用 Windows 保留设备名防护与 LockFileEx 维护锁；NTFS 不支持目录句柄 fsync）",
            )
        )
    elif sys_name in ("Linux", "Darwin"):
        checks.append(
            DoctorCheck(
                id="env.platform_compatibility",
                category="environment",
                name="操作系统与平台兼容性",
                status="PASS",
                message=f"{sys_name} {sys_rel}（POSIX 平台，支持 flock 维护锁与父目录 fsync）",
            )
        )
    else:
        checks.append(
            DoctorCheck(
                id="env.platform_compatibility",
                category="environment",
                name="操作系统与平台兼容性",
                status="WARN",
                message=f"未验证的操作系统平台：{sys_name} {sys_rel}",
                suggestion="建议在 Windows 10/11、Linux 或 macOS 上运行 PeakTome。",
            )
        )

    return checks


def _check_config(cfg: Config, env_file: Path | None) -> list[DoctorCheck]:
    checks: list[DoctorCheck] = []

    # 5. 配置文件是否存在（绝不读取或输出 .env 内容）
    if env_file is None:
        checks.append(
            DoctorCheck(
                id="config.env_file",
                category="config",
                name="配置文件 (.env)",
                status="WARN",
                message="未指定 .env 文件路径，仅依赖当前环境变量",
                suggestion="建议基于 .env.example 创建 .env 以便管理本地配置。",
            )
        )
    elif env_file.is_symlink():
        checks.append(
            DoctorCheck(
                id="config.env_file",
                category="config",
                name="配置文件 (.env)",
                status="WARN",
                message=f"配置文件为符号链接：{env_file}",
                suggestion="建议将 .env 保持为本地常规文件并确保不被提交到 Git。",
            )
        )
    elif not env_file.exists():
        checks.append(
            DoctorCheck(
                id="config.env_file",
                category="config",
                name="配置文件 (.env)",
                status="WARN",
                message=f"未找到配置文件：{env_file}（当前将回退至环境变量与默认值）",
                suggestion="可复制 .env.example 为 .env 并填写必要配置项。",
            )
        )
    elif not env_file.is_file():
        checks.append(
            DoctorCheck(
                id="config.env_file",
                category="config",
                name="配置文件 (.env)",
                status="FAIL",
                message=f"配置路径不是常规文件：{env_file}",
                suggestion="请检查 .env 路径，确保其为普通文本文件而非目录。",
            )
        )
    elif not os.access(env_file, os.R_OK):
        checks.append(
            DoctorCheck(
                id="config.env_file",
                category="config",
                name="配置文件 (.env)",
                status="FAIL",
                message=f"配置文件不可读：{env_file}",
                suggestion="请检查 .env 文件读取权限。",
            )
        )
    else:
        try:
            env_file.read_bytes().decode("utf-8")
        except UnicodeDecodeError:
            checks.append(
                DoctorCheck(
                    id="config.env_file",
                    category="config",
                    name="配置文件 (.env)",
                    status="FAIL",
                    message=f"配置文件编码无效（非 UTF-8）：{env_file}",
                    suggestion="请以 UTF-8 编码重新保存 .env 文件（PeakTome 只读诊断，不会自动修改 .env）。",
                )
            )
        except OSError:
            checks.append(
                DoctorCheck(
                    id="config.env_file",
                    category="config",
                    name="配置文件 (.env)",
                    status="FAIL",
                    message=f"配置文件无法读取：{env_file}",
                    suggestion="请检查 .env 文件读取权限或文件占用状态。",
                )
            )
        else:
            checks.append(
                DoctorCheck(
                    id="config.env_file",
                    category="config",
                    name="配置文件 (.env)",
                    status="PASS",
                    message=f"配置文件存在且可读（UTF-8 有效）：{env_file}",
                )
            )

    # 6. 必需配置项（严禁输出任何秘密值、片段或长度）
    key_configured = bool((cfg.llm_api_key or "").strip())
    provider_name = (cfg.ai_provider or "").strip()
    model_name = (cfg.llm_model or "").strip()
    moc_model_name = (cfg.moc_llm_model or "").strip()
    url_ok, safe_url = _safe_url_display(cfg.llm_base_url)

    status_items = [
        f"LLM_API_KEY: {'configured' if key_configured else 'missing'}",
        f"AI_PROVIDER: {provider_name or 'missing'}",
        f"LLM_MODEL: {model_name or 'missing'}",
        f"MOC_LLM_MODEL: {moc_model_name or 'missing'}",
        f"LLM_BASE_URL: {safe_url if url_ok else 'invalid'}",
    ]
    missing_fields: list[str] = []
    if not key_configured:
        missing_fields.append("LLM_API_KEY")
    if not provider_name:
        missing_fields.append("AI_PROVIDER")
    if not model_name:
        missing_fields.append("LLM_MODEL")
    if not url_ok:
        missing_fields.append("LLM_BASE_URL")

    if not missing_fields:
        checks.append(
            DoctorCheck(
                id="config.required_settings",
                category="config",
                name="必需配置项",
                status="PASS",
                message="; ".join(status_items),
            )
        )
    else:
        checks.append(
            DoctorCheck(
                id="config.required_settings",
                category="config",
                name="必需配置项",
                status="FAIL",
                message=f"缺失或非法配置项 ({', '.join(missing_fields)}) | {'; '.join(status_items)}",
                suggestion=f"请在 .env 或环境变量中补齐/修正：{', '.join(missing_fields)}。",
            )
        )

    # 7. Provider 可用条件（纯静态注册与配置检查，绝不发起任何外部请求）
    if not provider_name or provider_name not in REGISTERED_PROVIDERS:
        known = ", ".join(sorted(REGISTERED_PROVIDERS)) or "无"
        checks.append(
            DoctorCheck(
                id="config.provider_readiness",
                category="config",
                name="Provider 基本可用条件",
                status="FAIL",
                message=f"AI_PROVIDER={provider_name!r} 未注册（已注册：{known}）",
                suggestion=f"请将 AI_PROVIDER 设为已注册值之一（如 {known}）。",
            )
        )
    elif not url_ok or not model_name:
        checks.append(
            DoctorCheck(
                id="config.provider_readiness",
                category="config",
                name="Provider 基本可用条件",
                status="FAIL",
                message=f"Provider {provider_name} 已注册，但 LLM_BASE_URL 或 LLM_MODEL 配置无效",
                suggestion="请检查 LLM_BASE_URL（需为 http/https 地址）与 LLM_MODEL 配置。",
            )
        )
    elif not key_configured:
        checks.append(
            DoctorCheck(
                id="config.provider_readiness",
                category="config",
                name="Provider 基本可用条件",
                status="WARN",
                message=f"Provider {provider_name} 已注册且端点格式有效（{safe_url}），但 LLM_API_KEY: missing",
                suggestion="请在 .env 中配置 LLM_API_KEY 后再执行 AI 笔记或 MOC 生成。",
            )
        )
    else:
        checks.append(
            DoctorCheck(
                id="config.provider_readiness",
                category="config",
                name="Provider 基本可用条件",
                status="PASS",
                message=f"Provider {provider_name} 已注册，端点 {safe_url}，模型 {model_name}，LLM_API_KEY: configured（未发起网络调用）",
            )
        )

    # 8. 可选 yt-dlp Cookie 配置（严格只读，绝不读取或输出 Cookie 内容与敏感路径）
    cookie_browser = (cfg.ytdlp_cookies_from_browser or "").strip()
    cookie_file = (cfg.ytdlp_cookiefile or "").strip()
    if not cookie_browser and not cookie_file:
        checks.append(
            DoctorCheck(
                id="config.ytdlp_cookies",
                category="config",
                name="yt-dlp 可选 Cookie 配置",
                status="PASS",
                message="未启用 yt-dlp Cookie（默认关闭，不自动读取浏览器资料）",
            )
        )
    elif cookie_browser and cookie_file:
        checks.append(
            DoctorCheck(
                id="config.ytdlp_cookies",
                category="config",
                name="yt-dlp 可选 Cookie 配置",
                status="FAIL",
                message="同时配置了 YTDLP_COOKIES_FROM_BROWSER 与 YTDLP_COOKIEFILE（冲突）",
                suggestion="两者互斥，请在 .env 或环境变量中仅保留其一。",
            )
        )
    elif cookie_browser:
        from peaktome.media.ytdlp import parse_cookies_from_browser

        try:
            parsed_browser = parse_cookies_from_browser(cookie_browser)
        except ValueError as e:
            checks.append(
                DoctorCheck(
                    id="config.ytdlp_cookies",
                    category="config",
                    name="yt-dlp 可选 Cookie 配置",
                    status="FAIL",
                    message=f"浏览器 Cookie 配置无效：{e}",
                    suggestion="请将 YTDLP_COOKIES_FROM_BROWSER 设为支持的浏览器名（如 chrome / edge / firefox）。",
                )
            )
        else:
            checks.append(
                DoctorCheck(
                    id="config.ytdlp_cookies",
                    category="config",
                    name="yt-dlp 可选 Cookie 配置",
                    status="PASS",
                    message=f"已启用浏览器 Cookie（类型：{parsed_browser[0]}；只读检查，未读取浏览器资料）",
                )
            )
    else:
        cpath = Path(cookie_file).expanduser()
        if not cpath.exists():
            checks.append(
                DoctorCheck(
                    id="config.ytdlp_cookies",
                    category="config",
                    name="yt-dlp 可选 Cookie 配置",
                    status="FAIL",
                    message="已配置 YTDLP_COOKIEFILE，但目标文件不存在",
                    suggestion="请检查 YTDLP_COOKIEFILE 路径是否指向有效的 Netscape Cookie 文件。",
                )
            )
        elif not cpath.is_file():
            checks.append(
                DoctorCheck(
                    id="config.ytdlp_cookies",
                    category="config",
                    name="yt-dlp 可选 Cookie 配置",
                    status="FAIL",
                    message="已配置 YTDLP_COOKIEFILE，但目标路径不是常规文件",
                    suggestion="请确保 YTDLP_COOKIEFILE 指向常规文本文件而非目录。",
                )
            )
        elif not os.access(cpath, os.R_OK):
            checks.append(
                DoctorCheck(
                    id="config.ytdlp_cookies",
                    category="config",
                    name="yt-dlp 可选 Cookie 配置",
                    status="FAIL",
                    message="已配置 YTDLP_COOKIEFILE，但目标文件不可读",
                    suggestion="请检查 Cookie 文件的读取权限。",
                )
            )
        else:
            checks.append(
                DoctorCheck(
                    id="config.ytdlp_cookies",
                    category="config",
                    name="yt-dlp 可选 Cookie 配置",
                    status="PASS",
                    message="已启用 Cookie 文件（文件存在且可读；只读检查，未读取或输出文件内容）",
                )
            )

    # 9. 路径配置合法性
    configured_paths = {
        "PEAKTOME_DATA_DIR": cfg.data_dir,
        "PEAKTOME_ARCHIVE_DIR": cfg.archive_dir,
        "PEAKTOME_VAULT_DIR": cfg.vault_dir,
        "PEAKTOME_DB_PATH": cfg.db_path,
    }
    bad_paths: list[str] = []
    for label, p in configured_paths.items():
        s = str(p)
        if not s.strip() or "\x00" in s:
            bad_paths.append(f"{label}（空路径或含非法空字符）")
        elif _has_reserved_path_component(p):
            bad_paths.append(f"{label}（含 Windows 保留设备名）")
    if not bad_paths:
        checks.append(
            DoctorCheck(
                id="config.path_validity",
                category="config",
                name="路径配置合法性",
                status="PASS",
                message="数据目录、归档目录、Obsidian Vault 与数据库路径格式均合法",
            )
        )
    else:
        checks.append(
            DoctorCheck(
                id="config.path_validity",
                category="config",
                name="路径配置合法性",
                status="FAIL",
                message=f"路径配置异常：{'; '.join(bad_paths)}",
                suggestion="请修正非法路径配置，避免空路径、空字符或 Windows 保留设备名。",
            )
        )

    return checks


def _check_filesystem_and_boundaries(cfg: Config) -> tuple[list[DoctorCheck], bool]:
    """检查目录存在性、只读元数据权限、项目目录结构与路径越界。

    返回 (checks, db_path_boundary_ok)。
    """
    checks: list[DoctorCheck] = []

    # 9. 必需目录是否存在（不创建任何目录）
    missing_dirs: list[str] = []
    non_dirs: list[str] = []
    for label, d in (("data_dir", cfg.data_dir), ("archive_dir", cfg.archive_dir)):
        if not d.exists():
            missing_dirs.append(f"{label} ({d})")
        elif not d.is_dir():
            non_dirs.append(f"{label} ({d})")

    if non_dirs:
        checks.append(
            DoctorCheck(
                id="filesystem.required_dirs",
                category="filesystem",
                name="必需目录存在性",
                status="FAIL",
                message=f"目录路径被非目录文件占用：{', '.join(non_dirs)}",
                suggestion="请移除占用的文件或调整对应目录配置。",
            )
        )
    elif missing_dirs:
        checks.append(
            DoctorCheck(
                id="filesystem.required_dirs",
                category="filesystem",
                name="必需目录存在性",
                status="INFO",
                message=f"待初始化：数据/归档目录将在首次使用时自动创建（{', '.join(missing_dirs)}）",
                suggestion="首次导入视频时将自动创建数据与归档目录，无需手动干预。",
            )
        )
    else:
        checks.append(
            DoctorCheck(
                id="filesystem.required_dirs",
                category="filesystem",
                name="必需目录存在性",
                status="PASS",
                message=f"核心目录存在：data_dir={cfg.data_dir}, archive_dir={cfg.archive_dir}",
            )
        )

    # 10. 关键目录读写权限（纯元数据检查，绝不写入探针文件）
    perm_failures: list[str] = []
    perm_unknown: list[str] = []
    perm_checked: list[str] = []
    for label, d in (
        ("data_dir", cfg.data_dir),
        ("archive_dir", cfg.archive_dir),
        ("vault_dir", cfg.vault_dir),
    ):
        if not d.exists() or not d.is_dir():
            perm_unknown.append(label)
            continue
        readable = _can_scan_dir(d)
        writable = os.access(d, os.W_OK)
        if not readable:
            perm_failures.append(f"{label} 不可读")
        elif not writable:
            perm_failures.append(f"{label} 不可写")
        else:
            perm_checked.append(label)

    if perm_failures:
        checks.append(
            DoctorCheck(
                id="filesystem.dir_permissions",
                category="filesystem",
                name="关键目录读写权限",
                status="FAIL",
                message=f"目录权限异常：{'; '.join(perm_failures)}",
                suggestion="请检查对应目录的操作系统读写权限后重试。",
            )
        )
    elif perm_unknown:
        checks.append(
            DoctorCheck(
                id="filesystem.dir_permissions",
                category="filesystem",
                name="关键目录读写权限",
                status="INFO",
                message=f"待初始化：以下目录将在首次使用时自动创建（{', '.join(perm_unknown)}）",
                suggestion="首次导入视频时将自动创建并初始化对应目录。",
            )
        )
    else:
        checks.append(
            DoctorCheck(
                id="filesystem.dir_permissions",
                category="filesystem",
                name="关键目录读写权限",
                status="PASS",
                message=f"关键目录元数据读写权限正常（未创建探针文件）：{', '.join(perm_checked)}",
            )
        )

    # 11. 项目目录结构（archive/media, archive/transcripts, archive/backups）
    if not cfg.archive_dir.exists() or not cfg.archive_dir.is_dir():
        checks.append(
            DoctorCheck(
                id="filesystem.project_structure",
                category="filesystem",
                name="项目归档目录结构",
                status="INFO",
                message="待初始化：archive 子目录（media/transcripts/backups）将在首次采集/转写时自动创建",
                suggestion="首次导入视频时将自动初始化归档目录结构。",
            )
        )
    else:
        expected_subdirs = ("media", "transcripts", "backups")
        bad_subdirs: list[str] = []
        missing_subdirs: list[str] = []
        present_subdirs: list[str] = []
        for sub in expected_subdirs:
            sp = cfg.archive_dir / sub
            if sp.exists():
                if sp.is_dir():
                    present_subdirs.append(sub)
                else:
                    bad_subdirs.append(sub)
            else:
                missing_subdirs.append(sub)
        if bad_subdirs:
            checks.append(
                DoctorCheck(
                    id="filesystem.project_structure",
                    category="filesystem",
                    name="项目归档目录结构",
                    status="FAIL",
                    message=f"archive 子路径不是目录：{', '.join(bad_subdirs)}",
                    suggestion="请移除与 archive/media、transcripts 或 backups 同名的常规文件。",
                )
            )
        elif missing_subdirs:
            checks.append(
                DoctorCheck(
                    id="filesystem.project_structure",
                    category="filesystem",
                    name="项目归档目录结构",
                    status="WARN",
                    message=f"部分归档子目录尚未初始化（未自动创建）：{', '.join(missing_subdirs)}",
                    suggestion="缺失的 archive 子目录会在首次采集、转写或备份时按需自动创建。",
                )
            )
        else:
            checks.append(
                DoctorCheck(
                    id="filesystem.project_structure",
                    category="filesystem",
                    name="项目归档目录结构",
                    status="PASS",
                    message=f"archive 子目录结构完整：{', '.join(present_subdirs)}",
                )
            )

    # 12. 路径越界与符号链接边界检查
    boundary_issues: list[str] = []
    db_boundary_ok = True

    for label, p in (
        ("data_dir", cfg.data_dir),
        ("archive_dir", cfg.archive_dir),
        ("vault_dir", cfg.vault_dir),
        ("db_path", cfg.db_path),
    ):
        if _has_parent_traversal(p):
            boundary_issues.append(f"{label} 包含父目录越界片段 '..' ({p})")
            if label == "db_path":
                db_boundary_ok = False

    if cfg.db_path.is_symlink():
        boundary_issues.append(f"db_path 为符号链接，存在越界风险 ({cfg.db_path})")
        db_boundary_ok = False

    if cfg.archive_dir.exists() and cfg.archive_dir.is_dir():
        for sub in ("media", "transcripts", "backups"):
            sp = cfg.archive_dir / sub
            if sp.is_symlink() or (sp.exists() and not _is_within_dir(sp, cfg.archive_dir)):
                boundary_issues.append(f"archive/{sub} 为符号链接或解析后越出 archive_dir")

    # 检查 archive_dir 与 vault_dir 重叠（互为包含或相同会导致 Vault 与归档目录冲突）
    if cfg.archive_dir.exists() and cfg.vault_dir.exists():
        if _is_within_dir(cfg.archive_dir, cfg.vault_dir) or _is_within_dir(cfg.vault_dir, cfg.archive_dir):
            boundary_issues.append("archive_dir 与 vault_dir 存在目录重叠或嵌套")

    if boundary_issues:
        checks.append(
            DoctorCheck(
                id="filesystem.path_boundaries",
                category="filesystem",
                name="路径越界与边界检查",
                status="FAIL",
                message="; ".join(boundary_issues),
                suggestion="请修正越界路径、移除敏感目录符号链接，并确保 archive_dir 与 vault_dir 彼此独立。",
            )
        )
    else:
        checks.append(
            DoctorCheck(
                id="filesystem.path_boundaries",
                category="filesystem",
                name="路径越界与边界检查",
                status="PASS",
                message="未发现路径越界片段、危险符号链接或归档/Vault 目录重叠",
            )
        )

    return checks, db_boundary_ok


def _check_sqlite_and_misplaced_audio(cfg: Config, *, db_boundary_ok: bool) -> list[DoctorCheck]:
    """严格只读检查 SQLite 状态、Schema、完整性及历史音频路径异常。

    绝不自动创建数据库、绝不执行迁移、绝不写入 WAL/SHM、绝不清理 Restore Journal。
    """
    checks: list[DoctorCheck] = []
    db_path = cfg.db_path
    journal_path = restore_journal_path(db_path)

    # 13. Restore Journal 检查（纯 exists 检查，绝不清理）
    has_journal = journal_path.exists()
    if has_journal:
        checks.append(
            DoctorCheck(
                id="sqlite.restore_journal",
                category="sqlite",
                name="Restore Journal 状态",
                status="FAIL",
                message=f"检测到未完成的 Restore Journal：{journal_path}",
                suggestion="请先停止其他 PeakTome（peaktome）进程并执行 `peaktome recover-restore` 完成回滚或收尾。",
            )
        )
    else:
        checks.append(
            DoctorCheck(
                id="sqlite.restore_journal",
                category="sqlite",
                name="Restore Journal 状态",
                status="PASS",
                message="未检测到未完成的 Restore Journal",
            )
        )

    # 14. 数据库文件存在性（绝不自动创建）
    db_exists_ok = False
    if db_path.is_symlink():
        checks.append(
            DoctorCheck(
                id="sqlite.db_exists",
                category="sqlite",
                name="SQLite 数据库文件",
                status="FAIL",
                message=f"数据库路径为符号链接，已拒绝打开：{db_path}",
                suggestion="请将 PEAKTOME_DB_PATH 指向常规 SQLite 数据库文件。",
            )
        )
    elif not db_path.exists():
        checks.append(
            DoctorCheck(
                id="sqlite.db_exists",
                category="sqlite",
                name="SQLite 数据库文件",
                status="INFO",
                message=f"待初始化：数据库文件将在首次导入视频时自动创建（{db_path}）",
                suggestion="首次使用可运行采集/导入命令自动初始化，或使用 `peaktome restore <backup> --yes` 从备份恢复。",
            )
        )
    elif not db_path.is_file():
        checks.append(
            DoctorCheck(
                id="sqlite.db_exists",
                category="sqlite",
                name="SQLite 数据库文件",
                status="FAIL",
                message=f"数据库路径不是常规文件：{db_path}",
                suggestion="请检查 PEAKTOME_DB_PATH 配置。",
            )
        )
    else:
        db_exists_ok = True
        checks.append(
            DoctorCheck(
                id="sqlite.db_exists",
                category="sqlite",
                name="SQLite 数据库文件",
                status="PASS",
                message=f"数据库文件存在：{db_path}",
            )
        )

    def _append_unknown_db_checks(reason: str, suggestion: str) -> None:
        checks.append(
            DoctorCheck(
                id="sqlite.readonly_connect",
                category="sqlite",
                name="SQLite 只读连接",
                status="UNKNOWN",
                message=reason,
                suggestion=suggestion,
            )
        )
        checks.append(
            DoctorCheck(
                id="sqlite.schema",
                category="sqlite",
                name="SQLite Schema 版本与表结构",
                status="UNKNOWN",
                message=reason,
                suggestion=suggestion,
            )
        )
        checks.append(
            DoctorCheck(
                id="sqlite.integrity",
                category="sqlite",
                name="SQLite 只读完整性检查",
                status="UNKNOWN",
                message=reason,
                suggestion=suggestion,
            )
        )
        checks.append(
            DoctorCheck(
                id="filesystem.misplaced_audio_paths",
                category="filesystem",
                name="历史音频路径异常检测",
                status="UNKNOWN",
                message=reason,
                suggestion=suggestion,
            )
        )

    if not db_exists_ok:
        checks.append(
            DoctorCheck(
                id="sqlite.wal_readonly_safety",
                category="sqlite",
                name="SQLite WAL 只读安全性",
                status="UNKNOWN",
                message="数据库文件不可用，跳过 WAL 只读安全检查",
                suggestion="请先确认数据库文件存在且为常规文件。",
            )
        )
        _append_unknown_db_checks("数据库文件不可用，跳过只读打开与检查", "请先确认数据库文件存在后重试。")
        return checks

    if not db_boundary_ok:
        checks.append(
            DoctorCheck(
                id="sqlite.wal_readonly_safety",
                category="sqlite",
                name="SQLite WAL 只读安全性",
                status="UNKNOWN",
                message="数据库路径存在越界或符号链接风险，已安全跳过打开数据库",
                suggestion="请先修复 PEAKTOME_DB_PATH 路径越界问题后再运行 doctor。",
            )
        )
        _append_unknown_db_checks("数据库路径未通过边界检查，跳过只读打开", "请先修复数据库路径边界问题后重试。")
        return checks

    if has_journal:
        checks.append(
            DoctorCheck(
                id="sqlite.wal_readonly_safety",
                category="sqlite",
                name="SQLite WAL 只读安全性",
                status="UNKNOWN",
                message="存在未完成的 Restore Journal，为保证只读安全跳过打开数据库",
                suggestion="请先运行 `peaktome recover-restore` 后再重新运行 doctor。",
            )
        )
        _append_unknown_db_checks(
            "存在未完成的 Restore Journal，已跳过打开数据库",
            "请先运行 `peaktome recover-restore` 后再重新运行 doctor。",
        )
        return checks

    # 15. 非空 WAL 检测：若存在未归档非空 -wal，无法在不触碰 SHM 的前提下读取完整最新视图 -> 返回 UNKNOWN，绝不冒险执行
    wal_path = db_path.parent / f"{db_path.name}-wal"
    try:
        wal_non_empty = wal_path.exists() and wal_path.is_file() and wal_path.stat().st_size > 0
    except OSError:
        wal_non_empty = True

    if wal_non_empty:
        msg = "检测到非空 WAL 日志文件；为保证绝对只读且不触发 SHM/WAL 写入，已跳过打开数据库"
        sugg = "请先关闭其他正在访问数据库的 PeakTome（peaktome）或 SQLite 工具，使 WAL 正常归档后再重跑 `peaktome doctor`。"
        checks.append(
            DoctorCheck(
                id="sqlite.wal_readonly_safety",
                category="sqlite",
                name="SQLite WAL 只读安全性",
                status="UNKNOWN",
                message=msg,
                suggestion=sugg,
            )
        )
        _append_unknown_db_checks(msg, sugg)
        return checks

    checks.append(
        DoctorCheck(
            id="sqlite.wal_readonly_safety",
            category="sqlite",
            name="SQLite WAL 只读安全性",
            status="PASS",
            message="无未归档非空 WAL，可以不可变只读模式 (?mode=ro&immutable=1) 安全检查",
        )
    )

    # 16. 不可变只读连接
    try:
        conn = _open_sqlite_immutable_ro(db_path)
    except (sqlite3.Error, OSError) as e:
        err_msg = redact_secrets(str(e))
        checks.append(
            DoctorCheck(
                id="sqlite.readonly_connect",
                category="sqlite",
                name="SQLite 只读连接",
                status="FAIL",
                message=f"SQLite 只读连接失败：{err_msg}",
                suggestion="请检查数据库文件权限与文件是否损坏，必要时通过 `peaktome verify-backup` 检查备份。",
            )
        )
        for cid, cat, name in (
            ("sqlite.schema", "sqlite", "SQLite Schema 版本与表结构"),
            ("sqlite.integrity", "sqlite", "SQLite 只读完整性检查"),
            ("filesystem.misplaced_audio_paths", "filesystem", "历史音频路径异常检测"),
        ):
            checks.append(
                DoctorCheck(
                    id=cid,
                    category=cat,
                    name=name,
                    status="UNKNOWN",
                    message="只读连接失败，跳过后续数据库检查",
                    suggestion="请先解决 SQLite 只读连接错误。",
                )
            )
        return checks

    try:
        try:
            conn.execute("PRAGMA schema_version;").fetchone()
        except sqlite3.Error as e:
            err_msg = redact_secrets(str(e))
            checks.append(
                DoctorCheck(
                    id="sqlite.readonly_connect",
                    category="sqlite",
                    name="SQLite 只读连接",
                    status="FAIL",
                    message=f"SQLite 只读查询失败：{err_msg}",
                    suggestion="数据库文件可能已损坏或非有效 SQLite 文件，请先备份现场并使用已验证备份恢复。",
                )
            )
            for cid, cat, name in (
                ("sqlite.schema", "sqlite", "SQLite Schema 版本与表结构"),
                ("sqlite.integrity", "sqlite", "SQLite 只读完整性检查"),
                ("filesystem.misplaced_audio_paths", "filesystem", "历史音频路径异常检测"),
            ):
                checks.append(
                    DoctorCheck(
                        id=cid,
                        category=cat,
                        name=name,
                        status="UNKNOWN",
                        message="只读查询失败，跳过后续数据库检查",
                        suggestion="请检查数据库文件完整性或从备份恢复。",
                    )
                )
            return checks

        checks.append(
            DoctorCheck(
                id="sqlite.readonly_connect",
                category="sqlite",
                name="SQLite 只读连接",
                status="PASS",
                message="SQLite 不可变只读连接正常（未产生 WAL/SHM 写入）",
            )
        )

        # 17. Schema 版本与表结构
        schema_ok = False
        try:
            user_ver = int(conn.execute("PRAGMA user_version;").fetchone()[0])
            tables = {
                r[0]
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table';").fetchall()
            }
            if user_ver != SUPPORTED_USER_VERSION:
                checks.append(
                    DoctorCheck(
                        id="sqlite.schema",
                        category="sqlite",
                        name="SQLite Schema 版本与表结构",
                        status="FAIL",
                        message=f"数据库 user_version={user_ver} 与当前支持版本 {SUPPORTED_USER_VERSION} 不匹配",
                        suggestion="请确认 PeakTome（peaktome）版本与数据库 Schema 兼容，勿强行覆盖数据库。",
                    )
                )
            elif "items" not in tables:
                if "videos" in tables:
                    checks.append(
                        DoctorCheck(
                            id="sqlite.schema",
                            category="sqlite",
                            name="SQLite Schema 版本与表结构",
                            status="FAIL",
                            message="检测到旧版 videos 表但缺少新版 items 表（未自动迁移）",
                            suggestion="请先备份数据库，再显式执行 `peaktome migrate` 完成幂等迁移。",
                        )
                    )
                else:
                    checks.append(
                        DoctorCheck(
                            id="sqlite.schema",
                            category="sqlite",
                            name="SQLite Schema 版本与表结构",
                            status="FAIL",
                            message="数据库中缺少核心 items 表",
                            suggestion="请确认数据库路径正确，或使用已验证备份恢复。",
                        )
                    )
            else:
                cols = {r[1] for r in conn.execute("PRAGMA table_info(items);").fetchall()}
                missing_cols = [c for c in REQUIRED_ITEMS_COLUMNS if c not in cols]
                if missing_cols:
                    checks.append(
                        DoctorCheck(
                            id="sqlite.schema",
                            category="sqlite",
                            name="SQLite Schema 版本与表结构",
                            status="FAIL",
                            message=f"items 表缺少必要列：{', '.join(missing_cols)}",
                            suggestion="请核查数据库 Schema 来源并优先使用 `peaktome verify-backup` 检查可用备份。",
                        )
                    )
                else:
                    schema_ok = True
                    checks.append(
                        DoctorCheck(
                            id="sqlite.schema",
                            category="sqlite",
                            name="SQLite Schema 版本与表结构",
                            status="PASS",
                            message=f"Schema 符合当前要求（user_version={user_ver}，items 表 {len(cols)} 列完整）",
                        )
                    )
        except sqlite3.Error as e:
            checks.append(
                DoctorCheck(
                    id="sqlite.schema",
                    category="sqlite",
                    name="SQLite Schema 版本与表结构",
                    status="FAIL",
                    message=f"读取 Schema 失败：{redact_secrets(str(e))}",
                    suggestion="数据库可能已损坏，请勿执行写操作并检查备份。",
                )
            )

        # 18. SQLite 完整性检查（在 immutable 只读连接上安全执行）
        try:
            ic_rows = [r[0] for r in conn.execute("PRAGMA integrity_check;").fetchall()]
            if ic_rows == ["ok"]:
                checks.append(
                    DoctorCheck(
                        id="sqlite.integrity",
                        category="sqlite",
                        name="SQLite 只读完整性检查",
                        status="PASS",
                        message="PRAGMA integrity_check = ok（只读不可变模式执行）",
                    )
                )
            else:
                preview = "; ".join(str(x) for x in ic_rows[:3])
                checks.append(
                    DoctorCheck(
                        id="sqlite.integrity",
                        category="sqlite",
                        name="SQLite 只读完整性检查",
                        status="FAIL",
                        message=f"SQLite 完整性检查异常：{redact_secrets(preview)}",
                        suggestion="请保留现场并尽快使用 `peaktome verify-backup` 与 `peaktome restore` 从健康备份恢复。",
                    )
                )
        except sqlite3.Error as e:
            checks.append(
                DoctorCheck(
                    id="sqlite.integrity",
                    category="sqlite",
                    name="SQLite 只读完整性检查",
                    status="FAIL",
                    message=f"SQLite 完整性检查失败：{redact_secrets(str(e))}",
                    suggestion="数据库文件已损坏，请勿自动修复，优先使用已验证备份恢复。",
                )
            )

        # 19. 历史音频路径异常检测（复用 is_audio_only_path，在当前 immutable 只读连接上执行）
        if not schema_ok:
            checks.append(
                DoctorCheck(
                    id="filesystem.misplaced_audio_paths",
                    category="filesystem",
                    name="历史音频路径异常检测",
                    status="UNKNOWN",
                    message="Schema 校验未通过，跳过历史音频路径检测",
                    suggestion="请先修复数据库 Schema 问题后重新运行 doctor。",
                )
            )
        else:
            try:
                rows = conn.execute(
                    "SELECT platform, platform_id, video_path, audio_path FROM items WHERE video_path != ''"
                ).fetchall()
                misplaced = [r for r in rows if is_audio_only_path(r["video_path"] or "")]
                if not misplaced:
                    checks.append(
                        DoctorCheck(
                            id="filesystem.misplaced_audio_paths",
                            category="filesystem",
                            name="历史音频路径异常检测",
                            status="PASS",
                            message="未发现音频文件路径被误写入 video_path 的历史记录",
                        )
                    )
                else:
                    checks.append(
                        DoctorCheck(
                            id="filesystem.misplaced_audio_paths",
                            category="filesystem",
                            name="历史音频路径异常检测",
                            status="WARN",
                            message=f"发现 {len(misplaced)} 条历史记录的 video_path 指向纯音频文件（未自动修改数据库）",
                            suggestion="该问题不影响读取；如需整理请先执行 `peaktome backup` 后再按迁移规范处理。",
                        )
                    )
            except sqlite3.Error as e:
                checks.append(
                    DoctorCheck(
                        id="filesystem.misplaced_audio_paths",
                        category="filesystem",
                        name="历史音频路径异常检测",
                        status="UNKNOWN",
                        message=f"只读检测历史音频路径失败：{redact_secrets(str(e))}",
                        suggestion="请先检查数据库完整性。",
                    )
                )
    finally:
        conn.close()

    return checks


def _check_obsidian(cfg: Config) -> list[DoctorCheck]:
    """只读检查 Obsidian Vault 配置、存在性、可读性与基础配置目录，绝不扫描或修改任何笔记。"""
    checks: list[DoctorCheck] = []
    vault_dir = cfg.vault_dir

    # 20. Vault 路径是否配置
    if not str(vault_dir).strip() or "\x00" in str(vault_dir):
        checks.append(
            DoctorCheck(
                id="obsidian.vault_configured",
                category="obsidian",
                name="Obsidian Vault 路径配置",
                status="FAIL",
                message="未配置有效的 Obsidian Vault 路径",
                suggestion="请在 .env 中设置 PEAKTOME_VAULT_DIR。",
            )
        )
        for cid, name in (
            ("obsidian.vault_exists", "Obsidian Vault 目录存在性"),
            ("obsidian.vault_readable", "Obsidian Vault 可读性"),
            ("obsidian.vault_structure", "Obsidian Vault 基础结构"),
        ):
            checks.append(
                DoctorCheck(
                    id=cid,
                    category="obsidian",
                    name=name,
                    status="UNKNOWN",
                    message="未配置有效 Vault 路径，跳过检查",
                    suggestion="请先配置 PEAKTOME_VAULT_DIR。",
                )
            )
        return checks

    checks.append(
        DoctorCheck(
            id="obsidian.vault_configured",
            category="obsidian",
            name="Obsidian Vault 路径配置",
            status="PASS",
            message=f"已配置 Vault 路径：{vault_dir}",
        )
    )

    # 21. Vault 是否存在
    if _has_parent_traversal(vault_dir) or vault_dir.is_symlink():
        checks.append(
            DoctorCheck(
                id="obsidian.vault_exists",
                category="obsidian",
                name="Obsidian Vault 目录存在性",
                status="FAIL",
                message=f"Vault 路径包含越界片段或为符号链接，已拒绝访问：{vault_dir}",
                suggestion="请将 PEAKTOME_VAULT_DIR 指向本地常规目录。",
            )
        )
        for cid, name in (
            ("obsidian.vault_readable", "Obsidian Vault 可读性"),
            ("obsidian.vault_structure", "Obsidian Vault 基础结构"),
        ):
            checks.append(
                DoctorCheck(
                    id=cid,
                    category="obsidian",
                    name=name,
                    status="UNKNOWN",
                    message="Vault 路径未通过边界检查，跳过检查",
                    suggestion="请修正 PEAKTOME_VAULT_DIR 配置。",
                )
            )
        return checks

    if not vault_dir.exists():
        checks.append(
            DoctorCheck(
                id="obsidian.vault_exists",
                category="obsidian",
                name="Obsidian Vault 目录存在性",
                status="INFO",
                message=f"待初始化：Obsidian Vault 将在首次生成笔记时自动创建（{vault_dir}）",
                suggestion="首次导入视频并生成笔记时将自动创建 Vault 目录，或在 .env 中将 PEAKTOME_VAULT_DIR 指向已有 Obsidian Vault。",
            )
        )
        for cid, name in (
            ("obsidian.vault_readable", "Obsidian Vault 可读性"),
            ("obsidian.vault_structure", "Obsidian Vault 基础结构"),
        ):
            checks.append(
                DoctorCheck(
                    id=cid,
                    category="obsidian",
                    name=name,
                    status="INFO",
                    message="待初始化：Vault 目录将在首次生成笔记时自动创建",
                    suggestion="首次导入视频后将自动初始化 Vault 目录结构。",
                )
            )
        return checks

    if not vault_dir.is_dir():
        checks.append(
            DoctorCheck(
                id="obsidian.vault_exists",
                category="obsidian",
                name="Obsidian Vault 目录存在性",
                status="FAIL",
                message=f"Vault 路径不是目录：{vault_dir}",
                suggestion="请将 PEAKTOME_VAULT_DIR 指向目录而非文件。",
            )
        )
        for cid, name in (
            ("obsidian.vault_readable", "Obsidian Vault 可读性"),
            ("obsidian.vault_structure", "Obsidian Vault 基础结构"),
        ):
            checks.append(
                DoctorCheck(
                    id=cid,
                    category="obsidian",
                    name=name,
                    status="UNKNOWN",
                    message="Vault 路径不是目录，跳过检查",
                    suggestion="请修正 PEAKTOME_VAULT_DIR 配置。",
                )
            )
        return checks

    checks.append(
        DoctorCheck(
            id="obsidian.vault_exists",
            category="obsidian",
            name="Obsidian Vault 目录存在性",
            status="PASS",
            message=f"Vault 目录存在：{vault_dir}",
        )
    )

    # 22. Vault 可读性（仅打开目录句柄验证，绝不读取任何笔记内容）
    if not _can_scan_dir(vault_dir):
        checks.append(
            DoctorCheck(
                id="obsidian.vault_readable",
                category="obsidian",
                name="Obsidian Vault 可读性",
                status="FAIL",
                message=f"Vault 目录不可读：{vault_dir}",
                suggestion="请检查 Obsidian Vault 目录的读取权限。",
            )
        )
        checks.append(
            DoctorCheck(
                id="obsidian.vault_structure",
                category="obsidian",
                name="Obsidian Vault 基础结构",
                status="UNKNOWN",
                message="Vault 不可读，跳过结构检查",
                suggestion="请先修复 Vault 目录读取权限。",
            )
        )
        return checks

    checks.append(
        DoctorCheck(
            id="obsidian.vault_readable",
            category="obsidian",
            name="Obsidian Vault 可读性",
            status="PASS",
            message="Vault 目录可读（未扫描或读取任何笔记内容）",
        )
    )

    # 23. Obsidian 基础目录结构（仅检查 .obsidian 元数据目录存在性，绝不读笔记或写文件）
    obsidian_meta = vault_dir / ".obsidian"
    if obsidian_meta.exists() and obsidian_meta.is_dir():
        checks.append(
            DoctorCheck(
                id="obsidian.vault_structure",
                category="obsidian",
                name="Obsidian Vault 基础结构",
                status="PASS",
                message="检测到 .obsidian 配置目录，Vault 结构正常（未扫描笔记内容）",
            )
        )
    elif obsidian_meta.exists() and not obsidian_meta.is_dir():
        checks.append(
            DoctorCheck(
                id="obsidian.vault_structure",
                category="obsidian",
                name="Obsidian Vault 基础结构",
                status="FAIL",
                message=".obsidian 路径存在但不是目录",
                suggestion="请检查 Vault 中的 .obsidian 配置路径。",
            )
        )
    else:
        checks.append(
            DoctorCheck(
                id="obsidian.vault_structure",
                category="obsidian",
                name="Obsidian Vault 基础结构",
                status="WARN",
                message="未检测到 .obsidian 配置目录（未自动创建，未扫描笔记内容）",
                suggestion="请在 Obsidian 中将该目录作为 Vault 打开，或确认 PEAKTOME_VAULT_DIR 指向正确位置。",
            )
        )

    return checks


def run_doctor(cfg: Config, *, env_file: Path | None = None) -> DoctorReport:
    """执行完整只读诊断并返回结构化 DoctorReport（绝不修改任何文件或数据库）。"""
    checks: list[DoctorCheck] = []
    checks.extend(_check_environment())
    checks.extend(_check_config(cfg, env_file))
    fs_checks, db_boundary_ok = _check_filesystem_and_boundaries(cfg)
    checks.extend(fs_checks)
    checks.extend(_check_sqlite_and_misplaced_audio(cfg, db_boundary_ok=db_boundary_ok))
    checks.extend(_check_obsidian(cfg))
    return DoctorReport(peaktome_version=PEAKTOME_VERSION, checks=tuple(checks))


def format_doctor_text(report: DoctorReport) -> str:
    """将 DoctorReport 格式化为清晰稳定的人类可读输出。"""
    lines: list[str] = [f"PeakTome Doctor v{report.peaktome_version}（只读诊断）", ""]
    for c in report.checks:
        lines.append(f"[{c.status:<7s}] {c.id} - {c.name}: {c.message}")
        if c.suggestion:
            lines.append(f"          建议: {c.suggestion}")
    lines.append("")
    lines.append(
        f"总计: {report.total_count} | PASS: {report.pass_count} | WARN: {report.warn_count} | "
        f"INFO: {report.info_count} | FAIL: {report.fail_count} | UNKNOWN: {report.unknown_count}"
    )
    lines.append(f"总体状态: {report.overall_status} (exit_code={report.exit_code})")
    lines.append("建议下一步:")
    for idx, step in enumerate(report.next_steps, start=1):
        lines.append(f"  {idx}. {step}")
    return "\n".join(lines)


def format_doctor_json(report: DoctorReport) -> str:
    """将 DoctorReport 序列化为稳定的机器可读 JSON。"""
    return json.dumps(report.to_dict(), ensure_ascii=False, indent=2)
