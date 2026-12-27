# -*- coding: utf-8 -*-
# 本项目统一使用 UTF-8（无 BOM）编码。
"""知识库运维 CLI：统计 / 清理失效案例 / 去重 / 导出。

**为什么需要它**：`verify_case.py` 只负责人审标记（`is_verified`），缺"看全貌、清垃圾"的入口。
知识库长期运行会积累三类问题：
1. **失效案例**——页面又改版了，`new_selector` 早已不存在，但仍占着检索空间；
2. **低价值案例**——从未被命中过（`hit_count=0`）且未人审，只是冷启动噪声；
3. **重复行**——早期 schema 无唯一索引时代留下的同键多行。

**安全边界（默认 dry-run）**：
- 所有写操作默认只**打印将影响的行数**，必须显式加 `--apply` 才真删；
- `--prune` 只删「未人审 + 命中 0 次 + 超过 N 天」的案例——已人审的、被复用过的永不自动删；
- 不做任何"改代码 / 改定位器"的事，只动知识库数据（守人审边界）。

用法：
    python scripts/knowledge_admin.py --stats
    python scripts/knowledge_admin.py --prune --older-than 30            # 预览
    python scripts/knowledge_admin.py --prune --older-than 30 --apply    # 真删
    python scripts/knowledge_admin.py --dedupe                           # 预览
    python scripts/knowledge_admin.py --dedupe --apply
    python scripts/knowledge_admin.py --export cases.json
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sqlite3
import sys
import tempfile
from contextlib import contextmanager, suppress
from datetime import datetime, timedelta, timezone
from pathlib import Path

# 允许 `python scripts/knowledge_admin.py` 直接运行（不必先 pip install -e .）
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from selfheal.config import Settings, load_settings  # noqa: E402
from selfheal.knowledge.base import parse_utc_iso  # noqa: E402
from selfheal.knowledge.sqlite_store import SqliteKnowledgeStore  # noqa: E402
from selfheal.llm.embedding import EmbeddingClient, get_embedding_for_settings  # noqa: E402

logger = logging.getLogger(__name__)

# upsert 唯一键（与 schema 的 UNIQUE(original_selector, new_selector, dom_fingerprint) 对齐；
# NULL 指纹归一为 "" 才能正确分组——SQLite 的 UNIQUE 对 NULL 不生效）
_DEDUPE_GROUP = "COALESCE(dom_fingerprint, '')"


def _connect(db_path: str | Path, *, readonly: bool = False) -> sqlite3.Connection:
    """只读/读写连接（写模式开启 WAL + busy_timeout，避免与正在跑的用例抢锁）。"""
    path_str = str(db_path)
    if readonly and path_str != ":memory:":
        uri = f"{Path(path_str).resolve().as_uri()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=30)
    else:
        conn = sqlite3.connect(path_str, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 30000")
    if not readonly:
        conn.execute("PRAGMA journal_mode = WAL")
    return conn


@contextmanager
def _write_tx(conn: sqlite3.Connection):
    """显式 BEGIN IMMEDIATE 写事务守卫；异常时严格 ROLLBACK。"""
    started = False
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")
        started = True
    try:
        yield
    except BaseException:
        if started and conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    else:
        if started and conn.in_transaction:
            conn.execute("COMMIT")


def _atomic_write_text(path: Path, content: str) -> None:
    """自动建父目录并经同目录临时文件 + os.replace 原子落盘，防半写损坏。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        if tmp_path is not None:
            with suppress(OSError):
                tmp_path.unlink(missing_ok=True)
        raise


def _default_db_path() -> str:
    return load_settings().knowledge.path


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone()
    return row is not None


# ---------------------------------------------------------------------------
# 统计
# ---------------------------------------------------------------------------


def _ensure_row_factory(conn: sqlite3.Connection) -> sqlite3.Connection:
    """保证连接按列名取数（幂等）。

    这些运维函数会被 `main()` 之外的内嵌调用（单测、脚本内复用）传入**裸连接**；
    若调用方没设 `row_factory`，`row["col"]` 会抛 `IndexError`（实测踩到过）。
    统一在函数入口归一，避免每个函数各自处理两种取数方式。
    """
    if conn.row_factory is not sqlite3.Row:
        conn.row_factory = sqlite3.Row
    return conn


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    conn = _ensure_row_factory(conn)
    return {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}


def collect_stats(conn: sqlite3.Connection) -> dict:
    """汇总知识库全貌：总量、策略/版本/写法分布、验证与失效状态、命中分布与时间范围。"""
    conn = _ensure_row_factory(conn)
    if not _table_exists(conn, "repairs"):
        return {"total": 0, "empty": True}
    total = conn.execute("SELECT COUNT(*) FROM repairs").fetchone()[0]
    if total == 0:
        return {"total": 0, "empty": True}
    cols = _table_columns(conn, "repairs")
    by_strategy = {
        row["strategy"]: row["n"]
        for row in conn.execute(
            "SELECT strategy, COUNT(*) AS n FROM repairs GROUP BY strategy ORDER BY n DESC"
        )
    }
    verified = conn.execute("SELECT COUNT(*) FROM repairs WHERE is_verified = 1").fetchone()[0]
    never_hit = conn.execute(
        "SELECT COUNT(*) FROM repairs WHERE COALESCE(hit_count, 0) = 0"
    ).fetchone()[0]
    span = conn.execute(
        "SELECT MIN(created_at) AS oldest, MAX(created_at) AS newest FROM repairs"
    ).fetchone()
    stale = conn.execute("SELECT COUNT(*) FROM repairs WHERE repair_key IS NULL").fetchone()[0]
    failed_cases = (
        conn.execute("SELECT COUNT(*) FROM repairs WHERE COALESCE(fail_count, 0) > 0").fetchone()[0]
        if "fail_count" in cols
        else 0
    )
    high_fail_cases = (
        conn.execute("SELECT COUNT(*) FROM repairs WHERE COALESCE(fail_count, 0) >= 2").fetchone()[
            0
        ]
        if "fail_count" in cols
        else 0
    )
    latest_fail_at = (
        conn.execute("SELECT MAX(last_fail_at) FROM repairs").fetchone()[0]
        if "last_fail_at" in cols
        else None
    )
    by_embedding_version = (
        {
            (row["ver"] or "(none)"): row["n"]
            for row in conn.execute(
                "SELECT embedding_version AS ver, COUNT(*) AS n FROM repairs"
                " GROUP BY embedding_version ORDER BY n DESC"
            )
        }
        if "embedding_version" in cols
        else {}
    )
    by_locator_kind = (
        {
            (row["kind"] or "css"): row["n"]
            for row in conn.execute(
                "SELECT COALESCE(locator_kind, 'css') AS kind, COUNT(*) AS n FROM repairs"
                " GROUP BY COALESCE(locator_kind, 'css') ORDER BY n DESC"
            )
        }
        if "locator_kind" in cols
        else {}
    )
    return {
        "total": total,
        "by_strategy": by_strategy,
        "verified": verified,
        "unverified": total - verified,
        "never_hit": never_hit,
        "no_repair_key": stale,
        "failed_cases": failed_cases,
        "high_fail_cases": high_fail_cases,
        "latest_fail_at": latest_fail_at,
        "by_embedding_version": by_embedding_version,
        "by_locator_kind": by_locator_kind,
        "oldest": span["oldest"],
        "newest": span["newest"],
    }


def render_stats(stats: dict) -> str:
    """把统计结果渲染为可读文本。"""
    if stats.get("empty"):
        return "知识库为空（或尚无 repairs 表）：先跑一次带自愈的用例再统计。"
    lines = [
        f"案例总数       ：{stats['total']}",
        f"已人审 / 未人审：{stats['verified']} / {stats['unverified']}",
        f"从未被命中     ：{stats['never_hit']}（冷启动噪声候选）",
        f"缺少 L1 键     ：{stats['no_repair_key']}（无法被精确命中复用）",
        f"复用失败 / 高危：{stats.get('failed_cases', 0)} / {stats.get('high_fail_cases', 0)}（fail_count>=2 自动撤权）",
        f"最近复用失败   ：{stats.get('latest_fail_at') or '无'}",
        f"时间范围       ：{stats['oldest']} → {stats['newest']}",
        "按策略分布     ：" + "、".join(f"{k}={v}" for k, v in stats["by_strategy"].items()),
    ]
    if stats.get("by_embedding_version"):
        lines.append(
            "按向量版本分布 ："
            + "、".join(f"{k}={v}" for k, v in stats["by_embedding_version"].items())
        )
    if stats.get("by_locator_kind"):
        lines.append(
            "按定位写法分布 ：" + "、".join(f"{k}={v}" for k, v in stats["by_locator_kind"].items())
        )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 清理
# ---------------------------------------------------------------------------


def _cutoff_iso(days: int) -> str:
    """`days` 天前的 UTC ISO 串（与知识库 created_at 同格式，可直接比较）。"""
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")


def _parse_created_at(raw: str | None) -> datetime | None:
    """把 `created_at` 解析为 tz-aware datetime；无法解析返回 None（保守：不删）。

    走 `knowledge.base.parse_utc_iso`（**单一实现**）：同一段逻辑此前在本脚本、
    `sqlite_store._normalize_utc_iso`、`semantic._is_fresh` 各写一份且已漂移
    （`Z` 后缀与空串处理不一致）。保留本函数名是为了既有调用点与单测不受影响。
    """
    return parse_utc_iso(raw)


def _select_prune_candidates(conn: sqlite3.Connection, cutoff: datetime) -> list[int]:
    """挑出可删行的 rowid：「未人审 + 从未命中 + 创建时间早于 cutoff（**按时间解析后比较**）」。

    为什么在 Python 侧比时间而不是 SQL `created_at < ?`：`created_at` 存在两种历史格式，
    字符串比较在"同一天、晚于 cutoff 时刻"的旧格式行上会误判为超龄（实测：
    ``'2026-10-13 05:41:24' < '2026-10-13T02:41:24+00:00'`` 为 True，而该行其实是 3 小时后创建的）。
    prune 是删除操作，宁可多写几行代码也不能误删。
    """
    # 用位置索引取列（0=rowid, 1=created_at）：本函数不依赖调用方是否设了 row_factory，
    # 传进来的连接可能是裸 sqlite3.connect（`main()` 设了 row_factory，但单测/内嵌调用未必）。
    rows = conn.execute(
        "SELECT rowid, created_at FROM repairs WHERE is_verified = 0 AND COALESCE(hit_count, 0) = 0"
    ).fetchall()
    candidates: list[int] = []
    for row in rows:
        rowid, raw_created = row[0], row[1]
        created = _parse_created_at(raw_created)
        # 解析失败 ≠ 超龄：无法判断年龄就保留（保守口径）
        if created is not None and created < cutoff:
            candidates.append(rowid)
    return candidates


def _select_high_fail_candidates(conn: sqlite3.Connection, min_fail_count: int) -> list[int]:
    """挑出高失效未人审候选行 rowid（表缺 fail_count 列时安全返回空）。"""
    if "fail_count" not in _table_columns(conn, "repairs"):
        return []
    fail_rows = conn.execute(
        "SELECT rowid FROM repairs WHERE is_verified = 0 AND COALESCE(fail_count, 0) >= ?",
        (int(min_fail_count),),
    ).fetchall()
    return [int(row[0]) for row in fail_rows]


def prune_stale(
    conn: sqlite3.Connection,
    *,
    older_than_days: int,
    apply: bool,
    min_fail_count: int | None = None,
) -> dict:
    """删除「未人审 + 从未命中 + 超过 N 天」的案例；可选并入「未人审 + fail_count >= M」。

    保护口径：`is_verified=1`（人审过的）**永不**自动删除；常规超龄分支亦保护 `hit_count>0`，
    仅当显式指定 `min_fail_count` 时才将高失效未人审案例纳入清理。
    写模式在显式 `BEGIN IMMEDIATE` 事务内执行带二次条件守卫的 DELETE，防并发 TOCTOU 误删。
    """
    conn = _ensure_row_factory(conn)
    cutoff_dt = datetime.now(timezone.utc) - timedelta(days=older_than_days)
    cutoff = cutoff_dt.isoformat(timespec="seconds")
    if not _table_exists(conn, "repairs"):
        return {
            "candidates": 0,
            "cutoff": cutoff,
            "applied": False,
            "min_fail_count": min_fail_count,
        }

    use_fail_branch = min_fail_count is not None and min_fail_count >= 1
    if not apply:
        age_rowids = _select_prune_candidates(conn, cutoff_dt)
        fail_rowids = (
            _select_high_fail_candidates(conn, int(min_fail_count))
            if use_fail_branch and min_fail_count is not None
            else []
        )
        all_rowids = set(age_rowids) | set(fail_rowids)
        return {
            "candidates": len(all_rowids),
            "cutoff": cutoff,
            "applied": False,
            "min_fail_count": min_fail_count,
        }

    deleted = 0
    with _write_tx(conn):
        age_rowids = sorted(_select_prune_candidates(conn, cutoff_dt))
        fail_rowids = (
            sorted(_select_high_fail_candidates(conn, int(min_fail_count)))
            if use_fail_branch and min_fail_count is not None
            else []
        )
        all_rowids = set(age_rowids) | set(fail_rowids)
        if age_rowids:
            cur = conn.executemany(
                "DELETE FROM repairs WHERE rowid = ?"
                " AND is_verified = 0 AND COALESCE(hit_count, 0) = 0",
                [(rid,) for rid in age_rowids],
            )
            if cur.rowcount is not None and cur.rowcount > 0:
                deleted += cur.rowcount
        if fail_rowids and min_fail_count is not None:
            cur = conn.executemany(
                "DELETE FROM repairs WHERE rowid = ?"
                " AND is_verified = 0 AND COALESCE(fail_count, 0) >= ?",
                [(rid, int(min_fail_count)) for rid in fail_rowids],
            )
            if cur.rowcount is not None and cur.rowcount > 0:
                deleted += cur.rowcount
    return {
        "candidates": len(all_rowids),
        "deleted": deleted,
        "cutoff": cutoff,
        "applied": bool(deleted > 0),
        "min_fail_count": min_fail_count,
    }


# ---------------------------------------------------------------------------
# 去重
# ---------------------------------------------------------------------------


def find_duplicates(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """按 upsert 键分组，返回存在多行的组（含行数与将被保留的 rowid；支持 4 列含 frame_chain）。"""
    conn = _ensure_row_factory(conn)
    if not _table_exists(conn, "repairs"):
        return []
    has_fc = "frame_chain" in _table_columns(conn, "repairs")
    fc_select = "COALESCE(frame_chain, '') AS fc," if has_fc else "'' AS fc,"
    fc_where = " AND COALESCE(r2.frame_chain, '') = COALESCE(r.frame_chain, '')" if has_fc else ""
    fc_group = ", COALESCE(frame_chain, '')" if has_fc else ""
    return conn.execute(
        f"""SELECT original_selector, new_selector, {_DEDUPE_GROUP} AS fp, {fc_select} COUNT(*) AS n,
                   MIN(rowid) AS first_rowid,
                   (SELECT rowid FROM repairs r2
                     WHERE r2.original_selector = r.original_selector
                       AND r2.new_selector = r.new_selector
                       AND COALESCE(r2.dom_fingerprint, '') = COALESCE(r.dom_fingerprint, '')
                       {fc_where}
                     ORDER BY r2.is_verified DESC, COALESCE(r2.hit_count, 0) DESC, r2.rowid ASC
                     LIMIT 1) AS keep_rowid
            FROM repairs r
            GROUP BY original_selector, new_selector, {_DEDUPE_GROUP}{fc_group}
            HAVING COUNT(*) > 1
            ORDER BY n DESC"""  # noqa: S608 - 常量片段，无外部输入
    ).fetchall()


def dedupe(conn: sqlite3.Connection, *, apply: bool) -> dict:
    """同键多行合并到一行（保留哪一行见 `find_duplicates` 的保留策略）。

    写模式将查重与删除置于同一 `BEGIN IMMEDIATE` 事务内，避免并发修改造成误删。
    """
    conn = _ensure_row_factory(conn)
    if not _table_exists(conn, "repairs"):
        return {"groups": 0, "removable": 0, "applied": False}
    if not apply:
        groups = find_duplicates(conn)
        removable = sum(row["n"] - 1 for row in groups)
        return {"groups": len(groups), "removable": removable, "applied": False}

    with _write_tx(conn):
        groups = find_duplicates(conn)
        removable = sum(row["n"] - 1 for row in groups)
        has_fc = "frame_chain" in _table_columns(conn, "repairs")
        if removable:
            for row in groups:
                if has_fc:
                    conn.execute(
                        f"""DELETE FROM repairs
                            WHERE original_selector = ? AND new_selector = ?
                              AND {_DEDUPE_GROUP} = ? AND COALESCE(frame_chain, '') = ?
                              AND rowid != ?""",  # noqa: S608
                        (
                            row["original_selector"],
                            row["new_selector"],
                            row["fp"],
                            row["fc"],
                            row["keep_rowid"],
                        ),
                    )
                else:
                    conn.execute(
                        f"""DELETE FROM repairs
                            WHERE original_selector = ? AND new_selector = ?
                              AND {_DEDUPE_GROUP} = ? AND rowid != ?""",  # noqa: S608
                        (
                            row["original_selector"],
                            row["new_selector"],
                            row["fp"],
                            row["keep_rowid"],
                        ),
                    )
    return {"groups": len(groups), "removable": removable, "applied": bool(removable)}


# ---------------------------------------------------------------------------
# 导出
# ---------------------------------------------------------------------------

_EXPORT_COLUMNS: tuple[str, ...] = (
    "original_selector",
    "new_selector",
    "strategy",
    "confidence",
    "page_url",
    "dom_fingerprint",
    "page_fingerprint",
    "repair_key",
    "semantic_text",
    "embedding",
    "embedding_version",
    "hit_count",
    "last_hit_at",
    "is_verified",
    "created_at",
    "fail_count",
    "last_fail_at",
    "locator_kind",
    "frame_chain",
)


def export_cases(conn: sqlite3.Connection) -> list[dict]:
    """导出全部案例为 JSON 友好结构（向量 BLOB 转十六进制，便于跨环境对比）。

    `_ensure_row_factory` 必填：`dict(row)` 只有在 `sqlite3.Row` 下才按列名映射；
    裸连接拿到的是 tuple，会抛 `ValueError: dictionary update sequence element #2 ...`。
    """
    conn = _ensure_row_factory(conn)
    if not _table_exists(conn, "repairs"):
        return []
    existing = {row["name"] for row in conn.execute("PRAGMA table_info(repairs)")}
    cols = [col for col in _EXPORT_COLUMNS if col in existing]
    if not cols:
        return []
    rows = conn.execute(f"SELECT {', '.join(cols)} FROM repairs ORDER BY rowid").fetchall()
    exported: list[dict] = []
    for row in rows:
        item = dict(row)
        raw_vec = item.get("embedding")
        if isinstance(raw_vec, (bytes, bytearray, memoryview)):
            item["embedding"] = bytes(raw_vec).hex()
        exported.append(item)
    return exported


# ---------------------------------------------------------------------------
# 健康维护（完整性校验 / 空间回收）
# ---------------------------------------------------------------------------


def integrity_check(conn: sqlite3.Connection) -> dict:
    """只读执行 SQLite `PRAGMA integrity_check`，返回完整性状态与诊断信息。"""
    rows = [str(row[0]) for row in conn.execute("PRAGMA integrity_check").fetchall()]
    return {"ok": rows == ["ok"], "messages": rows}


def vacuum_db(conn: sqlite3.Connection, *, apply: bool) -> dict:
    """查看空闲页并可选执行 `VACUUM` 回收空间（默认 dry-run，需 `--apply` 才真执行）。"""
    page_size = int(conn.execute("PRAGMA page_size").fetchone()[0] or 0)
    page_count_before = int(conn.execute("PRAGMA page_count").fetchone()[0] or 0)
    freelist_before = int(conn.execute("PRAGMA freelist_count").fetchone()[0] or 0)
    size_before = page_count_before * page_size
    reclaimable_bytes = freelist_before * page_size
    if not apply:
        return {
            "applied": False,
            "size_before": size_before,
            "size_after": size_before,
            "freelist_pages": freelist_before,
            "reclaimable_bytes": reclaimable_bytes,
        }
    if conn.in_transaction:
        conn.execute("COMMIT")
    conn.execute("VACUUM")
    page_count_after = int(conn.execute("PRAGMA page_count").fetchone()[0] or 0)
    freelist_after = int(conn.execute("PRAGMA freelist_count").fetchone()[0] or 0)
    size_after = page_count_after * page_size
    return {
        "applied": True,
        "size_before": size_before,
        "size_after": size_after,
        "freelist_pages": freelist_after,
        "reclaimable_bytes": max(0, size_before - size_after),
    }


# ---------------------------------------------------------------------------
# 向量重编码（WAL 并发安全短事务）
# ---------------------------------------------------------------------------


def _probe_reindex_candidates_readonly(
    db_path: str | Path,
    target_version: str,
    *,
    busy_timeout_ms: int = 5000,
) -> dict[str, int]:
    """dry-run 预览专用只读探测：绝不触发建库、WAL 改写或 schema 迁移。"""
    conn = _connect(db_path, readonly=True)
    try:
        conn.execute(f"PRAGMA busy_timeout = {int(busy_timeout_ms)}")
        if not _table_exists(conn, "repairs"):
            return {}
        cols = _table_columns(conn, "repairs")
        if "semantic_text" not in cols:
            return {}
        if "embedding_version" in cols:
            version_rows = conn.execute(
                "SELECT COALESCE(embedding_version, '(none)') AS ver, COUNT(*) AS n"
                " FROM repairs"
                " WHERE semantic_text IS NOT NULL AND TRIM(semantic_text) != ''"
                "   AND COALESCE(embedding_version, '') != ?"
                " GROUP BY COALESCE(embedding_version, '(none)')",
                (target_version,),
            ).fetchall()
            return {row["ver"]: int(row["n"]) for row in version_rows}
        cnt = int(
            conn.execute(
                "SELECT COUNT(*) FROM repairs"
                " WHERE semantic_text IS NOT NULL AND TRIM(semantic_text) != ''"
            ).fetchone()[0]
        )
        return {"(none)": cnt} if cnt > 0 else {}
    finally:
        conn.close()


def reindex_embeddings(
    db_path: str | Path,
    embedding: EmbeddingClient,
    *,
    batch_size: int = 200,
    apply: bool = False,
    busy_timeout_ms: int = 5000,
) -> dict:
    """按「事务外 200 条/批算向量 + BEGIN IMMEDIATE 短事务写入」升级历史案例 embedding。

    - dry-run（`apply=False`）走纯只读连接探测表/列，绝不触发 `SqliteKnowledgeStore` 建库或迁移写入；
    - 仅依赖 SQLite 原生 WAL + `PRAGMA busy_timeout = 5000` 排锁，无应用层重试循环；
    - 在线并发读库 `find_semantic` 按 `embedding_version` 分桶过滤，重索引期间读写零混算。
    """
    if batch_size < 1:
        raise ValueError(f"batch_size 必须 >= 1: {batch_size}")

    target_version = embedding.embedding_version
    if not apply:
        by_old_version = _probe_reindex_candidates_readonly(
            db_path, target_version, busy_timeout_ms=busy_timeout_ms
        )
        return {
            "target_version": target_version,
            "candidates": sum(by_old_version.values()),
            "updated": 0,
            "skipped": 0,
            "batches": 0,
            "applied": False,
            "by_old_version": by_old_version,
        }

    # 写模式：先确保库已完成迁移并开启 WAL
    store = SqliteKnowledgeStore(str(db_path))
    store.close()

    conn = sqlite3.connect(
        str(db_path),
        timeout=max(5.0, busy_timeout_ms / 1000.0),
        isolation_level=None,
    )
    conn.row_factory = sqlite3.Row
    try:
        conn.execute(f"PRAGMA busy_timeout = {int(busy_timeout_ms)}")
        conn.execute("PRAGMA journal_mode = WAL")

        version_rows = conn.execute(
            "SELECT COALESCE(embedding_version, '(none)') AS ver, COUNT(*) AS n"
            " FROM repairs"
            " WHERE semantic_text IS NOT NULL AND TRIM(semantic_text) != ''"
            "   AND COALESCE(embedding_version, '') != ?"
            " GROUP BY COALESCE(embedding_version, '(none)')",
            (target_version,),
        ).fetchall()
        by_old_version = {row["ver"]: int(row["n"]) for row in version_rows}
        candidates = sum(by_old_version.values())
        if not apply or candidates == 0:
            return {
                "target_version": target_version,
                "candidates": candidates,
                "updated": 0,
                "skipped": 0,
                "batches": 0,
                "applied": False,
                "by_old_version": by_old_version,
            }

        last_rowid = 0
        updated = 0
        skipped = 0
        batches = 0
        while True:
            rows = conn.execute(
                "SELECT rowid AS _rid, semantic_text FROM repairs"
                " WHERE rowid > ? AND semantic_text IS NOT NULL AND TRIM(semantic_text) != ''"
                "   AND COALESCE(embedding_version, '') != ?"
                " ORDER BY rowid LIMIT ?",
                (last_rowid, target_version, int(batch_size)),
            ).fetchall()
            if not rows:
                break
            last_rowid = int(rows[-1]["_rid"])
            texts = [str(row["semantic_text"]) for row in rows]
            vectors = embedding.embed_many(texts)
            updates: list[tuple[bytes, str, int, str, str]] = []
            for row, vec in zip(rows, vectors, strict=False):
                if embedding.is_comparable(vec):
                    updates.append(
                        (
                            vec,
                            target_version,
                            int(row["_rid"]),
                            str(row["semantic_text"]),
                            target_version,
                        )
                    )
                else:
                    skipped += 1
            if updates:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    # 乐观并发锁：仅当 semantic_text 未被并发进程篡改且版本仍旧时才覆盖（防 Lost Update）
                    cur = conn.executemany(
                        "UPDATE repairs SET embedding = ?, embedding_version = ?"
                        " WHERE rowid = ? AND semantic_text = ?"
                        "   AND COALESCE(embedding_version, '') != ?",
                        updates,
                    )
                    conn.execute("COMMIT")
                except BaseException:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    raise
                updated += (
                    cur.rowcount if cur.rowcount is not None and cur.rowcount >= 0 else len(updates)
                )
            batches += 1

        return {
            "target_version": target_version,
            "candidates": candidates,
            "updated": updated,
            "skipped": skipped,
            "batches": batches,
            "applied": True,
            "by_old_version": by_old_version,
        }
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="知识库运维（统计 / 清理 / 去重 / 导出 / 重编码）")
    parser.add_argument("--db", default=None, help="知识库路径（默认取 settings.knowledge.path）")
    parser.add_argument("--stats", action="store_true", help="显示统计（只读）")
    parser.add_argument("--prune", action="store_true", help="清理失效案例（默认仅预览）")
    parser.add_argument(
        "--older-than", type=int, default=30, help="--prune 的年龄门槛（天，默认 30）"
    )
    parser.add_argument(
        "--min-fail-count",
        type=int,
        default=None,
        help="--prune 可选高失效门槛：额外清理未人审且 fail_count >= N 的案例",
    )
    parser.add_argument("--dedupe", action="store_true", help="按 upsert 键去重（默认仅预览）")
    parser.add_argument("--export", default=None, help="导出为 JSON 文件路径")
    parser.add_argument(
        "--integrity-check",
        action="store_true",
        help="执行 SQLite PRAGMA integrity_check 完整性校验（只读）",
    )
    parser.add_argument(
        "--vacuum",
        action="store_true",
        help="回收 SQLite 空闲页空间（默认仅预览，加 --apply 才真执行 VACUUM）",
    )
    parser.add_argument("--reindex", action="store_true", help="按目标向量后端分批重编码历史案例")
    parser.add_argument(
        "--batch-size", type=int, default=200, help="--reindex 每批重编码条数（默认 200）"
    )
    parser.add_argument(
        "--embedding",
        choices=["ngram", "fastembed"],
        default=None,
        help="--reindex 目标向量后端（缺省取 settings.embedding.method）",
    )
    parser.add_argument("--model-name", default=None, help="--reindex fastembed 模型名覆写")
    parser.add_argument("--cache-dir", default=None, help="--reindex fastembed 缓存目录覆写")
    parser.add_argument(
        "--local-files-only",
        action="store_true",
        help="--reindex fastembed 强制仅用本地缓存（不联网）",
    )
    parser.add_argument("--apply", action="store_true", help="真正执行写操作（默认 dry-run）")
    return parser


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    args = build_parser().parse_args(argv)
    if not any(
        [
            args.stats,
            args.prune,
            args.dedupe,
            args.export,
            args.reindex,
            args.integrity_check,
            args.vacuum,
        ]
    ):
        build_parser().print_help()
        return 1

    settings = load_settings()
    db_path = args.db or settings.knowledge.path
    if not Path(db_path).exists():
        print(f"知识库不存在：{db_path}（先跑一次带自愈的用例）")
        return 1

    if args.reindex:
        if args.batch_size < 1:
            print("--batch-size 必须 >= 1")
            return 1
        target_method = args.embedding or settings.embedding.method
        if args.apply and args.embedding and args.embedding != settings.embedding.method:
            msg = (
                f"WARNING: --reindex --embedding {args.embedding!r} 与当前配置 "
                f"settings.embedding.method={settings.embedding.method!r} 不一致，"
                "重编码后请同步更新 config/settings.yaml，避免运行时按旧版本分桶读不到新向量。"
            )
            logger.warning(msg)
            print(msg)
        reindex_settings = Settings.model_validate(settings.model_dump())
        reindex_settings.embedding.enabled = True
        reindex_settings.embedding.method = target_method
        if args.model_name:
            reindex_settings.embedding.model_name = args.model_name
        if args.cache_dir:
            reindex_settings.embedding.cache_dir = args.cache_dir
        if args.local_files_only:
            reindex_settings.embedding.local_files_only = True
        try:
            embedding = get_embedding_for_settings(reindex_settings, allow_fallback=False)
        except Exception as exc:  # noqa: BLE001
            print(f"向量后端不可用：{exc}")
            return 1
        if embedding is None:
            print("向量后端不可用（embedding 未启用或缺少 numpy）")
            return 1
        res = reindex_embeddings(
            db_path,
            embedding,
            batch_size=args.batch_size,
            apply=args.apply,
        )
        verb = "已重编码" if res["applied"] else "将重编码"
        print(
            f"{verb} {res['updated'] if res['applied'] else res['candidates']} / "
            f"{res['candidates']} 条至 {res['target_version']}"
            f"（批次={res['batches']}，跳过不可比较={res['skipped']}）"
            + ("" if args.apply else "；加 --apply 才真写库")
        )

    if not any(
        [args.stats, args.prune, args.dedupe, args.export, args.integrity_check, args.vacuum]
    ):
        return 0

    needs_write = bool(args.apply and (args.prune or args.dedupe or args.vacuum))
    conn = _connect(db_path, readonly=not needs_write)
    try:
        if args.integrity_check:
            chk = integrity_check(conn)
            if chk["ok"]:
                print("数据库完整性校验通过（PRAGMA integrity_check = ok）")
            else:
                print(f"数据库完整性校验失败：{'; '.join(chk['messages'])}")
                return 1

        if args.stats:
            print(render_stats(collect_stats(conn)))

        if args.prune:
            if args.older_than < 0:
                print("--older-than 不能为负")
                return 1
            if args.min_fail_count is not None and args.min_fail_count < 1:
                print("--min-fail-count 必须 >= 1")
                return 1
            result = prune_stale(
                conn,
                older_than_days=args.older_than,
                apply=args.apply,
                min_fail_count=args.min_fail_count,
            )
            verb = "已删除" if result["applied"] else "将删除"
            count_val = (
                result.get("deleted", result["candidates"])
                if result["applied"]
                else result["candidates"]
            )
            extra = (
                f" 或未人审且 fail_count>={result['min_fail_count']}"
                if result["min_fail_count"] is not None
                else ""
            )
            print(
                f"{verb} {count_val} 条（未人审 + 从未命中 + 早于 {result['cutoff']}{extra}）"
                + ("" if args.apply else "；加 --apply 才真删")
            )

        if args.dedupe:
            result = dedupe(conn, apply=args.apply)
            verb = "已删除" if result["applied"] else "将删除"
            print(
                f"{verb} {result['removable']} 条重复（涉及 {result['groups']} 组 upsert 键）"
                + ("" if args.apply else "；加 --apply 才真删")
            )

        if args.vacuum:
            vres = vacuum_db(conn, apply=args.apply)
            if vres["applied"]:
                print(
                    f"已完成 VACUUM：体积 {vres['size_before']} B → {vres['size_after']} B"
                    f"（回收 {vres['reclaimable_bytes']} B）"
                )
            else:
                print(
                    f"将执行 VACUUM：当前体积 {vres['size_before']} B，"
                    f"空闲页 {vres['freelist_pages']}（约可回收 {vres['reclaimable_bytes']} B）；"
                    "加 --apply 才真执行"
                )

        if args.export:
            cases = export_cases(conn)
            _atomic_write_text(Path(args.export), json.dumps(cases, ensure_ascii=False, indent=2))
            print(f"已导出 {len(cases)} 条案例到 {args.export}")
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
