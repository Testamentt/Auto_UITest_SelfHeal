# -*- coding: utf-8 -*-
# 本项目统一使用 UTF-8（无 BOM）编码。
"""集中式配置加载与校验。

所有运行时配置统一由本模块用 pydantic 从 config/settings.yaml 加载，
业务代码不得散落读取环境变量或硬编码配置。
"""

from __future__ import annotations

import math
import os
import re
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

import yaml
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, field_validator, model_validator

DEFAULT_CONFIG_PATH = Path(__file__).resolve().parents[2] / "config" / "settings.yaml"

# 项目根（仓库根）：`config/` 的上一级。相对路径配置的统一解析基点。
# 用本文件位置推导而非 CWD：编程式 pydantic 默认值（如 `.cache/knowledge.db`）若按 CWD
# 解析，从不同目录运行会各自新建一套知识库，命中率与沉淀结果随之分叉。
PROJECT_ROOT = DEFAULT_CONFIG_PATH.parents[1]

# 已实现的向量化方法：Literal 只负责挡拼写，能力清单在此声明——
# 未列入 _IMPLEMENTED 的取值在加载期报错，避免"配了却没实现"的死配置。
_IMPLEMENTED_EMBEDDING_METHODS = frozenset({"ngram", "fastembed"})

# 已知的"相对路径"配置字段：`段名.字段名 -> 相对路径是否还叠加项目根`。
# 这些字段指向**仓库内**的产物目录/文件（trace 输出、知识库 db），一律以项目根解析；
# 显式绝对路径原样保留（用户有意指向仓库外，例如共享盘或临时目录）。
_PATH_FIELDS: tuple[tuple[str, str], ...] = (
    ("browser", "trace_dir"),
    ("browser", "evidence_dir"),
    ("knowledge", "path"),
    ("replay", "cache_dir"),
    ("embedding", "cache_dir"),
)


def _load_dotenv_file(env_path: Path) -> None:
    """加载本地 .env（已被 .gitignore 忽略，绝不提交）；不覆盖已存在的同名环境变量。

    未安装 python-dotenv 时静默跳过（此时仅从系统环境变量读取密钥）。
    刻意放在加载期按需调用，避免 import selfheal.config 产生磁盘 IO 与环境变量突变副作用。
    """
    try:
        from dotenv import load_dotenv
    except ImportError:  # pragma: no cover - 取决于是否安装 python-dotenv
        return
    load_dotenv(env_path, override=False)


def _reject_bool(value: Any) -> Any:
    """拒绝 bool 被 pydantic 宽松强转为 int / float（如 True -> 1、False -> 0）。"""
    if isinstance(value, bool):
        raise ValueError(f"数值配置字段不接受布尔值: {value!r}")
    return value


_NoBoolInt = Annotated[int, BeforeValidator(_reject_bool)]
_NoBoolFloat = Annotated[float, BeforeValidator(_reject_bool)]


def _validate_non_blank(value: str, field_name: str) -> str:
    """校验关键标识字符串非空且非纯空白。"""
    stripped = value.strip()
    if not stripped:
        raise ValueError(f"{field_name} 不能为空或纯空白")
    return stripped


def _validate_http_url(value: str | None, field_name: str = "base_url") -> str | None:
    """校验可选 HTTP(S) 端点 URL：允许 None；非 None 时必须是带合法主机与端口的 http/https URL。"""
    if value is None:
        return None
    stripped = value.strip()
    if not stripped:
        raise ValueError(f"{field_name} 不能为空白字符串（若使用默认端点请设为 null）")
    try:
        parsed = urlsplit(stripped)
        _ = parsed.port
    except ValueError as exc:
        raise ValueError(f"{field_name} 格式非法（请检查协议、主机与端口）") from exc
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        raise ValueError(f"{field_name} 必须使用 http 或 https 协议且包含有效主机名")
    return stripped


class _StrictModel(BaseModel):
    """配置模型基类：extra='forbid' + allow_inf_nan=False（由顶层下发到全部子模型）。

    此前只有顶层 Settings 拒绝未建模字段，嵌套段（如 healing:）里拼错/多余的键
    被 pydantic 默认静默丢弃（extra='ignore'）——恰是"死配置"漂移的温床（如
    dry_run 安全开关拼错后静默失效）。统一基类后，任何层级出现未建模键或 NaN/Inf
    都在加载期报错。
    """

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class BrowserConfig(_StrictModel):
    """浏览器配置。

    - channel: 传给 launch 的浏览器渠道。"chrome" 使用系统已装的 Chrome（无需下载 Chromium），
      "chromium" 使用 Playwright 自带内核（需 playwright install chromium）。
    - trace: 是否录制 Playwright trace（供失败回放与视频追溯），用 `playwright show-trace` 回放。
    - trace_dir: trace .zip 输出目录（相对路径在加载期按项目根解析，见 load_settings）。
    - viewport：浏览器视口，**只接受 width / height 两个正整数字段**。此前是裸
      `dict[str, int]`，"wdith"/"hight" 这类拼错键会被 `extra='forbid'` 之外的路径静默放行，
      拼错后 Playwright 拿不到视口参数 → 用默认尺寸跑，截图与视觉定位的基准悄悄改变。
      形状有意保持普通 dict（`engine/browser.py` 直接把它交给 `new_context`），故用
      `field_validator` 而非子模型（子模型会变成非 dict 类型，破坏该调用点）。
    """

    headless: bool = True
    channel: str = "chrome"
    slow_mo: _NoBoolInt = Field(default=0, ge=0)
    viewport: dict[str, int] = {"width": 1280, "height": 800}
    trace: bool = False
    trace_dir: str = "reports/traces"
    screenshot_mask_selectors: list[str] = Field(default_factory=lambda: ["input[type='password']"])
    evidence_screenshots: bool = True
    evidence_dir: str = "reports/evidence"

    @field_validator("viewport", mode="before")
    @classmethod
    def _validate_viewport(cls, value: Any) -> dict[str, int]:
        """视口键名白名单 + 正整数校验：未知键 / 拼错键 / 非正尺寸都在加载期报错。

        `mode="before"` 有意为之：pydantic 的 `dict[str, int]` 会做宽松强制转换
        （`"1280"` → 1280、`True` → 1、`1280.0` → 1280），先于强转校验才能让
        "字符串 / 布尔尺寸"这类明显笔误被看见，而不是被抹平成看似合法的整数。

        未知键**直接拒绝**而非 warning：`viewport` 只喂给 Playwright 的 `new_context`，
        多出来的键必然意味着配置写错（如拼错 `wdith`、误以为支持 `device_scale_factor`），
        而 Playwright 会静默退回默认视口——用户却以为改动生效了。
        """
        if not isinstance(value, dict):
            raise ValueError(f"browser.viewport 必须是映射: {value!r}")
        unknown = sorted(set(value) - {"width", "height"})
        if unknown:
            raise ValueError(
                f"browser.viewport 含未知键 {unknown}（仅支持 width / height）——"
                "拼错键会让 Playwright 退回默认视口，属静默失效"
            )
        for key in ("width", "height"):
            if key not in value:
                raise ValueError(f"browser.viewport 缺少 {key!r}（需同时给出 width 与 height）")
            size = value[key]
            if isinstance(size, bool) or not isinstance(size, int) or size <= 0:
                raise ValueError(f"browser.viewport[{key!r}] 必须是正整数: {size!r}")
        return value


class RetryConfig(_StrictModel):
    """模型调用的指数退避重试参数（D25）。

    重试**次数**由同段落的 `max_retries` 控制（0 = 不重试）；本模型只承载退避节奏。
    仅瞬态故障（429 / 超时 / 连接失败 / 5xx）会重试，Fatal（401/403/400/404）直接抛。

    - base_delay_s / max_delay_s: 第 n 次重试等待 min(max_delay_s, base_delay_s * 2^n)；
      上限截断避免长尾重试把 CI 拖死。
    - jitter: 是否在 [0, delay] 内取随机（full jitter），避免多 worker 同时重试形成风暴。
    """

    base_delay_s: _NoBoolFloat = Field(default=0.5, ge=0.0)
    max_delay_s: _NoBoolFloat = Field(default=8.0, ge=0.0)
    jitter: bool = True

    @model_validator(mode="after")
    def _validate_bounds(self) -> RetryConfig:
        """上限不得小于起点（否则 base 永远不生效，退化为固定上限）。"""
        if self.max_delay_s < self.base_delay_s:
            raise ValueError(
                f"retry.max_delay_s ({self.max_delay_s}) 不能小于 "
                f"retry.base_delay_s ({self.base_delay_s})"
            )
        return self


class CircuitBreakerConfig(_StrictModel):
    """模型调用的熔断器参数（D25）。

    连续 `failure_threshold` 次**逻辑调用**最终失败（仅瞬态）后打开；冷却 `cooldown_s`
    内直接抛 `CircuitOpenError` 走既有降级链；冷却后放单个半开探针。
    熔断状态是**单进程**的：xdist 各 worker 各自独立（不跨进程共享）。
    """

    enabled: bool = True
    failure_threshold: _NoBoolInt = Field(default=3, ge=1)
    cooldown_s: _NoBoolFloat = Field(default=30.0, gt=0.0)


class LLMConfig(_StrictModel):
    """LLM 配置。

    - enabled: 模型能力总开关。False 或缺少 API key 时，诊断退回规则式、语义策略被跳过（等价于完全不启用模型能力的基线行为）。
    - provider / model / base_url: OpenAI 兼容接口，可指向 OpenAI / DeepSeek / Qwen / 智谱等。
      **base_url 与 model 必须与 api_key_env 指向的密钥属同一平台**，否则一律 401/404
      （实测：把 CommandCode 的 key 指向 api.deepseek.com 会得到
      `模型调用失败: AuthenticationError`）。
    - api_key_env: 从环境变量名读取密钥（如 OPENAI_API_KEY），不写明文。
    - timeout_s / max_tokens / max_retries: 此前写死在客户端签名里，
      且本模型 `extra='forbid'` 使用户无法在 `llm:` 段配置它们。VLM 侧已因同类问题
      （曾用 20s/500 导致超时/截断）放宽过，LLM 侧对齐配置入口。
    - retry / circuit_breaker（D25）: 自研退避重试与熔断参数。`max_retries`
      语义明确为"自研重试次数"（openai SDK 自带重试固定关闭，避免双层重试放大付费调用）；
      仅瞬态故障重试，Fatal 直接抛；熔断打开后由既有降级链接管。详见 `llm/resilience.py`。
    - max_tokens_field: 输出上限**字段名**，`max_tokens`（默认，兼容 DeepSeek/Qwen 等
      既有端点）或 `max_completion_tokens`（新推理模型族）。两者互斥，客户端**只发其中一个**；
      选 `max_completion_tokens` 时模型族不接受自定义 temperature，客户端会省略该参数（并把
      被忽略的配置值记 warning）。切换字段名等价于声明"目标模型族不同"，属显式选择。
    """

    enabled: bool = True
    provider: str = "openai"
    model: str = "deepseek-v4-flash"
    api_key_env: str = "OPENAI_API_KEY"
    base_url: str | None = "https://api.deepseek.com"
    temperature: _NoBoolFloat = Field(default=0.0, ge=0.0, le=2.0)
    timeout_s: _NoBoolFloat = Field(default=15.0, gt=0)
    max_tokens: _NoBoolInt = Field(default=2000, gt=0)
    max_tokens_field: Literal["max_tokens", "max_completion_tokens"] = "max_tokens"
    max_retries: _NoBoolInt = Field(default=2, ge=0)
    # D25：退避重试节奏与熔断参数（与 vision 各自独立，端点故障互不影响）
    retry: RetryConfig = RetryConfig()
    circuit_breaker: CircuitBreakerConfig = CircuitBreakerConfig()

    @field_validator("provider", "model", "api_key_env")
    @classmethod
    def _validate_identifiers(cls, value: str, info) -> str:
        return _validate_non_blank(value, f"llm.{info.field_name}")

    @field_validator("base_url")
    @classmethod
    def _validate_base_url(cls, value: str | None) -> str | None:
        return _validate_http_url(value, "llm.base_url")


class ProbeConfig(_StrictModel):
    """自愈触发前的快速探测（2026-11-12）。

    **为什么需要**：开启自愈时，定位失败要先等满 Playwright 默认超时（30s）才进入自愈闭环，
    单条失效步骤因此 +30s（用例内实测 30.63s → 0.63s），CI 场景不可接受。快速探测先以
    `timeout_ms` 的短超时判断目标是否"当下可用"：不可用即**立刻**进入自愈，不必等满默认超时。

    **为什么不改变语义**：探测只决定"多快到达同一个结论"，不改变结论本身——
    - 探测通过 → 走原生动作（与未开启本功能完全一致）；
    - 探测超时 → 走自愈闭环（与等满 30s 超时后的路径一致）。
    探测本身是 best-effort：任何异常只记 debug 并回退原生等待，不引入新的失败源。

    - enabled: 总开关，默认 True；置 False 恢复"等满默认超时"的旧行为（零回归）。
    - timeout_ms: 探测超时（毫秒）。默认 2500：足够覆盖正常慢加载，又远小于 30s 默认超时。
      **注意**：配得比页面正常加载还短，会让"慢但最终会出现"的元素提前触发自愈
      （不会直接失败——自愈无果仍按 `on_uncertain` 兜底），团队应按被测系统调优。
    """

    enabled: bool = True
    timeout_ms: _NoBoolInt = Field(default=2500, gt=0)


class ActionWaitConfig(_StrictModel):
    """动作前置智能等待。

    - enabled: 动作（click/fill 等 HEALABLE）执行前是否先做一次短稳等待。
      **默认 False**——保持"POM 显式调用 wait_until_stable"的既有行为（不改变默认动作语义），
      零侵入；需要"默认融入"的团队开启即可。
    - timeout_ms / stable_ms: 短稳等待参数，复用 engine/smart_wait.py 的 wait_until_stable。
      等待是增强而非正确性前提：失败仅记 debug、不阻塞动作（避免把等待变成新的超时源）。
      值域在加载期校验：`timeout_ms=0` 会被 Playwright 当作"不超时"，
      让等待失去上界；`poll_ms<=0` 会变成忙等。
    """

    enabled: bool = False
    timeout_ms: _NoBoolInt = Field(default=2000, gt=0)
    stable_ms: _NoBoolInt = Field(default=300, ge=0)

    @model_validator(mode="after")
    def _validate_bounds(self) -> ActionWaitConfig:
        """稳定判定窗口必须严格小于总超时，否则可见性等待与稳定判定必然冲突超时。"""
        if self.stable_ms >= self.timeout_ms:
            raise ValueError(
                f"action_wait.stable_ms ({self.stable_ms}) 必须 < timeout_ms ({self.timeout_ms})"
            )
        return self


class ZeroShotSemanticConfig(_StrictModel):
    """L2.5 零样本候选打分配置（阶段 3；硬绑 embedding.is_semantic is True）。

    - enabled: 默认 True；在默认 ngram 向量后端下完全不触发（零行为变化），切换 fastembed 后开箱即用。
    - min_sim: 零样本候选最低余弦相似度门槛（基于真实 BAAI/bge-small-zh-v1.5 反义词实测收紧为
      0.80：同域反义按钮余弦可达 0.684–0.792，如「取消订单↔提交订单 0.754」「退出登录↔立即登录 0.792」，
      守住 0.80 宁可让 a1a 0.655 落回 LLM 稳妥判别，也绝不把门放宽到反义词误点区间）。
    - min_margin: top1 与 top2 最小余弦间隔（默认 0.05，页内 >=2 个带文本交互候选时生效，拦截
      反义/同名按钮聚集，如 a3 重复删除按钮）。
    """

    enabled: bool = True
    min_sim: float = Field(default=0.80, ge=0.0, le=1.0)
    min_margin: float = Field(default=0.05, ge=0.0, le=1.0)


_VECTOR_CALIBRATION_BUCKET_PREFIXES = frozenset({"semantic_l25", "semantic_l3"})


class CalibrationBucketParams(_StrictModel):
    """单个 `(calibration_key, embedding_version)` 分桶的校准参数（阶段 5 P2-3）。"""

    method: Literal["identity", "temperature", "platt", "isotonic"] = "identity"
    status: Literal["uncalibrated", "calibrated"] = "uncalibrated"
    sample_count: _NoBoolInt = Field(default=0, ge=0)
    embedding_version: str = ""
    temperature: _NoBoolFloat = Field(default=1.0, gt=0.0)
    platt_a: _NoBoolFloat = Field(default=1.0, gt=0.0)
    platt_b: _NoBoolFloat = 0.0
    iso_x: list[float] = Field(default_factory=list)
    iso_y: list[float] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_isotonic(self) -> CalibrationBucketParams:
        if (
            not math.isfinite(self.temperature)
            or not math.isfinite(self.platt_a)
            or not math.isfinite(self.platt_b)
        ):
            raise ValueError("校准参数 temperature / platt_a / platt_b 必须为有限数值")
        if self.method == "isotonic":
            if len(self.iso_x) < 2 or len(self.iso_x) != len(self.iso_y):
                raise ValueError("isotonic 校准要求 iso_x 与 iso_y 等长且至少 2 个点")
            if any(not math.isfinite(x) for x in self.iso_x) or any(
                not math.isfinite(y) for y in self.iso_y
            ):
                raise ValueError("isotonic iso_x / iso_y 不得包含 NaN 或 Inf")
            if any(self.iso_x[i] >= self.iso_x[i + 1] for i in range(len(self.iso_x) - 1)):
                raise ValueError("isotonic iso_x 必须严格递增（同 x 需先加权合并）")
            if any(not (0.0 <= y <= 1.0) for y in self.iso_y):
                raise ValueError("isotonic iso_y 必须落在 [0, 1]")
            if any(self.iso_y[i] > self.iso_y[i + 1] + 1e-12 for i in range(len(self.iso_y) - 1)):
                raise ValueError("isotonic iso_y 必须单调非递减")
        return self


class CalibrationConfig(_StrictModel):
    """按向量版本分桶的三档防过拟合置信度校准配置（阶段 5 P2-3，默认关闭零回归）。

    - prob_threshold / prob_early_accept：启用校准后的全局后验概率门槛（所有已校准桶共享同一
      概率尺度 P(真自愈 | score)，与既有原始分门槛 `healing.accept_threshold()` / `early_accept_for()`
      严格双轨拆分）；
    - uncalibrated_prob_cap：`<50` 样本或未校准桶走独立降级通道时的对外展示概率封顶（不参与
      原分核验，防错杀）；
    - buckets：非向量策略用 `<calibration_key>`；向量策略 `semantic_l25` / `semantic_l3`
      必须使用 `<calibration_key>@<non-empty-embedding_version>`。
    """

    enabled: bool = False
    prob_threshold: float = Field(default=0.65, ge=0.0, le=1.0)
    prob_early_accept: float = Field(default=0.85, ge=0.0, le=1.0)
    uncalibrated_prob_cap: float = Field(default=0.75, ge=0.0, le=1.0)
    buckets: dict[str, CalibrationBucketParams] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _validate_calibration(self) -> CalibrationConfig:
        if self.prob_early_accept <= self.prob_threshold:
            raise ValueError("calibration.prob_early_accept 应 > calibration.prob_threshold")
        for key in self.buckets:
            stripped = key.strip()
            if stripped != key or not stripped:
                raise ValueError(f"校准桶键 {key!r} 不得为空或含首尾空白")
            if stripped in _VECTOR_CALIBRATION_BUCKET_PREFIXES:
                raise ValueError(
                    f"向量策略校准桶键 {key!r} 必须包含非空 embedding_version"
                    f"（格式：{key}@<embedding_version>）"
                )
            if "@" in key:
                prefix, ver = key.split("@", 1)
                if prefix != prefix.strip() or ver != ver.strip() or not prefix or not ver:
                    raise ValueError(
                        f"校准桶键 {key!r} 格式非法：'@' 两侧不得为空或包含空白（禁止空向量版本桶）"
                    )
                if prefix not in _VECTOR_CALIBRATION_BUCKET_PREFIXES:
                    raise ValueError(
                        f"非向量策略校准桶键 {key!r} 不允许带 '@' 版本后缀"
                        f"（仅 {sorted(_VECTOR_CALIBRATION_BUCKET_PREFIXES)} 使用 @<embedding_version>）"
                    )
        return self


class HealingConfig(_StrictModel):
    """自愈行为配置。

    - enabled: 插件总开关。False 时 HealingPage 透传为原生行为，不触发任何修复。
    - on_uncertain: AI 不确定（置信度 < confidence_threshold）时的兜底策略（决策 D6）。
      use_fallback=用人工备用定位器（默认，CI 友好）；pause=交互模式下暂停等人工；fail=快速失败。
    - early_accept_threshold: "早接受"阈值（策略短路）。某策略置信度达到该值即立即采纳，
      不再尝试后续（更贵的）策略，省 LLM/VLM 调用。应 > confidence_threshold。
    - exclude_url_patterns: 高风险页豁免——URL 匹配任意 glob 模式则不触发自愈
      （支付 / 强授权 / 审计类页面误改代价高，通常不自愈）。如 ["*://*/pay*", "*://*/admin*"]。
    - dry_run: 仅报告不执行——只生成修复建议（写 fix-proposals），不实际换定位器重试、
      不持久化知识，供人审后手动采纳。
    - fix_proposals: 修复成功后输出「原→新」PR 化建议清单（Markdown/JSON，不自动改库），
      人确认后才合入代码。默认关闭；开启后每次成功自愈追加一条建议。
    - llm_diagnose_threshold: LLM 归因触发阈值。低于该值的"成功"修复（置信度落在
      [confidence_threshold, llm_diagnose_threshold) 区间）也补一次 LLM 诊断，丰富审计与人审清单；
      应 > confidence_threshold。策略链全失败时无条件触发 LLM 归因（不依赖本阈值）。
    - strategy_thresholds / strategy_early_accept: 按策略独立阈值。键为策略名
      （heuristic / semantic / visual，可插拔注册表），缺省回退全局 confidence_threshold /
      early_accept_threshold。**采纳裁决逐候选进行**：每个候选先按自己策略的阈值过滤，合格者
      才参与"取最优"——高置信但未达自身阈值的候选不会遮蔽低置信但已达标的候选；未知名键宽待
      （回退全局，便于先调配置再看行为），但由 `agent/fix_generator.py` 在调度时记一次
      warning（与 strategy_order 的处理对称）。
    - shrink_self_reported: 置信度归一化的可选保守收缩。开启后对自报型策略
      （LLM 语义自报段）做 raw² 收缩，缓解自报虚高被直接采纳；默认关闭（保持既有采纳行为
      不变），待真实模型校准数据沉淀后再启用（见 agent/confidence.py）。
    - probe: 自愈触发前的快速探测（`ProbeConfig`）。默认开启——定位失败不必等满 Playwright
      默认超时（30s）才进自愈，改为先以短超时（默认 2.5s）探测；探测不改变"是否自愈"的
      判断口径，只缩短到达结论的时间。见 `ProbeConfig` 与 engine/healing_locator.py。
    """

    enabled: bool = True
    strategy_order: list[str] = ["heuristic", "semantic", "visual"]
    knowledge_first: bool = True
    confidence_threshold: float = 0.6
    early_accept_threshold: float = 0.85
    llm_diagnose_threshold: float = 0.75
    strategy_thresholds: dict[str, float] = {}
    strategy_early_accept: dict[str, float] = {}
    shrink_self_reported: bool = False
    on_uncertain: Literal["use_fallback", "pause", "fail"] = "use_fallback"
    exclude_url_patterns: list[str] = []
    dry_run: bool = False
    fix_proposals: bool = False
    action_wait: ActionWaitConfig = ActionWaitConfig()  # 动作前置智能等待（默认关闭）
    probe: ProbeConfig = ProbeConfig()  # 自愈触发前的快速探测（默认开启）
    zero_shot_semantic: ZeroShotSemanticConfig = (
        ZeroShotSemanticConfig()
    )  # L2.5 零样本打分（仅语义向量生效）
    calibration: CalibrationConfig = (
        CalibrationConfig()
    )  # 阶段 5：按向量版本分桶的置信度校准（默认关闭零回归）

    def accept_threshold(self, strategy: str) -> float:
        """该策略的**原始分**采纳门槛（raw_threshold）：strategy_thresholds 命中则用之，否则回退全局。"""
        return self.strategy_thresholds.get(strategy, self.confidence_threshold)

    def early_accept_for(self, strategy: str) -> float:
        """该策略的**原始分**早接受短路门槛（raw_early_accept）：strategy_early_accept 命中则用之，否则回退全局。"""
        if strategy in self.strategy_early_accept:
            return self.strategy_early_accept[strategy]
        return max(self.early_accept_threshold, self.accept_threshold(strategy))

    @field_validator("strategy_order")
    @classmethod
    def _validate_strategy_order(cls, value: list[str]) -> list[str]:
        """拒绝空策略名与重复项，避免同一策略在一轮内重复调度。"""
        seen: set[str] = set()
        for name in value:
            if not name or not name.strip():
                raise ValueError(f"healing.strategy_order 不得包含空策略名: {value!r}")
            if name in seen:
                raise ValueError(f"healing.strategy_order 包含重复策略名 {name!r}: {value!r}")
            seen.add(name)
        return value

    @model_validator(mode="after")
    def _validate_thresholds(self) -> HealingConfig:
        """阈值层级约束：值域 [0,1]、early_accept > confidence、llm_diagnose > confidence、按策略同构（防配置倒挂）。"""
        # 全局三阈值补 [0,1] 值域校验——confidence_threshold 配成负数会使所有
        # 候选（含 0 置信度垃圾修复）被无条件采纳，>1 则自愈永不采纳，均为静默错误门控。
        for name in ("confidence_threshold", "early_accept_threshold", "llm_diagnose_threshold"):
            value = getattr(self, name)
            if not (0.0 <= value <= 1.0):
                raise ValueError(f"{name} 超出 [0, 1] 值域: {value}")
        if self.early_accept_threshold <= self.confidence_threshold:
            raise ValueError("early_accept_threshold 应 > confidence_threshold")
        if self.llm_diagnose_threshold <= self.confidence_threshold:
            raise ValueError("llm_diagnose_threshold 应 > confidence_threshold")
        # 按策略阈值——值域 [0,1] 且同一策略的 early_accept 必须 > 有效 accept（防单侧配置倒挂）
        for key, value in list(self.strategy_thresholds.items()) + list(
            self.strategy_early_accept.items()
        ):
            if not (0.0 <= value <= 1.0):
                raise ValueError(f"按策略阈值 {key!r} 超出 [0, 1] 值域: {value}")
        for key, early in self.strategy_early_accept.items():
            accept = self.accept_threshold(key)
            if early <= accept:
                raise ValueError(
                    f"strategy_early_accept[{key!r}] 应 > 有效采纳阈值 ({early} <= {accept})"
                )
        return self


class SemanticKnowledgeConfig(_StrictModel):
    """知识库语义检索（L3）的阈值配置（2026-11-12）。

    此前这 4 个阈值是 `agent/strategies/semantic.py` 里的模块级常量，调一次要改代码。
    外置为配置后可按被测系统的真实分布标定，不必发版。

    - min_sim: 进入检索的最低相似度。低于它的案例根本不参与（省一次人审清单写入）。
    - fresh_sim / fresh_days: 「新鲜窗口」内的自动采纳阈值与窗口天数。冷启动阶段放宽
      （未人审的案例也能复用），窗口期外必须已人审才采纳。
    - verified_sim: 已人审案例的自动采纳阈值（人审过的可以放宽，但仍要求较高相似度）。

    **层级约束**：`0 <= min_sim <= fresh_sim <= verified_sim <= 1`。倒挂（如 verified 比
    fresh 还低）意味着"更严的信任条件反而更容易采纳"，属配置错误，加载期直接报错。
    """

    min_sim: _NoBoolFloat = Field(default=0.75, ge=0.0, le=1.0)
    verified_sim: _NoBoolFloat = Field(default=0.92, ge=0.0, le=1.0)
    fresh_sim: _NoBoolFloat = Field(default=0.80, ge=0.0, le=1.0)
    fresh_days: _NoBoolInt = Field(default=7, ge=0)

    @model_validator(mode="after")
    def _validate_ordering(self) -> SemanticKnowledgeConfig:
        """阈值不得倒挂：min_sim <= fresh_sim <= verified_sim。"""
        if self.min_sim > self.fresh_sim:
            raise ValueError(
                f"knowledge.semantic.min_sim ({self.min_sim}) 应 <= fresh_sim ({self.fresh_sim})："
                "否则「进入检索」的门槛高于「自动采纳」门槛，后者永远不可达"
            )
        if self.fresh_sim > self.verified_sim:
            raise ValueError(
                f"knowledge.semantic.fresh_sim ({self.fresh_sim}) 应 <= verified_sim "
                f"({self.verified_sim})：未人审的案例不应比已人审的更容易被采纳"
            )
        return self


class KnowledgeConfig(_StrictModel):
    """知识库配置。

    - backend: memory=进程内（测试/临时）；sqlite=持久化（默认，重启后仍可命中复用）。
    - path: sqlite 数据库文件路径（.cache/ 已 gitignore）。
    - semantic: L3 语义检索阈值（`SemanticKnowledgeConfig`）。
    - write_negative_feedback: L1/L3 复用失败经保守 4 重门控确认后是否回写 fail_count（不稳定 CI
      可设 False 或用环境变量 `SELFHEAL_WRITE_NEGATIVE_FEEDBACK=false` 单次覆写，防 flaky 污染共享库）。
    """

    backend: Literal["memory", "sqlite"] = "sqlite"
    path: str = ".cache/knowledge.db"
    semantic: SemanticKnowledgeConfig = SemanticKnowledgeConfig()
    write_negative_feedback: bool = True


_TRUTHY_ENV = frozenset({"1", "true", "yes", "on"})
_FALSY_ENV = frozenset({"0", "false", "no", "off"})


def parse_env_bool(name: str, default: bool = False) -> bool:
    """统一解析布尔环境变量（未设置/纯空白返回 default；非法值抛 ValueError）。"""
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return bool(default)
    norm = raw.strip().lower()
    if norm in _TRUTHY_ENV:
        return True
    if norm in _FALSY_ENV:
        return False
    raise ValueError(f"{name} 取值非法: {raw!r}（仅接受 true/1/yes/on/false/0/no/off）")


def should_write_negative_feedback(cfg: KnowledgeConfig) -> bool:
    """判定当前是否允许回写复用负反馈：遵循标准 env > config 双向覆写规则。"""
    return parse_env_bool(
        "SELFHEAL_WRITE_NEGATIVE_FEEDBACK", default=bool(cfg.write_negative_feedback)
    )


class VisionConfig(_StrictModel):
    """视觉模型配置（VLM）。

    model=qwen3-vl-plus（备选 qwen3.8-flash）；key 从 api_key_env
    指定的环境变量读取（参数化，绝不硬编码 / 提交 git）。
    - base_url 默认为 **DashScope 公共 compatible-mode 端点**（可移植默认）；专属百炼 MaaS
      实例端点属环境特定配置，放 gitignore 的 `config/settings.yaml`（勿写进代码默认值）。
    - timeout_s / max_tokens: plus 级模型响应慢于 flash、视觉描述更长，默认放宽
      （实测 20s/500 曾导致被测系统场景 VLM 调用超时/截断而自愈失败）。
    - max_retries: 显式重试次数，0 表示不重试；此前静默继承
      openai SDK 默认值（2 → 一次失败最多 3 次付费调用）。
    - max_image_bytes: 单次请求图片体积护栏。`full_page` 长截图可达数 MB，
      base64 再 ×1.33，超服务端上限即 400 → 视觉策略"永不生效"。超限时经 Pillow 降质/缩放转 JPEG
      （Pillow 未安装则记 warning 后按原图发送）。
    """

    enabled: bool = True
    provider: str = "openai"
    model: str = "qwen3-vl-plus"
    api_key_env: str = "DASHSCOPE_API_KEY"
    base_url: str | None = "https://dashscope.aliyuncs.com/compatible-mode/v1"
    temperature: _NoBoolFloat = Field(default=0.0, ge=0.0, le=2.0)
    timeout_s: _NoBoolFloat = Field(default=60.0, gt=0)
    max_tokens: _NoBoolInt = Field(default=1000, gt=0)
    max_tokens_field: Literal["max_tokens", "max_completion_tokens"] = "max_tokens"
    max_retries: _NoBoolInt = Field(default=2, ge=0)
    max_image_bytes: _NoBoolInt = Field(default=1_500_000, gt=0)
    # D25：VLM 独立退避/熔断（与 LLM 端点隔离：一方故障不影响另一方）
    retry: RetryConfig = RetryConfig()
    circuit_breaker: CircuitBreakerConfig = CircuitBreakerConfig()

    @field_validator("provider", "model", "api_key_env")
    @classmethod
    def _validate_identifiers(cls, value: str, info) -> str:
        return _validate_non_blank(value, f"vision.{info.field_name}")

    @field_validator("base_url")
    @classmethod
    def _validate_base_url(cls, value: str | None) -> str | None:
        return _validate_http_url(value, "vision.base_url")


class EmbeddingConfig(_StrictModel):
    """Embedding 配置（知识库语义化的向量来源）。

    - method：向量化实现。`ngram`=本地确定性向量（v1，零网络/零费用/<10ms，默认）；
      `fastembed`=本地 ONNX 语义向量（v2，默认 `BAAI/bge-small-zh-v1.5`，缺包或断网无缓存时
      运行时自动降级回 `ngram`）。
    - model_name / cache_dir / local_files_only：仅 `fastembed` 使用；相对 `cache_dir` 随
      `load_settings` 解析至项目根，`None` 走 fastembed 默认缓存目录。
    - 绝不在热路径调用 API text-embedding（延迟 + 成本）。
    """

    enabled: bool = True
    method: Literal["ngram", "fastembed"] = "ngram"
    dim: _NoBoolInt = 512
    model_name: str = "BAAI/bge-small-zh-v1.5"
    cache_dir: str | None = None
    local_files_only: bool = False

    @model_validator(mode="after")
    def _validate_dim(self) -> EmbeddingConfig:
        """dim 必须为正整数：0 在 NgramEmbedding 取模处除零崩溃，负数产生负索引错向量。"""
        if self.dim < 1:
            raise ValueError(f"embedding.dim 必须为正整数: {self.dim}")
        return self

    @model_validator(mode="after")
    def _validate_method(self) -> EmbeddingConfig:
        """未实现的 method 在加载期报错，不留"配置生效但能力静默缺失"的状态。"""
        if self.method not in _IMPLEMENTED_EMBEDDING_METHODS:
            raise ValueError(
                f"embedding.method={self.method!r} 尚未实现（当前可用: "
                f"{sorted(_IMPLEMENTED_EMBEDDING_METHODS)}）——配成未实现方法会让语义检索"
                "静默失效，故直接拒绝；需要本地模型向量请等 v2（见 llm/embedding.py 升级路径）"
            )
        return self


class SutConfig(_StrictModel):
    """被测系统（system under test）配置。

    - base_url: 前端地址（UI 自动化打开的入口；票多星管理端与客户端商城同一 SPA：
      管理端登录 `/login`、客户端商城 `/shop` 与 `/shop/login`）。
    - api_base_url: 后端 API 地址——**非被测对象**，仅用于测试数据造数/清理与落库校验。
    - admin_username_env / admin_password_env: 管理端管理员凭证的环境变量名（与
      LLMConfig.api_key_env 同款参数化约定，明文绝不入库）。
    - customer_username / customer_password_env: 客户端商城用例账号——首次由 e2e
      fixture 经 `POST /api/user/register` 注册，之后登录复用；用户名固定、密码走环境变量。

    角色语义：
    - **admin = 平台管理员**（userLevel=10）——管理端登录后可管理票务/订单/用户，
      UI 测试与 API 造数/清理都使用它；
    - **客户 = 商城买家**（userLevel=1）——`/shop` 浏览与下单的角色，客户端用例使用。
    """

    name: str = "票多星"
    base_url: str = "http://localhost:3001"
    # 占位默认（可移植）；实际后端地址属环境特定配置，放 gitignore 的
    # `config/settings.yaml`——内网拓扑不应进代码默认值 / 提交 git。
    api_base_url: str = "http://localhost:8088/api"
    admin_username_env: str = "BOOKING_ADMIN_USERNAME"
    admin_password_env: str = "BOOKING_ADMIN_PASSWORD"
    customer_username: str = "selfheal_customer"
    customer_password_env: str = "BOOKING_CUSTOMER_PASSWORD"


DEFAULT_REPLAY_REDACT_PATTERNS: tuple[str, ...] = (
    r"(?<!\d)1[3-9]\d{9}(?!\d)",  # 11 位中国大陆手机号
    r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}",  # 邮箱
    r"\bORD-[A-Za-z0-9_-]+\b",  # 订单号 ORD-\w+
    r"(?i)(?:\bbearer\s+[A-Za-z0-9._~+/=-]{8,}|['\"]?\b(?:api[_-]?key|access[_-]?token|auth[_-]?token|secret|token)['\"]?\s*[:=]\s*['\"]?[A-Za-z0-9._~+/=-]{8,}['\"]?|\b(?:sk|pk)[_-][A-Za-z0-9._-]{12,})",  # Bearer / JSON 与 KV 显式凭据 / sk- pk- 密钥（兼容 Base64 '=' 尾部且不误伤普通 DOM ID）
    r"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{6,}\.eyJ[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{8,}(?![A-Za-z0-9_-])",  # 三段式裸 JWT
)


class ReplayConfig(_StrictModel):
    """LLM / VLM 确定性录制与回放缓存配置（阶段 2）。

    - mode: off=关闭（默认，零开销）；record=录制（命中复用，未命中调真实模型后落盘）；
      replay=离线回放（无密钥/无 SDK 可运行，未命中抛 UnavailableError）。
    - cache_dir: 缓存根目录（.cache/llm-replay，已 gitignore，相对路径按项目根解析）。
    - key_mode: snapshot=离线固定快照键（含图 SHA-256）；scenario=在线 E2E 场景键
      （依赖 replay_scenario_scope 注入 scenario_id，缺失直接抛 ValueError）。
    - redact_patterns: 写盘前对 prompt 文本脱敏及对 response 做 PII 告警扫描的正则表。
    - overwrite: record 模式下是否覆写已存在的同键缓存条目。
    """

    mode: Literal["off", "record", "replay"] = "off"
    cache_dir: str = ".cache/llm-replay"
    key_mode: Literal["snapshot", "scenario"] = "snapshot"
    redact_patterns: list[str] = Field(default_factory=lambda: list(DEFAULT_REPLAY_REDACT_PATTERNS))
    overwrite: bool = False

    @field_validator("mode", mode="before")
    @classmethod
    def _coerce_yaml_off(cls, value: Any) -> Any:
        """兼容 PyYAML (YAML 1.1) 把未加引号的 `mode: off` 解析成 bool False。"""
        return "off" if value is False else value

    @field_validator("redact_patterns")
    @classmethod
    def _validate_redact_patterns(cls, patterns: list[str]) -> list[str]:
        """启动期校验所有脱敏正则合法性，避免跑到半途触发录放才炸。"""
        for idx, pattern in enumerate(patterns):
            try:
                re.compile(pattern)
            except re.error as exc:
                raise ValueError(
                    f"replay.redact_patterns[{idx}] 正则非法: {pattern!r} ({exc})"
                ) from exc
        return patterns


class Settings(_StrictModel):
    """顶层配置模型。

    extra='forbid'：yaml 里有但 Settings 未建模的字段会在加载期报错，
    而非被 pydantic 静默丢弃，杜绝"死配置"漂移。execution / reporting 段
    **有意不建模**（无对应运行时需求），配置示例中也不得出现相关键。
    """

    # extra='forbid' 继承自 _StrictModel，由顶层统一下发到全部子模型
    browser: BrowserConfig = BrowserConfig()
    llm: LLMConfig = LLMConfig()
    healing: HealingConfig = HealingConfig()
    knowledge: KnowledgeConfig = KnowledgeConfig()
    vision: VisionConfig = VisionConfig()
    embedding: EmbeddingConfig = EmbeddingConfig()
    replay: ReplayConfig = ReplayConfig()
    sut: SutConfig = SutConfig()  # 被测系统（票多星票务平台）


def _resolve_relative(raw: str, *, base_root: Path = PROJECT_ROOT) -> str:
    """把已知路径字段的**相对**取值解析到 `base_root`；绝对路径与 SQLite 特殊串原样返回。

    - 空串 / 空白：原样返回（空值由消费方判断，不在这里编造路径）；
    - SQLite 内存库与 URI（`:memory:` / `file:...`）：原样保留，绝不拼进文件系统路径；
    - `~` 展开后再判断绝对性（`Path.is_absolute()` 不认 `~`）；
    - Windows 下缺盘符根相对路径（`/foo`、`\\foo`）与盘符相对路径（`C:foo`）在 `pathlib` 中
      `is_absolute()` 为 False 且与 `base_root` 拼接会静默丢弃 `base_root`，直接报
      ``ValueError`` 拦截；
    - 解析失败（非法路径）抛 ``ValueError`` 并带上原值：宁可加载失败，也不返回一个
      看似正常却指向 CWD 的路径（避免静默失败）。
    """
    if not raw or not raw.strip():
        return raw
    stripped = raw.strip()
    if stripped == ":memory:" or stripped.startswith("file:"):
        return stripped
    try:
        candidate = Path(stripped).expanduser()
    except (OSError, ValueError) as exc:
        raise ValueError(f"配置路径无法解析为绝对路径: {raw!r}（基准根 {base_root}）") from exc
    if candidate.is_absolute():
        return str(candidate)
    if candidate.drive or candidate.root:
        raise ValueError(
            f"配置路径禁止使用缺盘符根相对路径或盘符相对路径（请写相对路径或带盘符绝对路径）: {raw!r}"
        )
    try:
        return str((base_root / candidate).resolve())
    except (OSError, ValueError) as exc:
        raise ValueError(f"配置路径无法解析为绝对路径: {raw!r}（基准根 {base_root}）") from exc


def resolve_settings_paths(settings: Settings, *, base_root: Path = PROJECT_ROOT) -> None:
    """就地归一 `_PATH_FIELDS` 声明的相对路径至 `base_root`（供 load_settings 与插件层共用）。"""
    for section_name, field_name in _PATH_FIELDS:
        section = getattr(settings, section_name)
        current = getattr(section, field_name)
        if current is None:
            continue
        setattr(section, field_name, _resolve_relative(current, base_root=base_root))


def _resolve_known_paths(settings: Settings, *, base_root: Path = PROJECT_ROOT) -> Settings:
    """就地归一 `_PATH_FIELDS` 声明的相对路径，返回同一实例便于链式使用。"""
    resolve_settings_paths(settings, base_root=base_root)
    return settings


def load_settings(path: Path | str = DEFAULT_CONFIG_PATH, *, load_env: bool = True) -> Settings:
    """加载并校验配置；文件不存在时返回默认配置（便于骨架阶段运行）。

    - `load_env`：默认 True 时按需加载 `PROJECT_ROOT / ".env"`（不覆盖已有环境变量）；
      测试或隔离场景可传 `load_env=False` 避免读磁盘 `.env`。
    - 相对路径解析：`browser.trace_dir`、`knowledge.path` 这类**指向仓库内产物**的
      路径，若配置里写的是相对路径，则在此统一以 `PROJECT_ROOT`（仓库根，由本文件位置
      推导）解析为绝对路径；显式绝对路径不做改动。

    为什么在加载期做：此前相对路径由各消费方按**进程当前工作目录（CWD）**解析，
    于是"在项目根跑"与"在 tests/ 下跑"会各自生成一份 `reports/traces` 与
    `.cache/knowledge.db`——知识库分叉后跨目录命中率骤降，且现象隐蔽（像是"没学到"）。
    对显式传参的构造（如 `Settings()` 的类默认值）不做隐式改造：那里没有"项目根"语境，
    保持字面值最不意外；需要绝对路径请走本函数。
    """
    if load_env:
        _load_dotenv_file(PROJECT_ROOT / ".env")
    path = Path(path)
    if not path.exists():
        return _resolve_known_paths(Settings())
    with path.open("r", encoding="utf-8") as f:
        raw = yaml.safe_load(f) or {}
    return _resolve_known_paths(Settings.model_validate(raw))
