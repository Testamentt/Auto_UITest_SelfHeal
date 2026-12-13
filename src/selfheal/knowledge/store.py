# -*- coding: utf-8 -*-
# 本项目统一使用 UTF-8（无 BOM）编码。
"""知识库存储与检索（内存后端，与 SQLite 并列为双实现之一）。

适用测试 / 临时场景；SQLite 为持久化默认。语义化检索：
- find_by_repair_key：L1 精确命中（确定性 repair_key）。
- find_semantic：L3 按 page_fingerprint 分桶 → numpy 余弦。
- bump_hit / set_verified：防污染衰减与人工审核。

与 SqliteKnowledgeStore 语义逐条对齐：add_repair 走 upsert（键与覆盖列清单一致）、
find_repair 择优规则一致（指纹命中取置信度最高者，退化取置信度最高者）、last_hit_at 同格式
（base.utc_now_iso）、提供 close()。

``created_at`` 同法归位——写入侧 ``None`` 时补 ``base.utc_now_iso()``（若只靠 SQLite
列默认值兜底，内存端会落 ``None``，两端 L3 新鲜窗口判定口径不同）；upsert 保留首写值。
``confidence`` 与 SQLite 端同规则归一（``None``/负值 → 0.0，``> 1.0`` 留给消费者
fail-closed 拒绝），脏值不会让两端排序结论相反。
"""

from __future__ import annotations

import logging
import math
from dataclasses import replace

from selfheal.contracts import format_frame_chain
from selfheal.knowledge.base import (
    normalize_non_neg_int,
    normalize_utc_iso,
    utc_now_iso,
    utc_now_iso_if_missing,
)
from selfheal.knowledge.schema import CaseRef, PopupFeature, RepairCase, RepairQuery

logger = logging.getLogger(__name__)


def _normalize_confidence(value: float | None) -> float:
    """confidence 的 NULL / 非数值 / 负值归一（与 SQLite 端同规则，实现各自独立）。

    内存端正常写入即 0.0–1.0，本函数是**契约护栏**：调用方塞了 ``None`` / 非数值 / 负值时，
    与 SQLite 端（``sqlite_store._normalize_confidence``）归一到同一取值，保证两端读出的
    ``confidence`` 逐值相同、排序结论一致。

    非数值容错（``ValueError`` / ``TypeError`` → 0.0）此前只有 SQLite 侧有，内存侧会直接
    `float("abc")` 抛异常炸掉整条读路径 —— 同一份脏库在两端一个降级一个崩溃，parity 破裂。

    刻意**不**夹取 ``> 1.0``：越上界的置信度属无效数据，由 ``fix_generator.lookup_knowledge``
    的 ``0.0 <= conf <= 1.0`` 门槛 fail-closed 拒绝；在此洗成 1.0 会静默绕过该门槛。
    """
    if value is None:
        return 0.0
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return 0.0
    return max(0.0, numeric)


def _normalize_fail_count(value: int | None) -> int:
    return normalize_non_neg_int(value)


def _normalized_case(case: RepairCase) -> RepairCase:
    """读出归一：confidence / hit_count / fail_count / 时间字段 / locator_kind / frame_chain。

    与 SQLite 端 ``_row_to_repair`` 的读侧归一对称——两端"读出的字段同值域、同时间格式"这一
    契约不能只靠写入侧保证（内存对象可被测试/调试直接改，见
    ``test_dirty_confidence_ordering_parity`` 的直插脏值场景）。``> 1.0`` 值原样透出，交给
    消费者 fail-closed 门槛（不在此静默洗白）。
    """
    return replace(
        case,
        confidence=_normalize_confidence(case.confidence),
        hit_count=normalize_non_neg_int(case.hit_count),
        last_hit_at=normalize_utc_iso(case.last_hit_at, "last_hit_at", log=logger),
        is_verified=bool(case.is_verified),
        created_at=normalize_utc_iso(case.created_at, "created_at", log=logger),
        fail_count=normalize_non_neg_int(case.fail_count),
        last_fail_at=normalize_utc_iso(case.last_fail_at, "last_fail_at", log=logger),
        locator_kind=case.locator_kind or "css",
        frame_chain=format_frame_chain(case.frame_chain),
    )


class KnowledgeStore:
    def __init__(self) -> None:
        self._repairs: list[RepairCase] = []
        self._popups: list[PopupFeature] = []

    @staticmethod
    def _upsert_key(case: RepairCase) -> tuple[str, str, str, str]:
        """upsert 键，与 SQLite 4 列唯一索引 (original_selector, new_selector, dom_fingerprint, frame_chain) 对齐。"""
        return (
            case.original_selector,
            case.new_selector,
            case.dom_fingerprint or "",
            format_frame_chain(case.frame_chain),
        )

    def add_repair(self, case: RepairCase) -> None:
        """沉淀一条修复案例：按 4 列键 upsert，已存在则更新（对齐 SQLite 的 ON CONFLICT）。"""
        # 写侧归一化与 SQLite 一致：空指纹统一按 None 存储，读回也是 None（SQLite 端存 "" 但读侧还原）
        stored = case if case.dom_fingerprint else replace(case, dom_fingerprint=None)
        # 时间字段与整数字段在写侧补齐并归一，保证两端落库/读出契约逐字一致
        stored = replace(
            stored,
            created_at=utc_now_iso_if_missing(stored.created_at),
            hit_count=normalize_non_neg_int(stored.hit_count),
            last_hit_at=normalize_utc_iso(stored.last_hit_at, "last_hit_at", log=logger),
            is_verified=bool(stored.is_verified),
            confidence=_normalize_confidence(stored.confidence),
            fail_count=normalize_non_neg_int(stored.fail_count),
            last_fail_at=normalize_utc_iso(stored.last_fail_at, "last_fail_at", log=logger),
            locator_kind=stored.locator_kind or "css",
            frame_chain=format_frame_chain(stored.frame_chain),
        )
        key = self._upsert_key(stored)
        for idx, existing in enumerate(self._repairs):
            if self._upsert_key(existing) == key:
                # 经完整自愈闭环再次通过验证写回：清零 fail_count/last_fail_at（区分单次复用 -1 衰减），
                # 保留 hit_count / last_hit_at / is_verified / created_at（不越权恢复人审标记），
                # 并对索引字段（page_fingerprint / repair_key / semantic_text / embedding / embedding_version）
                # 采取非空保留，防止二次修复传 None 抹掉已有语义索引（与 SQLite 端完全对齐）。
                has_new_emb = bool(stored.embedding)
                self._repairs[idx] = replace(
                    stored,
                    page_fingerprint=stored.page_fingerprint or existing.page_fingerprint,
                    repair_key=stored.repair_key or existing.repair_key,
                    semantic_text=stored.semantic_text or existing.semantic_text,
                    embedding=stored.embedding if has_new_emb else existing.embedding,
                    embedding_version=(
                        (stored.embedding_version or existing.embedding_version)
                        if has_new_emb
                        else (existing.embedding_version or stored.embedding_version)
                    ),
                    hit_count=existing.hit_count,
                    last_hit_at=existing.last_hit_at,
                    is_verified=existing.is_verified,
                    created_at=existing.created_at,
                    fail_count=0,
                    last_fail_at=None,
                )
                return
        self._repairs.append(stored)

    def add_popup(self, feature: PopupFeature) -> None:
        """按 signature upsert（与 SQLite 后端语义对齐，已存在则更新为最新观察）。"""
        for idx, existing in enumerate(self._popups):
            if existing.signature == feature.signature:
                self._popups[idx] = feature
                return
        self._popups.append(feature)

    def find_repair(
        self,
        original_selector: str,
        dom_fingerprint: str | None = None,
        *,
        frame_chain: str = "",
    ):
        """按原定位器检索（按 frame_chain 强隔离）；择优规则与 SQLite 端逐条对齐。"""
        fc = format_frame_chain(frame_chain)
        matches = [
            c
            for c in self._repairs
            if c.original_selector == original_selector and format_frame_chain(c.frame_chain) == fc
        ]
        if not matches:
            return None
        ordered = sorted(
            (_normalized_case(c) for c in matches), key=lambda c: c.confidence, reverse=True
        )
        if dom_fingerprint:
            for case in ordered:
                if case.dom_fingerprint == dom_fingerprint:
                    return case
        return ordered[0]

    def find_by_repair_key(self, repair_key: str, *, frame_chain: str = "") -> RepairCase | None:
        """L1：按确定性 repair_key + frame_chain 精确命中（与 SQLite 端对称）。"""
        if not repair_key:
            return None
        fc = format_frame_chain(frame_chain)
        matches = [
            c
            for c in self._repairs
            if c.repair_key == repair_key and format_frame_chain(c.frame_chain) == fc
        ]
        if not matches:
            return None
        _, best = max(
            enumerate(matches),
            key=lambda pair: (
                bool(pair[1].is_verified),
                -normalize_non_neg_int(pair[1].fail_count),
                normalize_non_neg_int(pair[1].hit_count),
                pair[0],
            ),
        )
        return _normalized_case(best)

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
        """L3：按 (page_fingerprint, frame_chain, embedding_version) 分桶 → 桶内 numpy 向量化余弦。"""
        if not query_vec or len(query_vec) % 4 != 0 or k <= 0 or math.isnan(threshold):
            return []
        import numpy as np

        dtype = np.dtype("<f4")
        qv = np.frombuffer(query_vec, dtype=dtype)
        if not (np.isfinite(qv).all() and np.any(qv != 0.0)):
            return []

        fc = format_frame_chain(frame_chain)
        bucket = [
            c
            for c in self._repairs
            if c.page_fingerprint == page_fingerprint
            and c.embedding_version == embedding_version
            and format_frame_chain(c.frame_chain) == fc
            and c.embedding is not None
            # 维度与查询向量不符的行跳过（防 matmul 崩溃）
            and len(c.embedding) == len(query_vec)
        ]
        if not bucket:
            return []
        matrix = np.stack([np.frombuffer(c.embedding, dtype=dtype) for c in bucket])
        with np.errstate(invalid="ignore", over="ignore"):
            raw_sims = (matrix @ qv).astype(np.float64, copy=False)
        fail_counts = np.fromiter(
            (normalize_non_neg_int(c.fail_count) for c in bucket),
            dtype=np.float64,
            count=len(bucket),
        )
        weights = np.power(0.7, fail_counts)
        eff_sims = raw_sims * weights
        mask = np.isfinite(eff_sims) & (eff_sims >= threshold)
        valid_indices = np.flatnonzero(mask)
        if valid_indices.size == 0:
            return []
        order = valid_indices[np.argsort(-eff_sims[valid_indices], kind="stable")][:k]
        return [(_normalized_case(bucket[int(idx)]), float(eff_sims[int(idx)])) for idx in order]

    def bump_hit(self, repair_key: str | None) -> None:
        """命中递增（热度 / 衰减用）。

        last_hit_at 统一写 UTC ISO 串（见 base.utc_now_iso），与 SQLite 端同格式——
        修复前 SQLite 端写 ``datetime('now')``（空格分隔、无时区），两端读出的字符串
        不可互认。

        ``repair_key`` 为空（静态上下文沉淀的案例没有 L1 键）时**直接返回**：早期实现
        用 ``case.repair_key == repair_key`` 匹配，``None == None`` 会把热度错误地加到
        "第一条无键案例"上（SQLite 端 `WHERE repair_key = NULL` 恒不命中，双方行为相反）。
        """
        if not repair_key:
            return
        now = utc_now_iso()
        for idx, case in enumerate(self._repairs):
            if case.repair_key == repair_key:
                self._repairs[idx] = replace(
                    case,
                    hit_count=normalize_non_neg_int(case.hit_count) + 1,
                    last_hit_at=now,
                )

    def set_verified(self, repair_key: str | None, verified: bool) -> None:
        """人工审核标记（键为空同 `bump_hit`：不匹配任何行；同键全部更新与 SQLite 对齐）。"""
        if not repair_key:
            return
        flag = bool(verified)
        for idx, case in enumerate(self._repairs):
            if case.repair_key == repair_key:
                self._repairs[idx] = replace(case, is_verified=flag)

    def record_reuse_failure(self, ref: CaseRef) -> RepairCase | None:
        """记录一次复用失败：fail_count + 1、更新 last_fail_at；>= 2 自动撤销 is_verified。"""
        target_key = (
            ref.original_selector,
            ref.new_selector,
            ref.dom_fingerprint or "",
            format_frame_chain(ref.frame_chain),
        )
        for idx, case in enumerate(self._repairs):
            if self._upsert_key(case) == target_key:
                new_fail = _normalize_fail_count(case.fail_count) + 1
                updated = replace(
                    case,
                    fail_count=new_fail,
                    last_fail_at=utc_now_iso(),
                    is_verified=False if new_fail >= 2 else case.is_verified,
                )
                self._repairs[idx] = updated
                return _normalized_case(updated)
        return None

    def record_reuse_success(self, ref: CaseRef) -> RepairCase | None:
        """记录一次复用成功：fail_count = max(0, fail_count - 1) 正向衰减恢复。"""
        target_key = (
            ref.original_selector,
            ref.new_selector,
            ref.dom_fingerprint or "",
            format_frame_chain(ref.frame_chain),
        )
        for idx, case in enumerate(self._repairs):
            if self._upsert_key(case) == target_key:
                new_fail = max(0, _normalize_fail_count(case.fail_count) - 1)
                updated = replace(case, fail_count=new_fail)
                self._repairs[idx] = updated
                return _normalized_case(updated)
        return None

    def find_popup(self, signature: str):
        for feature in self._popups:
            if feature.signature == signature:
                return feature
        return None

    def count_popups(self) -> int:
        return len(self._popups)

    def count_repairs(self) -> int:
        return len(self._repairs)

    def close(self) -> None:
        """释放后端资源：内存后端无外部句柄，no-op 且幂等（供生命周期统一收口）。

        刻意不清空已沉淀数据：与 SQLite 的 close（断开连接、文件数据仍在）语义对齐；
        关闭后不保证可继续使用，但重复调用不抛异常。
        """
        return None
