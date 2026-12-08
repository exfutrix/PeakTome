"""Obsidian Vault 只读共享 Markdown 遍历与路径安全边界工具。

职责单一、零外部依赖、严格只读（绝不创建目录、写入或修改 Vault 内容）：
- 仅遍历 Vault 根目录以内的 Markdown 文件（按相对 POSIX 路径稳定排序）。
- 默认仅基于 Vault 内相对目录组件排除所有以 '.' 开头的隐藏目录（如 .trash/.obsidian/.git/.hidden/.templates），
  绝不误伤目录名中间含点号的普通目录（如 01.AI-notes），也不受 Vault 外部隐藏父目录影响。
- 仅排除隐藏目录，不把普通目录内以点号开头的 Markdown 文件与隐藏目录混为一谈。
- 跳过所有文件/目录符号链接及 Windows NTFS Junction（Python 3.12+ 支持 os.path.isjunction 时一并识别），
  并校验解析后的真实路径严格位于 Vault 根目录内。
- 提供 `validate_vault_note_target()` 供写入前及历史 `note_path` 安全核验复用。
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Collection

_ISJUNCTION = getattr(os.path, "isjunction", None)


def is_symlink_or_junction(path: Path) -> bool:
    """判断路径是否为符号链接或 Windows NTFS 目录联接点（Junction）。"""
    try:
        if path.is_symlink():
            return True
    except OSError:
        return True
    if _ISJUNCTION is not None:
        try:
            if _ISJUNCTION(path):
                return True
        except OSError:
            return True
    return False


def is_within_root(candidate: Path, resolved_root: Path) -> bool:
    """校验 candidate 解析后的路径是否位于 resolved_root 之内。"""
    try:
        resolved_candidate = candidate.resolve(strict=False)
        return resolved_candidate.is_relative_to(resolved_root)
    except (OSError, ValueError):
        return False


def normalize_exclude_dirs(exclude_dirs: Collection[str] | None) -> tuple[frozenset[str], tuple[str, ...]]:
    """规范化用户排除目录列表，区分为单段目录名与多段相对路径前缀。"""
    if not exclude_dirs:
        return frozenset(), ()
    names: set[str] = set()
    prefixes: list[str] = []
    for raw in exclude_dirs:
        norm = str(raw).replace("\\", "/").strip().strip("/")
        if not norm or norm in (".", ".."):
            continue
        if "/" in norm:
            prefixes.append(norm)
        else:
            names.add(norm)
    return frozenset(names), tuple(sorted(set(prefixes)))


def is_excluded_rel_dir(
    rel_parts: tuple[str, ...],
    exclude_names: frozenset[str] = frozenset(),
    exclude_prefixes: tuple[str, ...] = (),
) -> bool:
    """仅基于 Vault 内部相对目录组件判断是否排除，绝不误伤目录名中间含点号的普通目录。"""
    if not rel_parts:
        return False
    if any(part.startswith(".") for part in rel_parts):
        return True
    if exclude_names and any(part in exclude_names for part in rel_parts):
        return True
    if exclude_prefixes:
        rel_posix = "/".join(rel_parts)
        for prefix in exclude_prefixes:
            if rel_posix == prefix or rel_posix.startswith(prefix + "/"):
                return True
    return False


def iter_vault_markdown_files(
    vault_dir: Path,
    *,
    exclude_dirs: Collection[str] | None = None,
) -> list[Path]:
    """只读收集 Vault 内所有合法 Markdown 文件，按相对 POSIX 路径稳定排序返回。

    安全规则：
    - Vault 不存在或非目录时直接返回空列表（绝不创建目录）。
    - 默认排除 Vault 内所有以 '.' 开头的相对目录（如 .trash/.obsidian/.git/.hidden/.templates）。
    - 可通过 `exclude_dirs` 追加按 Vault 相对路径匹配的排除目录（如 '99-专题汇总-MOC'）。
    - 跳过目录与文件符号链接及 Windows NTFS Junction，拒绝解析后越出 Vault 根目录的路径。
    - 大小写不敏感匹配 `.md` 扩展名（含 `.MD` 等）。
    """
    vdir = Path(vault_dir)
    if not vdir.exists() or not vdir.is_dir():
        return []

    resolved_vault = vdir.resolve()
    exclude_names, exclude_prefixes = normalize_exclude_dirs(exclude_dirs)
    collected: list[Path] = []

    for dirpath, dirnames, filenames in os.walk(vdir, topdown=True, followlinks=False):
        current_dir = Path(dirpath)
        kept_dirs: list[str] = []
        for dname in sorted(dirnames):
            sub_dir = current_dir / dname
            rel_parts = sub_dir.relative_to(vdir).parts
            if is_excluded_rel_dir(rel_parts, exclude_names, exclude_prefixes):
                continue
            if is_symlink_or_junction(sub_dir):
                continue
            if not is_within_root(sub_dir, resolved_vault):
                continue
            kept_dirs.append(dname)
        dirnames[:] = kept_dirs

        for fname in sorted(filenames):
            if not fname.lower().endswith(".md"):
                continue
            candidate = current_dir / fname
            if is_symlink_or_junction(candidate):
                continue
            if not is_within_root(candidate, resolved_vault):
                continue
            if not candidate.is_file():
                continue
            collected.append(candidate)

    collected.sort(key=lambda p: p.relative_to(vdir).as_posix())
    return collected


def validate_vault_note_target(
    vault_dir: Path,
    target_path: Path,
    *,
    exclude_dirs: Collection[str] | None = None,
) -> tuple[bool, str]:
    """校验笔记写入目标或历史 `note_path` 是否严格处于 Vault 安全边界内（纯只读）。

    返回 `(True, "")` 或 `(False, 失败原因)`：
    - 拒绝空路径、Vault 根目录自身及解析后越出 Vault 根目录的路径。
    - 拒绝目标文件自身为符号链接或目录联接（Junction），以及 Vault 内任一祖先目录为符号链接或 Junction。
    - 拒绝位于 Vault 内任意以 '.' 开头的隐藏目录（如 .trash/.obsidian）或 `exclude_dirs` 中的路径。
    """
    raw_str = str(target_path or "").strip()
    if not raw_str:
        return False, "目标笔记路径为空"

    vdir = Path(vault_dir)
    raw_target = Path(target_path)
    resolved_vault = vdir.resolve(strict=False)

    # 先检查目标本身是否为符号链接或 Junction（不跟随目标）
    if is_symlink_or_junction(raw_target):
        return False, "目标路径为符号链接或目录联接点"

    # 若目标按词法位于 vault_dir 下，先逐级检查 Vault 内所有祖先目录是否存在符号链接或隐藏目录
    exclude_names, exclude_prefixes = normalize_exclude_dirs(exclude_dirs)
    lexical_rel: Path | None = None
    try:
        lexical_rel = raw_target.relative_to(vdir)
    except ValueError:
        try:
            lexical_rel = raw_target.relative_to(resolved_vault)
        except ValueError:
            lexical_rel = None

    if lexical_rel is not None:
        if lexical_rel == Path(".") or not lexical_rel.parts:
            return False, "目标路径不能为 Vault 根目录本身"
        # 逐级检查词法祖先（含目标父目录）是否为符号链接/Junction，防止通过目录链接绕过
        base_for_walk = vdir if raw_target.is_relative_to(vdir) else resolved_vault
        cursor = base_for_walk
        for seg in lexical_rel.parts[:-1]:
            if seg == "..":
                break
            cursor = cursor / seg
            if is_symlink_or_junction(cursor):
                return False, f"目标路径包含符号链接或目录联接目录: {seg}"
        if ".." not in lexical_rel.parts and is_excluded_rel_dir(
            lexical_rel.parts[:-1], exclude_names, exclude_prefixes
        ):
            return False, "目标路径位于 Vault 隐藏目录或受排除目录内"

    # 再检查解析后的真实路径是否严格位于 Vault 根目录内，且不落入隐藏目录
    if not is_within_root(raw_target, resolved_vault):
        return False, "目标路径位于 Vault 根目录之外"

    resolved_target = raw_target.resolve(strict=False)
    if resolved_target == resolved_vault:
        return False, "目标路径不能为 Vault 根目录本身"

    try:
        resolved_rel = resolved_target.relative_to(resolved_vault)
    except ValueError:
        return False, "目标路径位于 Vault 根目录之外"

    if is_excluded_rel_dir(resolved_rel.parts[:-1], exclude_names, exclude_prefixes):
        return False, "目标路径解析后位于 Vault 隐藏目录或受排除目录内"

    # 补充检查解析后祖先目录（应对传入路径经由不同拼写指向 Vault 内 symlink 目录的情况）
    cursor = resolved_vault
    for seg in resolved_rel.parts[:-1]:
        cursor = cursor / seg
        if is_symlink_or_junction(cursor):
            return False, f"目标路径包含符号链接或目录联接目录: {seg}"

    return True, ""
