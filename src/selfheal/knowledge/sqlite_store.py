# -*- coding: utf-8 -*-
# 本项目统一使用 UTF-8（无 BOM）编码。
"""SQLite 知识库后端（stdlib sqlite3 + numpy 向量）。

持久化修复案例与弹窗特征，重启后仍可命中复用（"越用越聪明"）。
语义化检索：
- L1：find_by_repair_key 按确定性 repair_key 精确命中（硬短路）。
- L3：find_semantic 按 page_fingerprint 分桶 → 桶内 numpy 余弦（向量存 BLOB，避免 JSON 反序列化瓶颈）。
- 防污染：hit_count/last_hit_at 递增、is_verified 标记（人工审核）。
"""

from __future__ import annotations

import logging
import math
import random
import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from selfheal.contracts import format_frame_chain
from selfheal.knowledge.base import (
    normalize_non_neg_int,
    normalize_utc_iso,
    utc_now_iso,
    utc_now_iso_if_missing,
)
from selfheal.knowledge.schema import CaseRef, PopupFeature, RepairCase, RepairQuery

logger = logging.getLogger(__name__)

# 阶段 5 知识库 schema 版本：user_version 2 → 3（新增 frame_chain 并升级 idx_repairs_unique 为 4 列唯一索引）。
SCHEMA_VERSION = 3

_TABLE_DDL: tuple[str, ...] = (
    """CREATE TABLE IF NOT EXISTS repairs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    original_selector TEXT NOT NULL,
    new_selector TEXT NOT NULL,
    strategy TEXT,
    confidence REAL,
    page_url TEXT,
    dom_fingerprint TEXT DEFAULT '',
    page_fingerprint TEXT,
    repair_key TEXT,
    semantic_text TEXT,
    embedding BLOB,
    embedding_version TEXT,
    hit_count INTEGER DEFAULT 0,
    last_hit_at TEXT,
    is_verified INTEGER DEFAULT 0,
    created_at TEXT,
    fail_count INTEGER DEFAULT 0,
    last_fail_at TEXT,
    locator_kind TEXT DEFAULT 'css',
    frame_chain TEXT DEFAULT ''
)""",
    """CREATE TABLE IF NOT EXISTS popups (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    signature TEXT NOT NULL,
    dismiss_selector TEXT NOT NULL,
    category TEXT DEFAULT 'generic'
)""",
)
# 保留 _SCHEMA 字符串供既有单元测试与诊断脚本使用；__init__ 内部严禁调用 executescript()。
_SCHEMA = ";\n".join(_TABLE_DDL) + ";\n"

# 索引在迁移之后统一创建：旧库缺列时 CREATE INDEX 会直接抛 OperationalError
_INDEX_DDL: tuple[str, ...] = (
    "CREATE INDEX IF NOT EXISTS idx_repairs_selector ON repairs(original_selector)",
    "CREATE INDEX IF NOT EXISTS idx_repairs_key ON repairs(repair_key)",
    "CREATE INDEX IF NOT EXISTS idx_repairs_semantic ON repairs(page_fingerprint, embedding_version, frame_chain)",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_repairs_unique ON repairs(original_selector, new_selector, dom_fingerprint, frame_chain)",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_popups_signature ON popups(signature)",
)
_INDEXES = ";\n".join(_INDEX_DDL) + ";\n"

# 旧库平滑迁移——早期创建的持久库缺列时逐列补齐（ALTER TABLE ADD COLUMN），
# 而不是让建索引直接炸掉整个会话（fixture 阶段报错且无降级）。补列后旧数据原样保留。
_REPAIR_COLUMNS: dict[str, str] = {
    "strategy": "TEXT",
    "confidence": "REAL",
    "page_url": "TEXT",
    "dom_fingerprint": "TEXT",
    "page_fingerprint": "TEXT",
    "repair_key": "TEXT",
    "semantic_text": "TEXT",
    "embedding": "BLOB",
    "embedding_version": "TEXT",
    "hit_count": "INTEGER DEFAULT 0",
    "last_hit_at": "TEXT",
    "is_verified": "INTEGER DEFAULT 0",
    "created_at": "TEXT",
    "fail_count": "INTEGER DEFAULT 0",
    "last_fail_at": "TEXT",
    "locator_kind": "TEXT DEFAULT 'css'",
    "frame_chain": "TEXT DEFAULT ''",
}
_POPUP_COLUMNS: dict[str, str] = {
    "dismiss_selector": "TEXT",
    "category": "TEXT DEFAULT 'generic'",
}


def _normalize_confidence(value: float | None) -> float:
    """confidence 的 NULL / 负值归一（写侧与读侧共用同一函数）。

    - ``NULL``（旧库 ALTER 补列 / 手改库）→ ``0.0``：与内存端"未给值即 0.0"一致；
    - 负值（脏数据）→ ``0.0``：否则 SQLite ``ORDER BY confidence DESC`` 会把它排到有效
      候选（含 NULL 归零行）之后，与内存端按真实值排序的结果不一致；
    - 非数值（手改库塞文本）→ ``0.0``，避免 ``float``/比较抛错污染整条检索路径；
    - **``> 1.0`` 刻意不动**：越上界属"无效置信度"，由消费者 fail-closed 拒绝
      （``agent/fix_generator.lookup_knowledge`` 的 ``0.0 <= conf <= 1.0`` 门槛）；在此夹取
      成 1.0 会把脏值洗成合法值、静默绕过该门槛（不允许静默掩盖）。

    归一动作在值确实被改动时记 debug（不静默，便于回溯上游写入）。
    """
    try:
        numeric = float(value) if value is not None else 0.0
    except (TypeError, ValueError):
        logger.debug("confidence 非数值，按 0.0 处理: %r", value)
        return 0.0
    normalized = max(0.0, numeric)
    if normalized != numeric:
        logger.debug("confidence 负值归一: %r -> %s", value, normalized)
    return normalized


def _existing_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    """读表现有列名（PRAGMA table_info）。"""
    return {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}


@dataclass(frozen=True)
class MigrationReport:
    """一次 ``_migrate_legacy_tables`` 的审计结果（忽略项单独记账，不进 ``added``）。

    - ``added``：**本进程**实际补上的列（``table.column``），决定是否 warning；
    - ``ignored``：因多进程竞态（``duplicate column name``，另一进程在"读列 → ALTER"窗口内
      已补同名列）被忽略的列。本进程没补列，因此**不计入 ``added``**、不触发"有补列才
      warning"的语义；但必须可审计——否则该场景只在 info 级留痕，事后无法从返回值判断
      "迁移到底发生了什么"。
    """

    added: list[str]
    ignored: list[str]


def _migrate_legacy_tables(conn: sqlite3.Connection) -> MigrationReport:
    """旧库缺列补齐；返回 :class:`MigrationReport`（补了哪些列 + 哪些列因竞态被忽略）。

    ALTER 是 check-then-act，多进程首次升级会撞车（另一进程已补同名列）——
    ``duplicate column name`` 视为竞态已解决，忽略该列继续；其它 OperationalError
    原样上抛（真实迁移故障不得被吞掉）。

    被忽略的列进 ``report.ignored`` 并逐条记 info（本进程未补列，故不计入 ``added``，
    不改变"有补列或有去重才 warning"的既有语义）；调用方可据此区分"无缺列"与
    "缺列已被别的进程补齐"两种都为空 ``added`` 的情形。
    """
    added: list[str] = []
    ignored: list[str] = []
    for table, wanted in (("repairs", _REPAIR_COLUMNS), ("popups", _POPUP_COLUMNS)):
        existing = _existing_columns(conn, table)
        for name, decl in wanted.items():
            if name in existing:
                continue
            try:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
            except sqlite3.OperationalError as exc:
                if "duplicate column name" not in str(exc).lower():
                    raise
                # 竞态：另一进程在"读列 → ALTER"窗口内已补上该列；不计入 added（本进程没补），
                # 但计入 ignored 供审计
                ignored.append(f"{table}.{name}")
                logger.info("迁移竞态：%s.%s 已由其它进程补齐，跳过", table, name)
                continue
            added.append(f"{table}.{name}")
    return MigrationReport(added=added, ignored=ignored)


def _has_duplicate_rows(conn: sqlite3.Connection, table: str, keys: str) -> bool:
    """探测表内是否存在按键重复的行（GROUP BY … HAVING COUNT(*) > 1 LIMIT 1）。

    先探测再删除——新库 / 已去重库不执行全表 DELETE，避免每次构造都拿写锁。

    ``keys`` 里需要把可空指纹折叠：SQLite 的 GROUP BY 把每个 ``NULL`` 视为独立组，
    旧库遗留的 ``dom_fingerprint IS NULL`` 行**永远探测不到重复**（写侧虽已归一成 ``""``，
    但历史行仍是 NULL）→ 每写一次就多一行、无界增长。调用方因此传
    ``COALESCE(dom_fingerprint, '')`` 形式的分组键。
    """
    row = conn.execute(
        f"SELECT 1 FROM {table} GROUP BY {keys} HAVING COUNT(*) > 1 LIMIT 1"
    ).fetchone()
    return row is not None


# 各表的「重复判定键」与「保留优先级」——**与写侧 upsert 键严格一致**，且可空列用
# COALESCE 折叠：
# - repairs: UNIQUE(original_selector, new_selector, dom_fingerprint)，dom_fingerprint 写侧
#   归一 None→""，历史 NULL 行也必须折进同一组，否则既不受唯一索引约束（NULL≠NULL）也
#   不会被去重探测看到；
# - popups: UNIQUE(signature)，没有 is_verified / hit_count 列，保留优先级只能按 rowid。
#
# 保留优先级（repairs）：人审 > 命中次数 > 最早写入（rowid 最小）。与
# `scripts/knowledge_admin.find_duplicates` **同一口径**——两处曾各写一套，store 打开时
# 那套按 MIN(rowid) 硬删，会把 is_verified / hit_count 所在行删掉、只留未审未命中的，
# 直接瓦解 L3 的信任来源（人审标记丢失 → 原本能自动采纳的案例退化为需重新人审）。
_DEDUPE_RULES: tuple[tuple[str, str, str], ...] = (
    (
        "repairs",
        "original_selector, new_selector, COALESCE(dom_fingerprint, ''), COALESCE(frame_chain, '')",
        "CASE WHEN is_verified THEN 1 ELSE 0 END DESC, COALESCE(hit_count, 0) DESC, rowid ASC",
    ),
    ("popups", "signature", "rowid ASC"),
)


def _dedupe_legacy_rows(conn: sqlite3.Connection) -> int:
    """建 UNIQUE 索引前清除历史重复行（按各表保留优先级）；返回清除的行数。

    仅历史库需要：新库写入路径本身按唯一键 upsert，不会产生重复行，因此先用
    ``_has_duplicate_rows`` 探测，无重复直接返回 0、不执行 DELETE。
    """
    removed = 0
    for table, keys, keep_order in _DEDUPE_RULES:
        if not _has_duplicate_rows(conn, table, keys):
            continue
        cur = conn.execute(
            f"DELETE FROM {table} WHERE rowid NOT IN"
            f" (SELECT keep.rowid FROM (SELECT rowid, ROW_NUMBER() OVER"
            f"   (PARTITION BY {keys} ORDER BY {keep_order}) AS rn FROM {table}) keep"
            f"  WHERE keep.rn = 1)"
        )
        removed += max(cur.rowcount, 0)
    return removed


def _normalize_utc_iso(raw: str | None, field: str) -> str | None:
    """时间字段归一为 UTC ISO 串（委托 knowledge.base.normalize_utc_iso 保证双端一致）。"""
    return normalize_utc_iso(raw, field, log=logger)


def _normalize_legacy_null_fingerprints(conn: sqlite3.Connection) -> int:
    """迁移期将历史 dom_fingerprint IS NULL 归一为 ''，与 idx_repairs_unique 及 CaseRef 对齐。"""
    has_null = conn.execute(
        "SELECT 1 FROM repairs WHERE dom_fingerprint IS NULL LIMIT 1"
    ).fetchone()
    if has_null is None:
        return 0
    cur = conn.execute("UPDATE repairs SET dom_fingerprint = '' WHERE dom_fingerprint IS NULL")
    return max(cur.rowcount, 0)


def _normalize_legacy_null_frame_chains(conn: sqlite3.Connection) -> int:
    """迁移期将历史 frame_chain IS NULL 归一为 ''，确保主 frame 唯一键与隔离过滤一致。"""
    has_null = conn.execute("SELECT 1 FROM repairs WHERE frame_chain IS NULL LIMIT 1").fetchone()
    if has_null is None:
        return 0
    cur = conn.execute("UPDATE repairs SET frame_chain = '' WHERE frame_chain IS NULL")
    return max(cur.rowcount, 0)


def _is_memory_path(path: str) -> bool:
    low = str(path).strip().lower()
    return low == ":memory:" or "mode=memory" in low


def _enable_wal_mode(conn: sqlite3.Connection, path: str, *, max_attempts: int = 5) -> str:
    """在事务外开启 busy_timeout 与 WAL；对首次从 DELETE 切 WAL 的短暂锁冲突做短退避重试。

    注意：SQLite 对 `:memory:` 库执行 `PRAGMA journal_mode = WAL` 会返回 `'memory'`，
    绝不能强断言返回 `'wal'`。
    """
    conn.execute("PRAGMA busy_timeout = 30000")
    last_exc: sqlite3.OperationalError | None = None
    for attempt in range(max_attempts):
        try:
            row = conn.execute("PRAGMA journal_mode = WAL").fetchone()
            mode = str(row[0]).lower() if row else ""
            if not _is_memory_path(path):
                if mode == "wal":
                    conn.execute("PRAGMA synchronous = NORMAL")
                elif mode:
                    logger.debug("SQLite journal_mode=%s（path=%s，非 wal）", mode, path)
            return mode
        except sqlite3.OperationalError as exc:
            msg = str(exc).lower()
            if "locked" not in msg and "busy" not in msg:
                raise
            last_exc = exc
            if attempt + 1 >= max_attempts:
                raise
            time.sleep(min(0.2, 0.02 * (2**attempt) + random.uniform(0.0, 0.02)))
    if last_exc is not None:  # pragma: no cover
        raise last_exc
    return ""


class SqliteKnowledgeStore:
    """基于 SQLite 的知识库实现（遵循 KnowledgeBackend 接口）。

    :attr:`last_migration_report`：本次打开（``__init__``）的 :class:`MigrationReport` 快照，
    供排查"旧库到底补了哪些列 / 哪些列因竞态被忽略"（日志之外的可编程审计入口）。
    """

    last_migration_report: MigrationReport

    def __init__(self, path: str):
        self._path = path
        stripped = str(path).strip()
        is_uri = stripped.startswith("file:")
        if not _is_memory_path(path) and not is_uri:
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        # 显式事务控制（isolation_level=None）：消除 sqlite3 隐式 DDL 提交歧义，
        # 全类写操作统一走 `_write_tx()`（显式 BEGIN IMMEDIATE / COMMIT / ROLLBACK）；
        # 对 `file:...` 显式开启 uri=True，避免被当成字面文件名落盘。
        connect_target = stripped if is_uri else path
        self._conn = sqlite3.connect(connect_target, timeout=30, isolation_level=None, uri=is_uri)
        migration = MigrationReport(added=[], ignored=[])
        deduped = 0
        try:
            self._conn.row_factory = sqlite3.Row
            _enable_wal_mode(self._conn, path)
            current_ver = int(self._conn.execute("PRAGMA user_version").fetchone()[0])
            if current_ver >= SCHEMA_VERSION:
                if current_ver > SCHEMA_VERSION:
                    logger.warning(
                        "知识库 schema 版本高于当前代码支持（db_version=%d > supported=%d, path=%s），"
                        "跳过迁移按兼容快路径打开",
                        current_ver,
                        SCHEMA_VERSION,
                        path,
                    )
                # 零写锁快路径：已升级到最新 schema 版本时直接返回
                self.last_migration_report = migration
                return
            with self._write_tx():
                # 双重检查：若另一进程在我们等待 BEGIN IMMEDIATE 期间已完成升级则跳过
                ver = int(self._conn.execute("PRAGMA user_version").fetchone()[0])
                if ver < SCHEMA_VERSION:
                    for stmt in _TABLE_DDL:
                        self._conn.execute(stmt)
                    migration = _migrate_legacy_tables(self._conn)
                    # 先删不合规的旧索引，再做去重与 NULL 归一，避免旧 3 列唯一索引在
                    # dom_fingerprint NULL→'' 归一阶段触发 IntegrityError。
                    self._ensure_unique_popup_index()
                    self._ensure_unique_repair_index()
                    self._ensure_semantic_index()
                    _normalize_legacy_null_frame_chains(self._conn)
                    deduped = _dedupe_legacy_rows(self._conn)
                    _normalize_legacy_null_fingerprints(self._conn)
                    for idx_stmt in _INDEX_DDL:
                        self._conn.execute(idx_stmt)
                    self._conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            self.last_migration_report = migration
        except BaseException:
            self._conn.close()
            raise
        if migration.added or deduped:
            # 迁移不是静默行为，留下审计日志（补了哪些列、清了几行重复）
            logger.warning(
                "知识库 schema 迁移完成 path=%s 补列=%s 去重行=%s 竞态忽略列=%s",
                path,
                migration.added or "无",
                deduped,
                migration.ignored or "无",
            )
        elif migration.ignored:
            # 只有竞态忽略项时同样记账（不触发 warning：本进程没改任何结构，
            # "有补列或有去重才 warning"的既有语义保持不变），但审计信息不丢
            logger.info(
                "知识库 schema 迁移无本进程改动 path=%s 竞态忽略列=%s", path, migration.ignored
            )

    @contextmanager
    def _write_tx(self) -> Iterator[None]:
        """全类统一写事务边界（isolation_level=None 下显式 BEGIN IMMEDIATE / COMMIT / ROLLBACK）。"""
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            if self._conn.in_transaction:
                self._conn.execute("ROLLBACK")
            raise
        else:
            if self._conn.in_transaction:
                self._conn.execute("COMMIT")

    def _index_meta(self, table: str, index_name: str) -> tuple[bool, list[str]] | None:
        """读取表上指定索引的 `(is_unique, columns)`；索引不存在返回 None。"""
        rows = self._conn.execute(f"PRAGMA index_list({table})").fetchall()
        unique_flag: int | None = None
        for row in rows:
            try:
                name, unique = row["name"], row["unique"]
            except (IndexError, TypeError):
                name, unique = row[1], row[2]
            if name == index_name:
                unique_flag = int(unique)
                break
        if unique_flag is None:
            return None
        info_rows = self._conn.execute(f"PRAGMA index_info({index_name})").fetchall()
        cols: list[str] = []
        for row in info_rows:
            try:
                cols.append(str(row["name"]))
            except (IndexError, TypeError):
                cols.append(str(row[2]))
        return unique_flag == 1, cols

    def _ensure_unique_popup_index(self) -> None:
        """仅在 `idx_popups_signature` 存在且非唯一或列不匹配时 DROP（随后由 `_INDEX_DDL` 重建）。"""
        meta = self._index_meta("popups", "idx_popups_signature")
        if meta is None:
            return
        is_unique, cols = meta
        if not is_unique or cols != ["signature"]:
            self._conn.execute("DROP INDEX IF EXISTS idx_popups_signature")
            logger.info(
                "旧库 idx_popups_signature 不合规（unique=%s cols=%s），已删除待重建（path=%s）",
                is_unique,
                cols,
                self._path,
            )

    def _ensure_unique_repair_index(self) -> None:
        """若旧库 `idx_repairs_unique` 非唯一或列不匹配（如 3 列旧索引），删除待 `_INDEX_DDL` 重建。"""
        meta = self._index_meta("repairs", "idx_repairs_unique")
        if meta is None:
            return
        is_unique, cols = meta
        expected = ["original_selector", "new_selector", "dom_fingerprint", "frame_chain"]
        if not is_unique or cols != expected:
            self._conn.execute("DROP INDEX IF EXISTS idx_repairs_unique")
            logger.info(
                "旧库 idx_repairs_unique 不合规（unique=%s cols=%s），已删除待重建为 4 列唯一索引（path=%s）",
                is_unique,
                cols,
                self._path,
            )

    def _ensure_semantic_index(self) -> None:
        """若旧库 `idx_repairs_semantic` 缺少 `frame_chain` 列，删除待 `_INDEX_DDL` 重建为 3 列索引。"""
        meta = self._index_meta("repairs", "idx_repairs_semantic")
        if meta is None:
            return
        _is_unique, cols = meta
        expected = ["page_fingerprint", "embedding_version", "frame_chain"]
        if cols != expected:
            self._conn.execute("DROP INDEX IF EXISTS idx_repairs_semantic")
            logger.info(
                "旧库 idx_repairs_semantic 仅含 %s，已删除待重建为 3 列索引（path=%s）",
                cols,
                self._path,
            )

    def add_repair(self, case: RepairCase) -> None:
        """沉淀一条修复案例（按 4 列键 (original_selector, new_selector, dom_fingerprint, frame_chain) upsert）。"""
        fp = case.dom_fingerprint or ""
        fc = format_frame_chain(case.frame_chain)
        hit_count = normalize_non_neg_int(case.hit_count)
        last_hit_at = normalize_utc_iso(case.last_hit_at, "last_hit_at", log=logger)
        fail_count = normalize_non_neg_int(case.fail_count)
        last_fail_at = normalize_utc_iso(case.last_fail_at, "last_fail_at", log=logger)
        locator_kind = case.locator_kind or "css"
        with self._write_tx():
            self._conn.execute(
                "INSERT INTO repairs"
                " (original_selector, new_selector, strategy, confidence, page_url, dom_fingerprint,"
                "  page_fingerprint, repair_key, semantic_text, embedding, embedding_version,"
                "  hit_count, last_hit_at, is_verified, created_at, fail_count, last_fail_at,"
                "  locator_kind, frame_chain)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(original_selector, new_selector, dom_fingerprint, frame_chain)"
                # is_verified / hit_count / last_hit_at / created_at 刻意保留原值；
                # page_fingerprint / repair_key / semantic_text / embedding / embedding_version 采用非空保留，
                # 防止二次修复传 None 抹掉已有 L1/L3 索引；
                # 经完整自愈闭环再次通过验证写回时清零 fail_count/last_fail_at，并更新 locator_kind。
                " DO UPDATE SET strategy=excluded.strategy, confidence=excluded.confidence,"
                "               page_url=excluded.page_url,"
                "               page_fingerprint=COALESCE(NULLIF(excluded.page_fingerprint, ''), page_fingerprint),"
                "               repair_key=COALESCE(NULLIF(excluded.repair_key, ''), repair_key),"
                "               semantic_text=COALESCE(NULLIF(excluded.semantic_text, ''), semantic_text),"
                "               embedding=CASE WHEN excluded.embedding IS NOT NULL AND length(excluded.embedding) > 0"
                "                              THEN excluded.embedding ELSE embedding END,"
                "               embedding_version=CASE WHEN excluded.embedding IS NOT NULL AND length(excluded.embedding) > 0"
                "                                      THEN COALESCE(NULLIF(excluded.embedding_version, ''), embedding_version)"
                "                                      ELSE COALESCE(embedding_version, NULLIF(excluded.embedding_version, '')) END,"
                "               fail_count=0, last_fail_at=NULL,"
                "               locator_kind=excluded.locator_kind",
                (
                    case.original_selector,
                    case.new_selector,
                    case.strategy,
                    _normalize_confidence(case.confidence),
                    case.page_url,
                    fp,
                    case.page_fingerprint,
                    case.repair_key,
                    case.semantic_text,
                    case.embedding,
                    case.embedding_version,
                    hit_count,
                    last_hit_at,
                    int(bool(case.is_verified)),
                    utc_now_iso_if_missing(case.created_at),
                    fail_count,
                    last_fail_at,
                    locator_kind,
                    fc,
                ),
            )

    def add_popup(self, feature: PopupFeature) -> None:
        """按 signature upsert——复现弹窗每次成功关闭不再无界追加重复行。

        最新观察胜出（站点改版后关闭定位器随之更新）；依赖 idx_popups_signature 唯一索引。
        """
        with self._write_tx():
            self._conn.execute(
                "INSERT INTO popups (signature, dismiss_selector, category) VALUES (?, ?, ?)"
                " ON CONFLICT(signature) DO UPDATE SET"
                " dismiss_selector=excluded.dismiss_selector, category=excluded.category",
                (feature.signature, feature.dismiss_selector, feature.category),
            )

    def find_repair(
        self,
        original_selector: str,
        dom_fingerprint: str | None = None,
        *,
        frame_chain: str = "",
    ) -> RepairCase | None:
        """（旧知识优先）按原定位器精确匹配，指纹优先、其余按置信度，强制按 frame_chain 隔离。"""
        fc = format_frame_chain(frame_chain)
        rows = self._conn.execute(
            "SELECT * FROM repairs WHERE original_selector = ? AND COALESCE(frame_chain, '') = ?"
            # 排序键用**归一后**的数值（与内存端 `_normalized_case` 同口径）：
            # 排除文本/非数值脏值在 SQLite 亲和性下排到合法数值前面。
            " ORDER BY CASE WHEN typeof(confidence) IN ('real', 'integer')"
            " THEN max(confidence, 0.0) ELSE 0.0 END DESC, rowid ASC",
            (original_selector, fc),
        ).fetchall()
        if not rows:
            return None
        if dom_fingerprint:
            for row in rows:
                if row["dom_fingerprint"] == dom_fingerprint:
                    return self._row_to_repair(row)
        return self._row_to_repair(rows[0])

    def find_by_repair_key(self, repair_key: str, *, frame_chain: str = "") -> RepairCase | None:
        """L1：按确定性 repair_key + frame_chain 精确命中。"""
        if not repair_key:
            return None
        fc = format_frame_chain(frame_chain)
        row = self._conn.execute(
            "SELECT * FROM repairs WHERE repair_key = ? AND COALESCE(frame_chain, '') = ?"
            " ORDER BY CASE WHEN is_verified THEN 1 ELSE 0 END DESC,"
            " CASE WHEN typeof(fail_count) IN ('integer', 'real')"
            " THEN max(CAST(fail_count AS INTEGER), 0) ELSE 0 END ASC,"
            " CASE WHEN typeof(hit_count) IN ('integer', 'real')"
            " THEN max(CAST(hit_count AS INTEGER), 0) ELSE 0 END DESC,"
            " rowid DESC LIMIT 1",
            (repair_key, fc),
        ).fetchone()
        return self._row_to_repair(row) if row else None

    def query(self, q: RepairQuery) -> list[tuple[RepairCase, str]]:
        """按优先级返回候选（L1 精确命中优先，其次旧式 selector+指纹）；严格按 q.frame_chain 隔离。"""
        results: list[tuple[RepairCase, str]] = []
        if q.repair_key:
            case = self.find_by_repair_key(q.repair_key, frame_chain=q.frame_chain)
            if case is not None:
                results.append((case, "l1"))
        legacy = self.find_repair(q.original_selector, q.dom_fingerprint, frame_chain=q.frame_chain)
        if legacy is not None and not any(
            (c.repair_key, c.new_selector) == (legacy.repair_key, legacy.new_selector)
            for c, _s in results
        ):
            results.append((legacy, "legacy"))
        return results

    def find_semantic(
        self,
        query_vec: bytes,
        page_fingerprint: str,
        embedding_version: str,
        k: int = 1,
        threshold: float = 0.75,
        *,
        frame_chain: str = "",
    ) -> list[tuple[RepairCase, float]]:
        """L3：按 (page_fingerprint, embedding_version, frame_chain) 分桶 → 桶内 numpy 向量化余弦。"""
        if not query_vec or len(query_vec) % 4 != 0 or k <= 0 or math.isnan(threshold):
            return []
        import numpy as np

        dtype = np.dtype("<f4")
        qv = np.frombuffer(query_vec, dtype=dtype)
        if not (np.isfinite(qv).all() and np.any(qv != 0.0)):
            return []

        fc = format_frame_chain(frame_chain)
        rows = self._conn.execute(
            "SELECT * FROM repairs WHERE page_fingerprint = ? AND embedding_version = ?"
            " AND frame_chain = ? AND embedding IS NOT NULL"
            " ORDER BY rowid ASC",
            (page_fingerprint, embedding_version, fc),
        ).fetchall()
        if not rows:
            return []
        # 防御脏数据——长度与查询向量不符的行跳过（版本号已含 dim，
        # 此处兜底旧库 / 手改库残留的异维向量，避免 np.stack 直接 ValueError 崩溃）。
        valid = [
            r for r in rows if r["embedding"] is not None and len(r["embedding"]) == len(query_vec)
        ]
        if not valid:
            return []
        matrix = np.stack([np.frombuffer(r["embedding"], dtype=dtype) for r in valid])
        with np.errstate(invalid="ignore", over="ignore"):
            raw_sims = (matrix @ qv).astype(np.float64, copy=False)  # 向量已归一化 → 余弦
        fail_counts = np.fromiter(
            (normalize_non_neg_int(r["fail_count"]) for r in valid),
            dtype=np.float64,
            count=len(valid),
        )
        weights = np.power(0.7, fail_counts)
        eff_sims = raw_sims * weights
        mask = np.isfinite(eff_sims) & (eff_sims >= threshold)
        valid_indices = np.flatnonzero(mask)
        if valid_indices.size == 0:
            return []
        order = valid_indices[np.argsort(-eff_sims[valid_indices], kind="stable")][:k]
        return [(self._row_to_repair(valid[int(idx)]), float(eff_sims[int(idx)])) for idx in order]

    def bump_hit(self, repair_key: str | None) -> None:
        """命中递增（热度 / 衰减用）。

        last_hit_at 由 Python 侧生成 UTC ISO 串写入（见 base.utc_now_iso），与内存后端
        同格式——此前用 SQLite ``datetime('now')``（空格分隔、无时区），两端读出的字符串
        不可互认。

        **``COALESCE(hit_count, 0)`` 不可省**：旧库 ALTER 补列留下的 ``NULL`` 上做
        ``NULL + 1`` 仍是 ``NULL``，读侧再归成 0 —— 于是"被复用过的旧案例"在库里永远
        显示从未命中，``knowledge_admin --prune`` 的"hit_count>0 永不删"保护对它失效，
        正在被复用的经验会被当成冷启动噪声删掉。

        ``repair_key`` 为空（静态上下文沉淀的案例没有 L1 键）时直接返回，与内存后端一致。
        """
        if not repair_key:
            return
        with self._write_tx():
            self._conn.execute(
                "UPDATE repairs SET hit_count = COALESCE(hit_count, 0) + 1, last_hit_at = ?"
                " WHERE repair_key = ?",
                (utc_now_iso(), repair_key),
            )

    def set_verified(self, repair_key: str | None, verified: bool) -> None:
        """人工审核标记（人审队列确认后置 True）；键为空时不匹配任何行。"""
        if not repair_key:
            return
        with self._write_tx():
            self._conn.execute(
                "UPDATE repairs SET is_verified = ? WHERE repair_key = ?",
                (int(verified), repair_key),
            )

    def record_reuse_failure(self, ref: CaseRef) -> RepairCase | None:
        """记录一次复用失败：fail_count + 1、写 last_fail_at；>= 2 自动撤销 is_verified。"""
        fp = ref.dom_fingerprint or ""
        fc = format_frame_chain(ref.frame_chain)
        now = utc_now_iso()
        with self._write_tx():
            row = self._conn.execute(
                "SELECT * FROM repairs"
                " WHERE original_selector = ? AND new_selector = ?"
                "   AND dom_fingerprint = ? AND frame_chain = ? LIMIT 1",
                (ref.original_selector, ref.new_selector, fp, fc),
            ).fetchone()
            if row is None:
                return None
            new_fail = normalize_non_neg_int(row["fail_count"]) + 1
            new_verified = 0 if new_fail >= 2 else int(bool(row["is_verified"]))
            self._conn.execute(
                "UPDATE repairs SET fail_count = ?, last_fail_at = ?, is_verified = ? WHERE id = ?",
                (new_fail, now, new_verified, row["id"]),
            )
            updated = self._conn.execute(
                "SELECT * FROM repairs WHERE id = ?", (row["id"],)
            ).fetchone()
        return self._row_to_repair(updated) if updated is not None else None

    def record_reuse_success(self, ref: CaseRef) -> RepairCase | None:
        """记录一次复用成功：fail_count = max(0, fail_count - 1) 正向衰减恢复。"""
        fp = ref.dom_fingerprint or ""
        fc = format_frame_chain(ref.frame_chain)
        with self._write_tx():
            row = self._conn.execute(
                "SELECT * FROM repairs"
                " WHERE original_selector = ? AND new_selector = ?"
                "   AND dom_fingerprint = ? AND frame_chain = ? LIMIT 1",
                (ref.original_selector, ref.new_selector, fp, fc),
            ).fetchone()
            if row is None:
                return None
            new_fail = max(0, normalize_non_neg_int(row["fail_count"]) - 1)
            self._conn.execute(
                "UPDATE repairs SET fail_count = ? WHERE id = ?",
                (new_fail, row["id"]),
            )
            updated = self._conn.execute(
                "SELECT * FROM repairs WHERE id = ?", (row["id"],)
            ).fetchone()
        return self._row_to_repair(updated) if updated is not None else None

    def find_popup(self, signature: str) -> PopupFeature | None:
        row = self._conn.execute(
            "SELECT * FROM popups WHERE signature = ? LIMIT 1", (signature,)
        ).fetchone()
        return self._row_to_popup(row) if row else None

    def close(self) -> None:
        """关闭连接（幂等由 sqlite3 保证）。"""
        self._conn.close()

    def __enter__(self) -> SqliteKnowledgeStore:
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def count_popups(self) -> int:
        return self._conn.execute("SELECT COUNT(*) FROM popups").fetchone()[0]

    def count_repairs(self) -> int:
        return self._conn.execute("SELECT COUNT(*) FROM repairs").fetchone()[0]

    @staticmethod
    def _row_to_repair(row: sqlite3.Row) -> RepairCase:
        """行 → RepairCase（读侧归一，防旧库脏值直接进 dataclass）。

        - dom_fingerprint：写侧把 None 归一成 ""（防 NULL 绕过唯一约束），读侧还原 None。
        - confidence / hit_count：旧库 ALTER 补列的 NULL（或手改库）归一为 0.0 / 0
          （否则 None 会泄进指标计算与 dataclass）；confidence 进一步经
          ``_normalize_confidence`` 夹取到 ``[0.0, 1.0]``，与内存端读出的值域一致。
        - last_hit_at / created_at：归一为 UTC ISO 串（旧库 ``CURRENT_TIMESTAMP`` /
          ``datetime('now')`` 的空格格式兼容读出；格式契约见 base 模块 docstring）。
        """
        keys = set(row.keys())
        raw_fail = row["fail_count"] if "fail_count" in keys else 0
        raw_last_fail = row["last_fail_at"] if "last_fail_at" in keys else None
        raw_kind = row["locator_kind"] if "locator_kind" in keys else "css"
        raw_frame = row["frame_chain"] if "frame_chain" in keys else ""
        return RepairCase(
            original_selector=row["original_selector"],
            new_selector=row["new_selector"],
            strategy=row["strategy"],
            confidence=_normalize_confidence(row["confidence"]),
            page_url=row["page_url"],
            dom_fingerprint=row["dom_fingerprint"]
            or None,  # 写侧归一化 ""（None→"" 防 NULL 去重失效），读侧还原语义
            page_fingerprint=row["page_fingerprint"],
            repair_key=row["repair_key"],
            semantic_text=row["semantic_text"],
            embedding=bytes(row["embedding"]) if row["embedding"] is not None else None,
            embedding_version=row["embedding_version"],
            hit_count=normalize_non_neg_int(row["hit_count"]),
            last_hit_at=_normalize_utc_iso(row["last_hit_at"], "last_hit_at"),
            is_verified=bool(row["is_verified"]),
            created_at=_normalize_utc_iso(row["created_at"], "created_at"),
            fail_count=normalize_non_neg_int(raw_fail),
            last_fail_at=_normalize_utc_iso(raw_last_fail, "last_fail_at"),
            locator_kind=raw_kind or "css",
            frame_chain=raw_frame or "",
        )

    @staticmethod
    def _row_to_popup(row: sqlite3.Row) -> PopupFeature:
        return PopupFeature(
            signature=row["signature"],
            dismiss_selector=row["dismiss_selector"],
            category=row["category"],
        )
