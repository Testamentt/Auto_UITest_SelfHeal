# -*- coding: utf-8 -*-
# 本项目统一使用 UTF-8（无 BOM）编码。
"""人工审核入口：把知识库里的修复案例标记为 `is_verified`（L3 防污染自动采纳的信任开关）。

**为什么需要它**：`KnowledgeBackend.set_verified()` 在内存与 SQLite 两端
都已实现，但框架内**没有任何调用入口**——而 `agent/strategies/semantic.py` 的 L3 采纳规则
"sim > 0.92 且 is_verified → 自动采纳"依赖这个标记。缺入口 = 该规则只能靠人工直连数据库，
防污染闭环缺一环。本脚本只改 `is_verified` 标记，**不自动改代码、不改定位器**（守人审边界）。

用法：
    python scripts/verify_case.py --list                       # 列出最近案例（含 repair_key/置信度/标记）
    python scripts/verify_case.py --repair-key <rk>            # 标记为"已人工审核"
    python scripts/verify_case.py --repair-key <rk> --unverify # 撤销标记
    python scripts/verify_case.py --selector "#submit-btn-old" # 按原定位器标记（该选择器下全部案例）
    python scripts/verify_case.py --list --db .cache/knowledge.db
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

# 允许 `python scripts/verify_case.py` 直接运行（不必先 pip install -e .）
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from selfheal.config import load_settings  # noqa: E402
from selfheal.knowledge.sqlite_store import SqliteKnowledgeStore  # noqa: E402

_LIST_SQL = (
    "SELECT repair_key, original_selector, new_selector, strategy, confidence,"
    " is_verified, created_at FROM repairs ORDER BY rowid DESC LIMIT ?"
)


def _default_db_path() -> str:
    """取配置里的知识库路径（settings.knowledge.path），便于与运行时一致。"""
    return load_settings().knowledge.path


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone()
    return row is not None


def _connect_readonly(db_path: str) -> sqlite3.Connection:
    uri = f"{Path(db_path).resolve().as_uri()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


def list_cases(db_path: str, limit: int = 20) -> list[tuple]:
    """只读列出最近案例（独立只读连接 + busy_timeout，空库缺 repairs 表安全返回空）。"""
    if limit <= 0:
        raise ValueError(f"limit 必须 >= 1: {limit}")
    conn = _connect_readonly(db_path)
    try:
        if not _table_exists(conn, "repairs"):
            return []
        return conn.execute(_LIST_SQL, (limit,)).fetchall()
    finally:
        conn.close()


def _keys_for_selector(store: SqliteKnowledgeStore, selector: str) -> list[str]:
    """按原定位器取该选择器下的全部 repair_key（复用 store 的检索语义）。"""
    rows = store._conn.execute(  # noqa: SLF001 - 脚本内直读，避免为小工具扩公共 API
        "SELECT repair_key FROM repairs WHERE original_selector = ? AND repair_key IS NOT NULL",
        (selector,),
    ).fetchall()
    return [row["repair_key"] for row in rows]


def _existing_keys(store: SqliteKnowledgeStore, keys: list[str]) -> list[str]:
    """过滤出库里实际存在的 repair_key，防止对不存在的 key 假报标记成功。"""
    if not keys:
        return []
    placeholders = ",".join("?" for _ in keys)
    rows = store._conn.execute(  # noqa: SLF001 - 脚本内直读校验存在性
        f"SELECT DISTINCT repair_key FROM repairs WHERE repair_key IN ({placeholders})",
        keys,
    ).fetchall()
    existing = {row["repair_key"] for row in rows}
    return [key for key in keys if key in existing]


def main(argv: list[str] | None = None) -> int:
    """命令行入口：--list 只读展示；--repair-key/--selector 写 is_verified。"""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="知识库修复案例人工审核标记（L3 防污染闭环入口）")
    parser.add_argument("--db", default=None, help="知识库路径（默认取 settings.knowledge.path）")
    parser.add_argument("--list", action="store_true", help="列出最近案例")
    parser.add_argument("--limit", type=int, default=20, help="--list 条数（默认 20）")
    parser.add_argument("--repair-key", default=None, help="要标记的 repair_key（L1 精确键）")
    parser.add_argument("--selector", default=None, help="按原定位器标记该选择器下全部案例")
    parser.add_argument("--unverify", action="store_true", help="撤销标记（置回 False）")
    args = parser.parse_args(argv)

    # 无任何操作参数时直接打印帮助并退出，绝不提前打开或创建数据库
    if not args.list and args.repair_key is None and args.selector is None:
        parser.print_help()
        return 1

    if args.list and args.limit <= 0:
        print("--limit 必须 >= 1")
        return 1

    db_path = args.db or _default_db_path()
    if not Path(db_path).exists():
        print(f"知识库不存在：{db_path}（先跑一次带自愈的用例再审核）")
        return 1

    if args.list:
        rows = list_cases(db_path, args.limit)
        if not rows:
            print("知识库暂无修复案例。")
        else:
            print(f"{'repair_key':<34} {'verified':<9} {'conf':<6} selector → new_selector")
            for row in rows:
                key = row["repair_key"] or "(无 L1 键)"
                conf_raw = row["confidence"]
                conf_str = f"{float(conf_raw):.2f}" if conf_raw is not None else "0.00"
                print(
                    f"{key:<34} {str(bool(row['is_verified'])):<9} "
                    f"{conf_str:<6} {row['original_selector']} → {row['new_selector']}"
                )
        if args.repair_key is None and args.selector is None:
            return 0

    keys: list[str] = []
    if args.repair_key:
        keys.append(args.repair_key)

    if not keys and not args.selector:
        print("没有命中任何案例：请用 --list 查看可用 repair_key（或确认 --selector 拼写）")
        return 1

    # 先只读确认 repairs 表存在，避免在空数据库文件上意外建表
    ro_conn = _connect_readonly(db_path)
    try:
        has_repairs = _table_exists(ro_conn, "repairs")
    finally:
        ro_conn.close()
    if not has_repairs:
        print("没有命中任何案例：知识库尚无 repairs 表")
        return 1

    store = SqliteKnowledgeStore(db_path)
    try:
        if args.selector:
            keys.extend(_keys_for_selector(store, args.selector))
        keys = [key for key in dict.fromkeys(keys) if key]
        keys = _existing_keys(store, keys)
        if not keys:
            print("没有命中任何案例：请用 --list 查看可用 repair_key（或确认 --selector 拼写）")
            return 1
        verified = not args.unverify
        for key in keys:
            store.set_verified(key, verified)
        print(f"已把 {len(keys)} 条案例标记为 is_verified={verified}")
    finally:
        store.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
