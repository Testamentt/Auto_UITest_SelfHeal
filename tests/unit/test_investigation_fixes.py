# -*- coding: utf-8 -*-
# 本项目统一使用 UTF-8（无 BOM）编码。
"""单元测试：调查修复的回归护栏（不触网 / 无浏览器）。

本文件锁定的是**调查中发现并已修复的具体缺陷**，每条用例都对应一个"曾经会错"的行为，
防止回退。与 `test_bugfix_regression.py`（既有缺陷回归）互补：那边锁阈值裁决与唯一性，
这边锁语义身份 / 密钥脱敏 / 熔断跨实例 / 成本口径 / 知识库一致性。

覆盖：
1. L3 语义向量只用元素自身语义字段（同页不同元素不得互相命中）；
2. L3 身份护栏（有证据且对不上才拒绝）；
3. 异常消息不得泄露 `base_url` 内嵌密钥；
4. 瞬态异常分类覆盖 httpx / 内置超时；
5. 熔断器跨客户端实例复用（连续失败真正累计）且用例间可复位；
6. 半开探针遇 `BaseException` 必须释放（不得永久卡 HALF_OPEN）；
7. 成本口径按真实请求数（熔断短路不虚增 `llm_calls`）；
8. 知识库：去重保留信任标记、`hit_count` NULL 可累加、脏 confidence 两端同结论、
   `bump_hit(None)` 不误伤、时间字段跨格式解析一致；
9. 指纹含 hash 路由段、根 URL 归一。
"""

from __future__ import annotations

import pytest

from selfheal.agent.strategies.semantic import SemanticStrategy, _is_fresh
from selfheal.collect.collector import Scene
from selfheal.config import Settings
from selfheal.dom import ElementContext, compute_page_fingerprint
from selfheal.dom.extractor import ElementContext as _ElementContext
from selfheal.knowledge.base import parse_utc_iso, utc_now_iso, utc_now_iso_if_missing
from selfheal.knowledge.schema import RepairCase
from selfheal.knowledge.store import KnowledgeStore
from selfheal.llm._exceptions import (
    CircuitOpenError,
    TransientUnavailableError,
    classify_sdk_error,
)
from selfheal.llm.base import ChatMessage, LLMClient
from selfheal.llm.embedding import NgramEmbedding
from selfheal.llm.resilience import CircuitBreaker, CircuitState, RetryPolicy, wrap_llm_client

pytestmark = pytest.mark.unit

EMB = NgramEmbedding()


def _cos(text_a: str, text_b: str) -> float:
    """两段文本的 n-gram 余弦（与知识库检索同一算法）。"""
    import numpy as np

    va = np.frombuffer(EMB.embed(text_a), dtype=np.float32)
    vb = np.frombuffer(EMB.embed(text_b), dtype=np.float32)
    return float(va @ vb)


# ---------------------------------------------------------------------------
# 1. L3 向量输入：只用元素自身的语义字段
# ---------------------------------------------------------------------------


def _ctx(text: str, *, path: str, siblings=(), attrs=None) -> ElementContext:
    return ElementContext(
        text=text, tag_path=path, siblings=list(siblings), attrs=dict(attrs or {}), source="live"
    )


def test_semantic_text_excludes_structure_signals():
    """semantic_text 不含兄弟文本与标签路径（那是 L1 的职责）。"""
    ctx = _ctx(
        "登录",
        path="html>body>div:nth-of-type(1)>form:nth-of-type(1)>button:nth-of-type(1)",
        siblings=["取消", "忘记密码", "注册", "帮助", "首页"],
        attrs={"aria-label": "登录按钮", "data-testid": "submit"},
    )
    text = ctx.semantic_text
    assert "登录" in text
    assert "aria-label" not in text  # 只拼值，不拼属性名
    assert "登录按钮" in text and "submit" in text
    for structural in ("nth-of-type", "html", "body", "取消", "忘记密码"):
        assert structural not in text, f"结构信号混进了语义向量: {structural!r}"


def test_query_text_still_keeps_structure_for_audit():
    """全量 query_text 保留结构信息（审计/排障用），只有向量输入被收窄。"""
    ctx = _ctx("登录", path="html>body>button:nth-of-type(2)", siblings=["取消"])
    assert "取消" in ctx.query_text and "nth-of-type" in ctx.query_text


def test_same_page_different_elements_are_not_similar():
    """同一父节点下语义相反的两个按钮：仅文本余弦为 0，不得被结构信号抬到阈值以上。

    这是"自愈点错元素"的源头——旧的 query_text 输入会把它抬到 0.93+，越过
    verified_sim(0.92) 被自动采纳。
    """
    login = _ctx(
        "登录",
        path="html>body>div:nth-of-type(1)>form:nth-of-type(1)>button:nth-of-type(1)",
        siblings=["取消", "忘记密码", "注册", "帮助", "首页"],
    )
    cancel = _ctx(
        "取消",
        path="html>body>div:nth-of-type(1)>form:nth-of-type(1)>button:nth-of-type(2)",
        siblings=["登录", "忘记密码", "注册", "帮助", "首页"],
    )
    # 结构信号会制造的高相似度（证明"必须剔除"）
    assert _cos(login.query_text, cancel.query_text) > 0.9
    # 修复后：语义向量只含元素自身字段 → 无交集
    assert _cos(login.semantic_text, cancel.semantic_text) == 0.0


def test_semantic_strategy_rejects_other_element_same_page():
    """端到端：知识库沉淀的是「登录」按钮，查询「取消」不得采纳登录的定位器。"""
    store = KnowledgeStore()
    login_ctx = _ctx(
        "登录",
        path="html>body>div:nth-of-type(1)>form:nth-of-type(1)>button:nth-of-type(1)",
        siblings=["取消", "忘记密码"],
        attrs={"data-testid": "login"},
    )
    cancel_ctx = _ctx(
        "取消",
        path="html>body>div:nth-of-type(1)>form:nth-of-type(1)>button:nth-of-type(2)",
        siblings=["登录", "忘记密码"],
        attrs={"data-testid": "cancel"},
    )
    store.add_repair(
        RepairCase(
            original_selector="#login-old",
            new_selector='[data-testid="login"]',
            strategy="heuristic",
            confidence=0.95,
            page_url="https://x/login",
            page_fingerprint="pg1",
            semantic_text=login_ctx.semantic_text,
            embedding=EMB.embed(login_ctx.semantic_text),
            embedding_version=EMB.embedding_version,
            is_verified=True,  # 已人审：旧逻辑下必被自动采纳
            created_at=utc_now_iso(),
        )
    )
    strat = SemanticStrategy(
        knowledge=store,
        embedding=EMB,
        page_fingerprint="pg1",
        element_context=cancel_ctx,
    )
    assert strat._knowledge_semantic("#cancel-old") is None


def test_semantic_identity_guard_rejects_with_evidence():
    """身份护栏：repair_key 与 semantic_text 都在、但对不上 → 拒绝。"""
    store = KnowledgeStore()
    strat = SemanticStrategy(
        knowledge=store,
        embedding=EMB,
        page_fingerprint="pg1",
        element_context=_ctx("取消", path="html>body>button:nth-of-type(2)"),
    )
    case = RepairCase(
        original_selector="#x",
        new_selector="#y",
        strategy="heuristic",
        confidence=0.9,
        page_url="u",
        page_fingerprint="pg1",
        repair_key="v2:other",
        semantic_text="登录",
    )
    assert strat._identity_matches(case) is False


def test_semantic_identity_guard_allows_missing_evidence():
    """历史案例（无 semantic_text / 无 repair_key）不得被护栏整体拦死。"""
    store = KnowledgeStore()
    strat = SemanticStrategy(
        knowledge=store,
        embedding=EMB,
        page_fingerprint="pg1",
        element_context=_ctx("登录", path="html>body>button"),
    )
    legacy = RepairCase(
        original_selector="#x",
        new_selector="#y",
        strategy="heuristic",
        confidence=0.9,
        page_url="u",
    )
    assert strat._identity_matches(legacy) is True


# ---------------------------------------------------------------------------
# 2. 异常消息不得泄露密钥
# ---------------------------------------------------------------------------


def test_endpoint_label_strips_url_credentials():
    """`base_url` 内嵌 userinfo 时，只保留 host:port，不得带出密钥。"""
    exc = classify_sdk_error(
        _AuthError("bad key"),
        provider="openai",
        model="m",
        base_url="https://sk-live-SECRET@api.example.com:8443/v1",
    )
    message = str(exc)
    assert "SECRET" not in message
    assert "api.example.com:8443" in message


class _AuthError(Exception):
    status_code = 401


def test_endpoint_label_handles_bad_url_gracefully():
    """非法 URL 不应让分类本身抛错（分类是降级路径，不能成为新故障源）。"""
    exc = classify_sdk_error(_AuthError("x"), provider="p", model="m", base_url="::not a url::")
    assert "provider='p'" in str(exc)


# ---------------------------------------------------------------------------
# 3. 瞬态异常分类覆盖更广（httpx / 内置）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "exception_name",
    ["TimeoutError", "ReadTimeout", "ConnectTimeout", "ConnectError", "RemoteProtocolError"],
)
def test_transient_classification_covers_http_client_errors(exception_name):
    """httpx / 内置超时与连接类异常必须判为瞬态（可重试、进熔断计数）。

    只按 `*TimeoutError` 命名 + `exc.status_code` 判定时，这些异常会落回基类
    `UnavailableError`：既不退避重试也不计熔断，属静默降级。
    """
    exc_type = type(exception_name, (Exception,), {})
    classified = classify_sdk_error(exc_type("boom"), provider="p", model="m")
    assert isinstance(classified, TransientUnavailableError), exception_name


def test_status_code_read_from_response_object():
    """httpx 把状态码放在 `exc.response.status_code`：429/503 必须判为瞬态。"""

    class _Resp:
        status_code = 429

    class _HTTPStatusError(Exception):
        response = _Resp()

    classified = classify_sdk_error(_HTTPStatusError("too many"), provider="p", model="m")
    assert isinstance(classified, TransientUnavailableError)


def test_string_status_code_is_accepted():
    """部分网关把状态码给成字符串：`"503"` 也要能判为瞬态。"""

    class _Err(Exception):
        status_code = "503"

    classified = classify_sdk_error(_Err("x"), provider="p", model="m")
    assert isinstance(classified, TransientUnavailableError)


# ---------------------------------------------------------------------------
# 4. 熔断器跨客户端实例复用
# ---------------------------------------------------------------------------


class _FakeLLM(LLMClient):
    def __init__(self):
        self.calls = 0

    def chat(self, messages, **kwargs):
        self.calls += 1
        raise TransientUnavailableError("429")


def test_breaker_is_shared_between_client_instances():
    """两次按配置构建（≈两个用例各建 orchestrator）必须拿到**同一个**熔断器。

    否则连续失败计数在每个用例开头归零，默认阈值 3 在单次自愈（≤2 次逻辑调用）内
    永远不可达 → 熔断在实际装配路径上从不触发。
    """
    settings = Settings()
    a = wrap_llm_client(_FakeLLM(), settings.llm)
    b = wrap_llm_client(_FakeLLM(), settings.llm)
    assert a.breaker is not None
    assert a.breaker is b.breaker


def test_shared_breaker_accumulates_failures_across_instances():
    """第一个实例打出的失败，第二个实例能看见（熔断真正跨用例累计）。"""
    settings = Settings()
    settings.llm.max_retries = 0  # 每次逻辑调用 = 1 次真实尝试，便于计数
    threshold = settings.llm.circuit_breaker.failure_threshold

    first = wrap_llm_client(_FakeLLM(), settings.llm)
    for _ in range(threshold):
        with pytest.raises(TransientUnavailableError):
            first.chat([ChatMessage("user", "hi")])
    assert first.breaker.state is CircuitState.OPEN

    # 新实例（新用例）立刻被同一熔断器短路，不再发真实请求
    second_inner = _FakeLLM()
    second = wrap_llm_client(second_inner, settings.llm)
    with pytest.raises(CircuitOpenError):
        second.chat([ChatMessage("user", "hi")])
    assert second_inner.calls == 0


def test_breaker_keys_differ_by_model_or_endpoint():
    """不同端点 / 模型不得共享熔断器（一个端点故障不该拖垮另一个）。"""
    settings_a = Settings()
    settings_b = Settings()
    settings_b.llm.model = "another-model"
    breeder_a = wrap_llm_client(_FakeLLM(), settings_a.llm).breaker
    breaker_b = wrap_llm_client(_FakeLLM(), settings_b.llm).breaker
    assert breeder_a is not breaker_b


# ---------------------------------------------------------------------------
# 5. 半开探针遇 BaseException 必须释放
# ---------------------------------------------------------------------------


def test_half_open_probe_released_on_base_exception():
    """`KeyboardInterrupt` 穿经探针时也必须释放探针，否则熔断器永久卡 HALF_OPEN。

    构造：阈值 1 → 一次瞬态失败即打开；冷却后**由 `run()` 自己**放行半开探针
    （不能再手动 `before_call()`，否则它会把探针标记为"在飞"，`run()` 再调就被短路）。
    """
    from selfheal.llm.resilience import _Resilience

    def _policy() -> RetryPolicy:
        return RetryPolicy(max_retries=0, jitter=False)

    now = [0.0]
    breaker = CircuitBreaker(failure_threshold=1, cooldown_s=10.0, clock=lambda: now[0], name="T")
    breaker.record_failure()  # → OPEN
    now[0] = 11.0  # 冷却结束：下一次 run() 会放行半开探针

    def _boom():
        raise KeyboardInterrupt

    resilience = _Resilience(
        name="T",
        prefix="llm",
        policy=_policy(),
        breaker=breaker,
        stats=None,
        sleep=lambda _: None,
    )
    with pytest.raises(KeyboardInterrupt):
        resilience.run(_boom)

    # 探针已释放：回到 OPEN 并重新计时（不是永久 HALF_OPEN）
    assert breaker.state is CircuitState.OPEN
    assert breaker._probe_in_flight is False

    now[0] = 22.0  # 新冷却期结束 → 应能再次放行探针（不抛"探针进行中"）
    breaker.before_call()
    assert breaker.state is CircuitState.HALF_OPEN


# ---------------------------------------------------------------------------
# 6. 成本口径
# ---------------------------------------------------------------------------


def test_counting_proxy_does_not_count_circuit_open():
    """熔断短路时没有真实请求发出，`llm_calls` 不得 +1（否则与 attempts 互相矛盾）。"""
    from selfheal.agent.fix_generator import counting_proxy

    class _Breaker:
        def chat(self, messages, **kwargs):
            raise CircuitOpenError("open")

        def complete(self, prompt, **kwargs):
            raise CircuitOpenError("open")

        def analyze_image(self, image, prompt, **kwargs):
            raise CircuitOpenError("open")

    stats: dict[str, int] = {}
    proxy = counting_proxy(_Breaker(), "llm_calls", stats)
    with pytest.raises(CircuitOpenError):
        proxy.chat([ChatMessage("user", "hi")])
    assert stats == {}

    # 真实成功才计数
    class _Ok:
        def chat(self, messages, **kwargs):
            return "ok"

    ok_proxy = counting_proxy(_Ok(), "llm_calls", stats)
    ok_proxy.chat([ChatMessage("user", "hi")])
    assert stats == {"llm_calls": 1}


# ---------------------------------------------------------------------------
# 7. 知识库一致性契约
# ---------------------------------------------------------------------------


def test_bump_hit_ignores_none_key():
    """`bump_hit(None)` 不得给"第一条无键案例"加热度（SQLite 端 WHERE NULL 恒不命中）。"""
    store = KnowledgeStore()
    store.add_repair(
        RepairCase("#a", "#a-new", "heuristic", 0.9, "u", repair_key=None, created_at=utc_now_iso())
    )
    store.bump_hit(None)
    assert store._repairs[0].hit_count == 0


def test_dirty_confidence_does_not_crash_memory_backend():
    """非数值 confidence 在内存端按 0.0 处理（此前直接抛 ValueError 炸读路径）。"""
    store = KnowledgeStore()
    store._repairs.append(RepairCase("#o", "#n", "heuristic", "abc", "u"))  # 直插脏值
    found = store.find_repair("#o")
    assert found.confidence == 0.0


def test_created_at_empty_string_is_treated_as_missing():
    """空串 created_at 与 `None` 同语义：补当前时刻（两端读出不再分叉）。"""
    assert utc_now_iso_if_missing(None) != ""
    assert utc_now_iso_if_missing("") != ""
    assert utc_now_iso_if_missing("   ") != ""
    explicit = "2026-01-01T00:00:00+00:00"
    assert utc_now_iso_if_missing(explicit) == explicit


def test_parse_utc_iso_accepts_z_suffix_and_sqlite_space_format():
    """`Z` 后缀（Python 3.10 的 fromisoformat 不认）与 SQLite 空格格式都要能解析。"""
    for text in (
        "2026-10-13T02:41:24Z",
        "2026-10-13T02:41:24+00:00",
        "2026-10-13 02:41:24",
    ):
        parsed = parse_utc_iso(text)
        assert parsed is not None and parsed.tzinfo is not None, text


def test_is_fresh_rejects_future_timestamps():
    """未来时间戳一律"不新鲜"（否则脏案例能获得无限期免人审自动采纳权）。"""
    from datetime import datetime, timedelta, timezone

    future = (datetime.now(timezone.utc) + timedelta(days=365)).isoformat()
    assert _is_fresh(future) is False
    assert _is_fresh(utc_now_iso()) is True


# ---------------------------------------------------------------------------
# 8. 页面指纹：hash 路由与根 URL 归一
# ---------------------------------------------------------------------------


def test_page_fingerprint_distinguishes_hash_routes():
    """hash 路由 SPA 的不同页面必须落不同桶（此前所有页面 path 都是 `/`）。"""
    dom = "<html><body><button>登录</button></body></html>"
    login = compute_page_fingerprint("https://x/#/login", dom)
    order = compute_page_fingerprint("https://x/#/order", dom)
    assert login != order


def test_page_fingerprint_normalizes_root_url():
    """`https://x` 与 `https://x/` 是同一页面，不得分属两个桶。"""
    dom = "<html><body><button>登录</button></body></html>"
    assert compute_page_fingerprint("https://x", dom) == compute_page_fingerprint("https://x/", dom)


def test_page_fingerprint_ignores_plain_anchor():
    """纯锚点（`#section`）不是路由，不应让同一页面换桶。"""
    dom = "<html><body><button>登录</button></body></html>"
    plain = compute_page_fingerprint("https://x/page", dom)
    anchored = compute_page_fingerprint("https://x/page#section", dom)
    assert plain == anchored


# ---------------------------------------------------------------------------
# 9. 语义链路不因空上下文误伤
# ---------------------------------------------------------------------------


def test_semantic_strategy_empty_context_skips_l3():
    """空上下文（无语义字段）→ 不进 L3 检索（没有语义依据就不该做语义匹配）。"""
    store = KnowledgeStore()
    store.add_repair(
        RepairCase(
            "#old",
            "#new",
            "heuristic",
            0.9,
            "u",
            page_fingerprint="pg1",
            semantic_text="登录",
            embedding=EMB.embed("登录"),
            embedding_version=EMB.embedding_version,
            is_verified=True,
            created_at=utc_now_iso(),
        )
    )
    strat = SemanticStrategy(
        knowledge=store,
        embedding=EMB,
        page_fingerprint="pg1",
        element_context=_ElementContext(source="static"),  # 空
    )
    assert strat._knowledge_semantic("#old") is None


def test_semantic_strategy_scene_import_contract():
    """策略对空 DOM + 无 client 时安全返回 None（不炸）。"""
    strat = SemanticStrategy()
    assert strat.repair(Scene(url="x"), "#old", "描述") is None
