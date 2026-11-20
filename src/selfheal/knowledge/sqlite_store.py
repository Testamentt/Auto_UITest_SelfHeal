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
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from selfheal.knowledge.base import parse_utc_iso, utc_now_iso, utc_now_iso_if_missing
from selfheal.knowledge.schema import PopupFeature, RepairCase, RepairQuery

logger = logging.getLogger(__name__)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS repairs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    original_selector TEXT NOT NULL,
    new_selector TEXT NOT NULL,
    strategy TEXT,
    confidence REAL,
    page_url TEXT,
    dom_fingerprint TEXT,
    page_fingerprint TEXT,
    repair_key TEXT,
    semantic_text TEXT,
    embedding BLOB,
    embedding_version TEXT,
    hit_count INTEGER DEFAULT 0,
    last_hit_at TEXT,
    is_verified INTEGER DEFAULT 0,
    -- 刻意不给 created_at 列默认值——CURRENT_TIMESTAMP 产出 "YYYY-MM-DD HH:MM:SS"
    -- （空格分隔、无时区），与内存端的 UTC ISO 串不同格式，导致 L3 新鲜窗口两端判定漂移。
    -- 写入侧统一用 base.utc_now_iso() 显式赋值（见 add_repair），旧库的默认值/旧值由读侧归一。
    created_at TEXT
);
CREATE TABLE IF NOT EXISTS popups (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    signature TEXT NOT NULL,
    dismiss_selector TEXT NOT NULL,
    category TEXT DEFAULT 'generic'
);
"""

# 索引在迁移之后统一创建：旧库缺列时 CREATE INDEX 会直接抛 OperationalError
_INDEXES = """
CREATE INDEX IF NOT EXISTS idx_repairs_selector ON repairs(original_selector);
CREATE INDEX IF NOT EXISTS idx_repairs_key ON repairs(repair_key);
CREATE INDEX IF NOT EXISTS idx_repairs_semantic
    ON repairs(page_fingerprint, embedding_version);
-- 同 (原选择器, 新选择器, 指纹) 去重，避免记录无界增长
CREATE UNIQUE INDEX IF NOT EXISTS idx_repairs_unique
    ON repairs(original_selector, new_selector, dom_fingerprint);
-- signature 唯一（add_popup 走 upsert），复现弹窗不再无界追加重复行
CREATE UNIQUE INDEX IF NOT EXISTS idx_popups_signature ON popups(signature);
"""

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
        "original_selector, new_selector, COALESCE(dom_fingerprint, '')",
        "is_verified DESC, COALESCE(hit_count, 0) DESC, rowid ASC",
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
    """时间字段归一为 UTC ISO 串（last_hit_at 与 created_at 共用）。

    新写入值已是 ``utc_now_iso()`` 的 UTC ISO 格式；旧库里的
    SQLite ``CURRENT_TIMESTAMP`` / ``datetime('now')`` 值（``2026-10-08 12:00:00``，
    空格分隔、无时区）由 ``base.parse_utc_iso`` 统一解析（它同时兼容 ``Z`` 后缀，
    Python 3.10 的 ``fromisoformat`` 不认）。空值（``None`` / ``""``）归一为 ``None``；
    无法解析时原样返回并记 warning（不静默丢数据）——``_is_fresh`` 对不可解析值按
    "不新鲜"处理，不会误采纳。
    """
    if not raw:
        return None
    parsed = parse_utc_iso(raw)
    if parsed is None:
        logger.warning("%s 无法解析为时间，原样返回: %r", field, raw)
        return raw
    return parsed.isoformat(timespec="seconds")


class SqliteKnowledgeStore:
    """基于 SQLite 的知识库实现（遵循 KnowledgeBackend 接口）。

    :attr:`last_migration_report`：本次打开（``__init__``）的 :class:`MigrationReport` 快照，
    供排查"旧库到底补了哪些列 / 哪些列因竞态被忽略"（日志之外的可编程审计入口）。
    """

    last_migration_report: MigrationReport

    def __init__(self, path: str):
        self._path = path
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        # 并行兼容：多进程共享同一知识库文件时（如 xdist 并行 / 多项目共用），
        # 写冲突以 busy_timeout 排队等待（30s 上限）而非立即抛 "database is locked"；
        # WAL 允许读写并发（默认 DELETE 模式整库锁）。临时库 / 单进程下同样无害。
        self._conn = sqlite3.connect(path, timeout=30)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA busy_timeout = 30000")
        self._conn.execute("PRAGMA journal_mode = WAL")
        self._conn.executescript(_SCHEMA)
        # 先迁移（补列 + 清历史重复行），再建索引——顺序反了旧库直接 OperationalError
        # 迁移/去重都先探测后写入（无缺列、无重复行时不发写语句），新库打开不再白拿写锁
        migration = _migrate_legacy_tables(self._conn)
        # 忽略项（竞态）留字段级审计快照，供打开后排查 / 测试断言
        self.last_migration_report = migration
        deduped = _dedupe_legacy_rows(self._conn)
        # 旧库的 idx_popups_signature 可能是非唯一索引：仅在它**确实不唯一**时才重建，
        # 否则 add_popup 的 ON CONFLICT(signature) 找不到唯一约束会运行时报错。
        #
        # 为什么不能无条件 DROP+CREATE：DROP 立即生效、CREATE UNIQUE 是下一条语句，多进程
        # （xdist / 多项目共享库）并发打开时，A 进程 DROP 完、B 进程还在写重复 signature →
        # A 重建唯一索引时抛 IntegrityError → 工厂捕获后**降级 memory**：本会话所有沉淀丢失
        # 且不再持久化。同时每次 open 都拿一次排他写锁重建索引，与 WAL 想解决的读写并发相悖。
        self._ensure_unique_popup_index()
        self._conn.executescript(_INDEXES)
        self._conn.commit()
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

    def _ensure_unique_popup_index(self) -> None:
        """仅在 `idx_popups_signature` **存在且非唯一**时才 DROP（随后由 `_INDEXES` 重建）。

        新库 / 已迁移库上是 no-op：不拿写锁、不制造"DROP 与 CREATE 之间的竞态窗口"。
        旧库（早期非唯一索引）才付一次重建成本——这正是该函数存在的唯一理由。
        """
        rows = self._conn.execute("PRAGMA index_list(popups)").fetchall()
        for row in rows:
            # PRAGMA index_list 的列：seq / name / unique / origin / partial；
            # 列名在不同 SQLite 版本下可能不可用（row_factory 为 Row 时按名取，否则按序取）
            try:
                name, unique = row["name"], row["unique"]
            except (IndexError, TypeError):
                name, unique = row[1], row[2]
            if name == "idx_popups_signature" and not unique:
                self._conn.execute("DROP INDEX IF EXISTS idx_popups_signature")
                logger.info("旧库 idx_popups_signature 非唯一，已删除待重建（path=%s）", self._path)
                return

    def add_repair(self, case: RepairCase) -> None:
        """沉淀一条修复案例（同键 upsert）。

        时间契约：``created_at`` 缺席（``None``）时由本方法补 ``base.utc_now_iso()``，
        不再依赖列默认值 ``CURRENT_TIMESTAMP``（空格分隔、无时区的历史格式），使两端
        写出的 ``created_at`` 同格式、可被 ``_is_fresh`` 同口径解析。``created_at`` 刻意
        不进 ``DO UPDATE`` 列——与内存端一致，保留首写时刻（不用末次沉淀刷新）。

        置信度契约：写入值经 ``_normalize_confidence`` 归一（``NULL``/负值 → ``0.0``），
        与内存端同一规则，保证两端落库值一致、读出可比较；``> 1.0`` 不夹取（由消费者的
        fail-closed 门槛拒绝，见该函数 docstring）。
        """
        # upsert：同 (原,新,指纹) 已存在则更新，不重复插入。
        # dom_fingerprint 归一化（None → ""）：SQLite UNIQUE 索引对 NULL 不生效（NULL ≠ NULL），
        # 不归一化会使"无指纹"（页面无可交互元素）的重复修复绕过冲突检测、无界增长。
        fp = case.dom_fingerprint or ""
        self._conn.execute(
            "INSERT INTO repairs"
            " (original_selector, new_selector, strategy, confidence, page_url, dom_fingerprint,"
            "  page_fingerprint, repair_key, semantic_text, embedding, embedding_version,"
            "  is_verified, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT(original_selector, new_selector, dom_fingerprint)"
            # is_verified 刻意不进 DO UPDATE 列——再次沉淀不覆盖人工审核标记，
            # 否则 L3 防污染自动采纳（sim>0.92 且 is_verified）依赖的信任状态被静默清除。
            # created_at 同样保留首写值（时间字段语义 = 首次沉淀时刻）。
            " DO UPDATE SET strategy=excluded.strategy, confidence=excluded.confidence,"
            "               page_url=excluded.page_url, page_fingerprint=excluded.page_fingerprint,"
            "               repair_key=excluded.repair_key, semantic_text=excluded.semantic_text,"
            "               embedding=excluded.embedding,"
            "               embedding_version=excluded.embedding_version",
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
                int(case.is_verified),
                utc_now_iso_if_missing(case.created_at),
            ),
        )
        self._conn.commit()

    def add_popup(self, feature: PopupFeature) -> None:
        """按 signature upsert——复现弹窗每次成功关闭不再无界追加重复行。

        最新观察胜出（站点改版后关闭定位器随之更新）；依赖 idx_popups_signature 唯一索引。
        """
        self._conn.execute(
            "INSERT INTO popups (signature, dismiss_selector, category) VALUES (?, ?, ?)"
            " ON CONFLICT(signature) DO UPDATE SET"
            " dismiss_selector=excluded.dismiss_selector, category=excluded.category",
            (feature.signature, feature.dismiss_selector, feature.category),
        )
        self._conn.commit()

    def find_repair(
        self, original_selector: str, dom_fingerprint: str | None = None
    ) -> RepairCase | None:
        """（旧知识优先）按原定位器精确匹配，指纹优先、其余按置信度。

        既定次序（契约，勿依赖 SQLite 默认扫描顺序）：

        1. 置信度降序——高置信度候选优先；
        2. 置信度并列时按 ``rowid`` 升序——即**插入序先写入者优先**（与内存后端
           ``sorted`` 稳定排序的列表序一致）；旧库去重保留 ``MIN(rowid)``，首写行仍在最前。
        3. 给了 ``dom_fingerprint`` 时，在满足 1/2 的序列里取**首个指纹匹配者**（不因指纹
           相同而跳过置信度更高者）；未给指纹或无匹配时取序列首个。

        脏数据策略：``NULL`` 与负值在**写入侧**已归一为 ``0.0``；历史库里遗留的 ``NULL``
        行，其排序键即列值 ``NULL``（SQLite 在 ``DESC`` 中把 NULL 排最末，故仅在候选项全部
        同为 NULL 时才可能被选中），读出时由 ``_normalize_confidence`` 归零并记 debug
        （会话内不写回库）。内存端排序用 ``_normalized_case``（``NULL``/负值 = ``0.0``），
        与"归一后再比较"的结论一致；``> 1.0`` 保留原值，交给消费者 fail-closed 拒绝
        （``agent/fix_generator.lookup_knowledge`` 的 ``0.0 <= conf <= 1.0`` 门槛）。
        故"读出 0.0"既可能是真 0.0，也可能是 NULL/负值归一而来——两者语义等价（无有效置信度）。

        边界：选择器无命中返回 ``None``；并列次序的稳定性由
        ``test_find_repair_tie_break_stable_and_matches_memory`` 锁定，``NULL``/负值一致性由
        ``test_dirty_confidence_ordering_parity`` 锁定。
        """
        rows = self._conn.execute(
            "SELECT * FROM repairs WHERE original_selector = ?"
            # 排序键用**归一后**的值（与内存端 `_normalized_case` 同口径）：
            # 直接按原始列值排序时 NULL 在 DESC 中排末位、负值排在 0.0 之后，
            # 而内存端先归一再排序 —— 同一脏库两端会选出不同赢家（parity 破裂）。
            " ORDER BY max(COALESCE(confidence, 0.0), 0.0) DESC, rowid ASC",
            (original_selector,),
        ).fetchall()
        if not rows:
            return None
        if dom_fingerprint:
            for row in rows:
                if row["dom_fingerprint"] == dom_fingerprint:
                    return self._row_to_repair(row)
        return self._row_to_repair(rows[0])

    def find_by_repair_key(self, repair_key: str) -> RepairCase | None:
        """L1：按确定性 repair_key 精确命中。

        ``idx_repairs_key`` **不是唯一索引**——同一元素多次自愈（不同 ``new_selector``）会
        产生同键多行。没有 ORDER BY 时取哪一行由索引扫描顺序决定（旧行/新行不定），
        可能返回已被淘汰的旧定位器。这里按"人审 > 命中次数 > 最新写入"取最优一行，
        与 `knowledge_admin.find_duplicates` 的保留优先级一致。
        """
        row = self._conn.execute(
            "SELECT * FROM repairs WHERE repair_key = ?"
            " ORDER BY is_verified DESC, COALESCE(hit_count, 0) DESC, rowid DESC LIMIT 1",
            (repair_key,),
        ).fetchone()
        return self._row_to_repair(row) if row else None

    def query(self, q: RepairQuery) -> list[tuple[RepairCase, str]]:
        """按优先级返回候选（L1 精确命中优先，其次旧式 selector+指纹）；可能为空列表。

        去重键 = **修复目标身份 (repair_key, new_selector)**，不再用
        ``(new_selector, confidence)``：同一案例经 L1 与 legacy 两条路径取回时，
        confidence 可能因重新沉淀而不同，旧键会把同一目标判成两个案例重复追加，
        导致重复校验与 ``bump_hit`` 重复累加热度。
        """
        results: list[tuple[RepairCase, str]] = []
        if q.repair_key:
            case = self.find_by_repair_key(q.repair_key)
            if case is not None:
                results.append((case, "l1"))
        legacy = self.find_repair(q.original_selector, q.dom_fingerprint)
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
    ) -> list[tuple[RepairCase, float]]:
        """L3：按 page_fingerprint 分桶 → 桶内 numpy 余弦，返回 top-k（sim >= threshold）。"""
        import numpy as np

        rows = self._conn.execute(
            "SELECT * FROM repairs WHERE page_fingerprint = ? AND embedding_version = ?"
            " AND embedding IS NOT NULL",
            (page_fingerprint, embedding_version),
        ).fetchall()
        if not rows:
            return []
        qv = np.frombuffer(query_vec, dtype=np.float32)
        # 防御脏数据——长度与查询向量不符的行跳过（版本号已含 dim，
        # 此处兜底旧库 / 手改库残留的异维向量，避免 np.stack 直接 ValueError 崩溃）。
        valid = [
            r for r in rows if r["embedding"] is not None and len(r["embedding"]) == len(query_vec)
        ]
        if not valid:
            return []
        matrix = np.stack([np.frombuffer(r["embedding"], dtype=np.float32) for r in valid])
        sims = matrix @ qv  # 向量已归一化 → 余弦
        results: list[tuple[RepairCase, float]] = []
        for idx in np.argsort(-sims):
            sim = float(sims[idx])
            if sim < threshold:
                break
            results.append((self._row_to_repair(valid[idx]), sim))
            if len(results) >= k:
                break
        return results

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
        self._conn.execute(
            "UPDATE repairs SET hit_count = COALESCE(hit_count, 0) + 1, last_hit_at = ?"
            " WHERE repair_key = ?",
            (utc_now_iso(), repair_key),
        )
        self._conn.commit()

    def set_verified(self, repair_key: str | None, verified: bool) -> None:
        """人工审核标记（人审队列确认后置 True）；键为空时不匹配任何行。"""
        if not repair_key:
            return
        self._conn.execute(
            "UPDATE repairs SET is_verified = ? WHERE repair_key = ?",
            (int(verified), repair_key),
        )
        self._conn.commit()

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
            hit_count=row["hit_count"] or 0,
            last_hit_at=_normalize_utc_iso(row["last_hit_at"], "last_hit_at"),
            is_verified=bool(row["is_verified"]),
            created_at=_normalize_utc_iso(row["created_at"], "created_at"),
        )

    @staticmethod
    def _row_to_popup(row: sqlite3.Row) -> PopupFeature:
        return PopupFeature(
            signature=row["signature"],
            dismiss_selector=row["dismiss_selector"],
            category=row["category"],
        )
