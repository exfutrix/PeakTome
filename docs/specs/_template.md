# Spec · \<短标题\>

## 元信息

- 分支：`feat/<topic>`（或 `fix/<topic>`）
- 目标一句话：

## 本次只做

1.
2.
3.（可选）

## 本次明确不做

- （例：不改 `pipeline.py` 无关分支、不碰 `api/`、不升级依赖）

## 怎么算做完

1. `pytest -q path/to/test_xxx.py` 全绿（覆盖本次行为）
2. `pytest -q` 与 `python -m peaktome selftest` 全绿
3. `python scripts/secret_scan.py` 通过
