# -*- coding: utf-8 -*-
# 本项目统一使用 UTF-8（无 BOM）编码。
"""报告钩子：把自愈事件记录到 Allure / HTML，并聚合指标。

record() 逐条记录并附 Allure；metrics() 聚合自愈指标（供看板渲染）；
看板渲染见 dashboard.py（write_dashboard 可导出 HTML）。
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING

from selfheal.contracts import CallSite
from selfheal.reporting.allure_bridge import attach_json

if TYPE_CHECKING:  # 仅类型检查时导入，避免 metrics → hooks 循环
    from selfheal.reporting.metrics import MetricsSnapshot


@dataclass
class HealingRecord:
    original_selector: str
    new_selector: str | None
    strategy: str | None
    confidence: float
    root_cause: str | None
    success: bool
    # 真自愈 vs flaky 侥幸通过。True=原定位器确已失效（真修复）；
    # False=修复后原定位器已恢复（失败是瞬时的，勿计为真修复）。
    verified: bool = True
    # 第几轮闭环尝试得出本记录（1=修根/首轮，2=修叶/次轮）；默认 1 保证既有构造点零改动。
    round: int = 1
    # 达到轮次上限仍失败、已升级人工（仅失败记录会为 True）。
    escalate: bool = False
    # 阶段 1 归因与写法元信息（均可选且向后兼容）。
    defined_at: CallSite | None = None
    invoked_at: CallSite | None = None
    test_nodeid: str | None = None
    locator_kind: str = "css"
    # 阶段 3 细粒度校准子键（与 strategy 职责分离：strategy 保持粗粒度向后兼容，
    # calibration_key 精准区分 semantic_l25 / semantic_l3 / semantic_llm / knowledge_l1 等）
    calibration_key: str | None = None
    # 阶段 4 取证预留字段（阶段 1 保持 None，不采集不校验）。
    before_image: str | None = None
    after_image: str | None = None
    trace_path: str | None = None
    # 阶段 5 跨 iframe 规范帧链（主 frame 为 ""，非空如 "frame:#outer >> frame:#inner"）。
    frame_chain: str = ""
    # 校准闭环字段：记录校准/封顶前的原始置信度与向量版本（供 label_eval_cases / calibrate_confidence 消费）。
    raw_confidence: float | None = None
    embedding_version: str | None = None

    def __post_init__(self) -> None:
        self.defined_at = CallSite.from_mapping(self.defined_at)
        self.invoked_at = CallSite.from_mapping(self.invoked_at)


class HealingReporter:
    def __init__(self) -> None:
        self.records: list[HealingRecord] = []
        # LLM / VLM 调用计数（估算费用用；策略短路省下的调用不计数）
        self.stats: dict[str, int] = {}

    def record(self, rec: HealingRecord) -> None:
        self.records.append(rec)
        self._attach_allure(rec)

    def metrics(self) -> MetricsSnapshot:
        """聚合自愈记录指标：总数/成功率/策略分布/根因分布（类型化快照）。"""
        from selfheal.reporting.metrics import compute_metrics  # 惰性导入避免循环

        return compute_metrics(self.records)

    def cost_summary(self) -> dict:
        """按**真实尝试次数**估算费用（重试也计费），并附带重试/熔断计数（D25）。

        计数口径（D25）：
        - `llm_calls` / `vlm_calls`：逻辑调用次数（counting_proxy 记；策略短路省下的调用不计）；
        - `llm_attempts` / `vlm_attempts`：真实请求次数（韧性层记，含重试）；
        - 费用按 attempts 估算，缺失时回退 calls——兼容注入的原生 client（未接韧性层）。
        """
        from selfheal.reporting.fix_proposals import estimate_cost  # 惰性导入避免循环

        llm_calls = self.stats.get("llm_attempts", self.stats.get("llm_calls", 0))
        vlm_calls = self.stats.get("vlm_attempts", self.stats.get("vlm_calls", 0))
        cost = estimate_cost(llm_calls, vlm_calls)
        # D25：附带回溯信息（estimate_cost 既有字段不变，新增键对旧消费方无影响）
        cost["llm_retries"] = self.stats.get("llm_retries", 0)
        cost["vlm_retries"] = self.stats.get("vlm_retries", 0)
        cost["circuit_open"] = self.stats.get("llm_circuit_open", 0) + self.stats.get(
            "vlm_circuit_open", 0
        )
        return cost

    def _attach_allure(self, rec: HealingRecord) -> None:
        """自愈记录 JSON 附件（统一经 allure_bridge，未装 allure 时静默降级）。

        verified 语义明示（复用记录的 verified 布尔，不额外采集）：
        True = 修复后验证原定位器仍失效（真自愈）；False = 原定位器已恢复（flaky 侥幸通过）。
        """
        payload = asdict(rec)
        payload["verified_by_selector_exists"] = rec.verified
        attach_json(payload, name="自愈记录")
