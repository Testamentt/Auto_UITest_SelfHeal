# -*- coding: utf-8 -*-
# 本项目统一使用 UTF-8（无 BOM）编码。
"""知识库后端抽象。

定义知识存储与检索的统一接口（Protocol）。内存实现（store.KnowledgeStore）与
SQLite 实现（sqlite_store.SqliteKnowledgeStore）均遵循该接口，由 factory 按配置选择，
调用方（orchestrator / PopupGuard / 测试）不感知具体后端。

**时间字段格式契约（两端必须逐字一致）**——适用于 ``RepairCase.created_at`` 与
``RepairCase.last_hit_at``：

- **写入**：一律 ``utc_now_iso()``（UTC ISO 8601、秒精度、带 ``+00:00`` 时区）。
  字段缺席时由 ``utc_now_iso_if_missing()`` 补齐，
  **不得**依赖 SQLite 列默认值 ``CURRENT_TIMESTAMP``（它产出 ``2026-10-08 12:00:00``，
  空格分隔且无时区）。
- **读出**：两端都必须给出可被 ``datetime.fromisoformat`` 解析且 tz-aware 的字符串；
  SQLite 读侧对旧库的历史空格格式做等价归一（补 UTC 时区 → ISO），兼容而非丢弃。
- **消费方**：``agent/strategies/semantic._is_fresh``（L3 七天新鲜窗口）按此契约解析，
  两端判定口径因此一致；无法解析的值按"不新鲜"处理（保守，不误采纳）。
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Protocol

from selfheal.knowledge.schema import CaseRef, PopupFeature, RepairCase, RepairQuery

logger = logging.getLogger(__name__)


def normalize_non_neg_int(value: int | None) -> int:
    """非负整数安全归一：None / 非数值 / 负值统一归 0（hit_count / fail_count 共用）。"""
    if value is None:
        return 0
    if isinstance(value, bool):
        return int(value)
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def fail_decay_weight(fail_count: int | None) -> float:
    """复用失败衰减权重：0.7 ** max(0, fail_count)（L1 采纳门槛与 L3 余弦检索共用）。"""
    return 0.7 ** normalize_non_neg_int(fail_count)


def utc_now_iso() -> str:
    """知识库时间字段的统一格式：UTC ISO 8601、秒精度、带 ``+00:00`` 时区。

    内存后端与 SQLite 后端写 ``last_hit_at`` 共用本函数，避免一端用 ``isoformat``、
    另一端用 SQLite ``datetime('now')`` 导致格式不一致；保证读出值可被
    ``datetime.fromisoformat`` 解析且 tz-aware。
    """
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def utc_now_iso_if_missing(raw: str | None) -> str:
    """``created_at`` 写入归一：未提供（``None`` / 空串 / 纯空白）时补当前 UTC ISO 串。

    背景：两端曾各自兜底——SQLite 靠列默认值 ``DEFAULT CURRENT_TIMESTAMP`` 产出
    ``"2026-10-08 12:00:00"``（空格分隔、无时区），内存后端写入方不传则整字段为 ``None``，
    于是同一份逻辑数据在两端落成"可解析"与"不可解析"两种形态，直接改变
    ``agent/strategies/semantic._is_fresh``（L3 七天新鲜窗口）的判定口径。

    约定：写入侧统一调用本函数补齐，读出侧再按同一契约归一（SQLite 读侧兼容旧空格格式），
    因此两端读出的 ``created_at`` 必然同格式、同可解析性。

    **空串按缺席处理**（此前注释写"空串视为已提供"，但 SQLite 读侧把 ``""`` 归一成 ``None``，
    内存端却原样保留 ``""`` —— 两端读出不一致，违反本文件的格式契约）。空串没有任何
    可解析的时间语义，补一个真实时刻比保留一个"看似有时间"的空值更诚实。
    """
    if not raw or not raw.strip():
        return utc_now_iso()
    normalized = normalize_utc_iso(raw, "created_at")
    return normalized if normalized is not None else utc_now_iso()


def parse_utc_iso(raw: str | None) -> datetime | None:
    """把知识库时间字段解析为 tz-aware ``datetime``（统一转 UTC）；不可解析返回 ``None``。

    **单一实现**：此前同一段逻辑在 ``sqlite_store._normalize_utc_iso``、
    ``semantic._is_fresh``、``knowledge_admin._parse_created_at`` 各写一份，已出现漂移
    （三处对 ``Z`` 后缀、对空串的处理不一致）。统一到本函数后，改动只需一处。

    兼容形态（全部归一到 UTC）：
    - 当前写入口径：``2026-10-13T02:41:24+00:00``（``utc_now_iso()``）；
    - SQLite 历史口径：``2026-09-01 03:09:05``（空格分隔、无时区，未写入默认端的
      ``CURRENT_TIMESTAMP`` 产物）——按 UTC 解释；
    - **``Z`` 后缀**（``2026-10-13T02:41:24Z``）：``datetime.fromisoformat`` 在 Python 3.10
      不接受它（3.11 起才支持），而本项目声明 ``requires-python >= 3.10``，且
      ``reporting/fix_proposals.py`` 自己就产出 ``Z`` 结尾时间戳。不归一化的话，在 3.10 上
      会静默走进"不可解析 → 不新鲜 / 原样返回"分支。
    """
    if not raw or not str(raw).strip():
        return None
    text = str(raw).strip()
    if text.endswith(("Z", "z")):
        text = f"{text[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(text.replace(" ", "T"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def normalize_utc_iso(
    raw: str | None,
    field: str = "",
    *,
    log: logging.Logger | None = None,
) -> str | None:
    """时间字段统一归一为 UTC ISO 8601 秒精度串（带 ``+00:00``，Python 3.10+ 兼容）。

    供 Memory 与 SQLite 双后端共享，保证 ``created_at`` / ``last_hit_at`` / ``last_fail_at``
    在两端读出格式逐字一致；空值或纯空白返回 ``None``；无法解析时记 warning 并原样返回。
    """
    if not raw or not str(raw).strip():
        return None
    parsed = parse_utc_iso(raw)
    if parsed is None:
        (log or logger).warning("%s 无法解析为时间，原样返回: %r", field or "timestamp", raw)
        return raw
    return parsed.isoformat(timespec="seconds")


class KnowledgeBackend(Protocol):
    """知识库统一接口（内存 / SQLite 实现均遵循）。

    语义化检索能力：
    - find_by_repair_key：L1 精确命中（确定性 repair_key）。
    - find_semantic：L3 按 page_fingerprint 分桶 → numpy 余弦相似度。
    - bump_hit / set_verified：防污染衰减与人工审核（命中递增、verified 标记）。
    统一检索入口：query(RepairQuery) 收敛「L1 精确 → 旧式检索」的择优（置信度/缓存验证留调用方）。
    补齐 count_repairs / close 声明——两端实现本就有，Protocol 缺声明会让
    orchestrator._safe_close 的 getattr 探测静默跳过（资源不释放、无任何日志）。
    """

    def add_repair(self, case: RepairCase) -> None:
        """沉淀一条修复案例（按 (original_selector, new_selector, dom_fingerprint or "") upsert）。

        时间契约（见模块 docstring）：``case.created_at`` 为 ``None`` 时由写入侧补
        ``utc_now_iso()``——两端都不得落 ``None``，否则 L3 新鲜窗口在两端判定不同。
        upsert 保留首次写入的 ``created_at``（不刷新为末次写入时刻）。
        """
        ...

    def add_popup(self, feature: PopupFeature) -> None:
        """沉淀一条弹窗特征。"""
        ...

    def find_repair(
        self,
        original_selector: str,
        dom_fingerprint: str | None = None,
        *,
        frame_chain: str = "",
    ) -> RepairCase | None:
        """按原定位器检索修复案例；给定 dom_fingerprint 时优先同结构页面，按 frame_chain 隔离。"""
        ...

    def find_by_repair_key(self, repair_key: str, *, frame_chain: str = "") -> RepairCase | None:
        """L1：按确定性 repair_key 精确命中（页面指纹 + 标签路径 + 帧链强隔离）。"""
        ...

    def query(self, q: RepairQuery) -> list[tuple[RepairCase, str]]:
        """按优先级返回候选（L1 精确命中优先，其次旧式 selector+指纹）；可能为空列表。

        返回 [(case, source)]，source ∈ {"l1", "legacy"}；供调用方按序做置信度/缓存验证。
        """
        ...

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
        """L3：同页同帧分桶 + numpy 余弦相似度，返回 top-k（sim >= threshold）。"""
        ...

    def bump_hit(self, repair_key: str) -> None:
        """命中递增（热度 / 衰减用）。"""
        ...

    def set_verified(self, repair_key: str, verified: bool) -> None:
        """人工审核标记（人审确认后置 True）。"""
        ...

    def record_reuse_failure(self, ref: CaseRef) -> RepairCase | None:
        """记录一次复用定位失败：fail_count + 1、写 last_fail_at；>= 2 时自动撤销 is_verified。"""
        ...

    def record_reuse_success(self, ref: CaseRef) -> RepairCase | None:
        """记录一次复用成功：fail_count = max(0, fail_count - 1) 正向衰减恢复。"""
        ...

    def find_popup(self, signature: str) -> PopupFeature | None:
        """按弹窗签名检索关闭方式。"""
        ...

    def count_popups(self) -> int:
        """返回已沉淀的弹窗特征数量。"""
        ...

    def count_repairs(self) -> int:
        """返回已沉淀的修复案例数量（指标统计 / 迁移断言用）。"""
        ...

    def close(self) -> None:
        """释放后端资源（幂等；内存后端为 no-op），供生命周期收口统一调用。"""
        ...
