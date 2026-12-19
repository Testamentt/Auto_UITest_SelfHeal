# -*- coding: utf-8 -*-
# 本项目统一使用 UTF-8（无 BOM）编码。
"""单元测试：阶段 2 LLM/VLM 确定性录放缓存、脱敏、跨平台路径归一与采集遮罩降级。"""

from __future__ import annotations

import json
import logging
from pathlib import Path, PurePosixPath

import pytest
from pydantic import ValidationError

from selfheal.agent.context import ContextAssembler
from selfheal.agent.strategies.visual import VisualStrategy
from selfheal.collect.collector import Scene, SceneCollector
from selfheal.config import PROJECT_ROOT, BrowserConfig, ReplayConfig, Settings, load_settings
from selfheal.llm._exceptions import UnavailableError
from selfheal.llm.base import ChatMessage, LLMClient, VisionClient
from selfheal.llm.factory import get_llm_for_settings, get_vision_for_settings
from selfheal.llm.replay import (
    REPLAY_DISCLAIMER,
    ReplayLLMClient,
    ReplayStore,
    ReplayVisionClient,
    build_replay_key,
    canonicalize_messages,
    current_replay_scenario,
    replay_scenario_scope,
    resolve_replay_config,
    sanitize_text,
    scan_response_pii,
)

pytestmark = pytest.mark.unit


class _StubLLM(LLMClient):
    def __init__(self, reply: str):
        self.reply = reply
        self.calls = 0

    def chat(self, messages: list[ChatMessage], **kwargs) -> str:
        self.calls += 1
        return self.reply


class _StubVision(VisionClient):
    def __init__(self, reply: str):
        self.reply = reply
        self.calls = 0

    def analyze_image(self, image: bytes, prompt: str, **kwargs) -> str:
        self.calls += 1
        return self.reply


def test_replay_config_validation_and_browser_mask_default(tmp_path):
    """ReplayConfig 启动期校验正则、兼容 YAML False->off，遮罩归属单一为 browser.screenshot_mask_selectors。"""
    assert BrowserConfig().screenshot_mask_selectors == ["input[type='password']"]
    cfg = ReplayConfig.model_validate({"mode": False})  # PyYAML 1.1 把裸 off 解析为 False
    assert cfg.mode == "off"
    with pytest.raises(ValidationError):
        ReplayConfig.model_validate({"mode": True})
    with pytest.raises(ValidationError):
        ReplayConfig(redact_patterns=["[unclosed"])

    yaml_path = tmp_path / "settings.yaml"
    yaml_path.write_text("replay:\n  mode: off\n  cache_dir: .cache/llm-replay\n", encoding="utf-8")
    loaded = load_settings(yaml_path)
    assert loaded.replay.mode == "off"
    assert Path(loaded.replay.cache_dir) == (PROJECT_ROOT / ".cache" / "llm-replay").resolve()


def test_resolve_replay_config_env_overrides_and_rejects_invalid(monkeypatch, tmp_path):
    monkeypatch.setenv("SELFHEAL_LLM_REPLAY_MODE", "replay")
    monkeypatch.setenv("SELFHEAL_LLM_REPLAY_DIR", str(tmp_path))
    monkeypatch.setenv("SELFHEAL_LLM_REPLAY_KEY_MODE", "scenario")
    resolved = resolve_replay_config(ReplayConfig())
    assert resolved.mode == "replay"
    assert resolved.cache_dir == str(tmp_path)
    assert resolved.key_mode == "scenario"

    monkeypatch.setenv("SELFHEAL_LLM_REPLAY_MODE", "invalid_mode")
    with pytest.raises(ValueError, match="SELFHEAL_LLM_REPLAY_MODE"):
        resolve_replay_config(ReplayConfig())


def test_sanitize_text_cross_platform_repo_root_and_pii():
    """Windows/POSIX/file:// 路径均归一为 <REPO_ROOT>，4 类 PII 全部脱敏。"""
    win_root = PROJECT_ROOT
    posix_text = f"URL={win_root.resolve().as_posix()}/tests/e2e/pages/demo_page.html"
    uri_text = f"URL={win_root.resolve().as_uri()}/tests/e2e/pages/demo_page.html"
    bs_text = f"URL={win_root.resolve()}\\tests\\e2e\\pages\\demo_page.html"
    lower_uri = f"URL={win_root.resolve().as_uri().lower()}/tests/e2e/pages/demo_page.html"

    expected = "URL=<REPO_ROOT>/tests/e2e/pages/demo_page.html"
    for raw in (posix_text, uri_text, bs_text, lower_uri):
        assert sanitize_text(raw) == expected

    # 不同机器 repo_root 归一后产出完全相同的录放 key
    m_local = canonicalize_messages([ChatMessage("user", uri_text)], repo_root=win_root)
    ci_root = PurePosixPath("/home/runner/work/AutoAiSelfHeal")
    m_ci = canonicalize_messages(
        [ChatMessage("user", f"URL={ci_root.as_uri()}/tests/e2e/pages/demo_page.html")],
        repo_root=ci_root,
    )
    k1, _ = build_replay_key(
        "llm", key_mode="snapshot", provider="openai", model="m1", canonical_messages=m_local
    )
    k2, _ = build_replay_key(
        "llm", key_mode="snapshot", provider="openai", model="m1", canonical_messages=m_ci
    )
    assert k1 == k2

    # 4 类默认 PII 脱敏
    pii_prompt = (
        "手机号 13812345678，邮箱 alice.wu@example.com，订单 ORD-20260901，"
        "凭据 Bearer abcdef1234567890 与 sk-secretkey999999"
    )
    cleaned = sanitize_text(pii_prompt)
    for raw_secret in (
        "13812345678",
        "alice.wu@example.com",
        "ORD-20260901",
        "abcdef1234567890",
        "sk-secretkey999999",
    ):
        assert raw_secret not in cleaned
    assert "[REDACTED_PHONE]" in cleaned
    assert "[REDACTED_EMAIL]" in cleaned
    assert "[REDACTED_ORDER]" in cleaned
    assert "[REDACTED_TOKEN]" in cleaned


def test_scenario_key_mode_fail_fast_without_scope(tmp_path):
    """key_mode='scenario' 未绑定 scenario_id 直接抛 ValueError（无环境变量兜底、不静默回退）。"""
    assert current_replay_scenario() is None
    with pytest.raises(ValueError, match="scenario_id"):
        build_replay_key(
            "llm",
            key_mode="scenario",
            provider="openai",
            model="m1",
            canonical_messages=[{"role": "user", "content": "hi"}],
            scenario_id=None,
        )
    client = ReplayLLMClient(
        _StubLLM('{"selector":"#ok","confidence":0.9}'),
        mode="record",
        store=ReplayStore(tmp_path),
        provider="openai",
        model="m1",
        key_mode="scenario",
    )
    with pytest.raises(ValueError, match="scenario_id"):
        client.chat([ChatMessage("user", "hi")])

    with replay_scenario_scope("a1_checkout"):
        assert current_replay_scenario() == "a1_checkout"
        out = client.chat([ChatMessage("user", "hi")])
        assert out == '{"selector":"#ok","confidence":0.9}'
    assert current_replay_scenario() is None


def test_record_overwrite_false_guard_and_response_pii_warning(tmp_path, caplog):
    """overwrite=False 写侧存在检查不覆写已有条目；response 含 PII 记 warning 但不改写语义。"""
    store = ReplayStore(tmp_path)
    assert store.save("llm", "a" * 64, {"response": "first"}, overwrite=False) is True
    assert store.save("llm", "a" * 64, {"response": "second"}, overwrite=False) is False
    assert store.load("llm", "a" * 64)["response"] == "first"
    assert store.save("llm", "a" * 64, {"response": "second"}, overwrite=True) is True
    assert store.load("llm", "a" * 64)["response"] == "second"

    # 录制响应含订单号 PII → 记录 warning，但原样保留 response，且缓存文件含免责声明与脱敏 messages
    raw_reply = '{"selector": "text=\\"ORD-889900\\"", "confidence": 0.91}'
    assert scan_response_pii(raw_reply) == [2]
    pii_dir = tmp_path / "pii_rec"
    rec_client = ReplayLLMClient(
        _StubLLM(raw_reply),
        mode="record",
        store=ReplayStore(pii_dir),
        provider="openai",
        model="m1",
        key_mode="snapshot",
    )
    with caplog.at_level(logging.WARNING, logger="selfheal.llm.replay"):
        got = rec_client.chat([ChatMessage("user", "用户 13900001111 点击按钮")])
    assert got == raw_reply
    assert any("命中敏感正则" in r.message for r in caplog.records)

    cached_files = list((pii_dir / "llm").rglob("*.json"))
    assert len(cached_files) == 1
    payload = json.loads(cached_files[0].read_text(encoding="utf-8"))
    assert payload["disclaimer"] == REPLAY_DISCLAIMER
    assert "13900001111" not in json.dumps(payload, ensure_ascii=False)
    assert "[REDACTED_PHONE]" in payload["sanitized_messages"][0]["content"]


def test_offline_replay_without_api_key_and_vlm_visual_strategy(monkeypatch, tmp_path):
    """mode='replay' 无需 API Key 与 openai SDK 即可离线回放 LLM 与 L4 VLM 策略。"""
    # 清空所有可能存在的密钥环境变量，验证零密钥离线回放
    for env_key in ("OPENAI_API_KEY", "DASHSCOPE_API_KEY", "COMMANDCODE_API_KEY"):
        monkeypatch.delenv(env_key, raising=False)

    store = ReplayStore(tmp_path)
    # 1) 现场用 stub 录制 VLM 响应（不落盘原始图片字节）
    png_bytes = b"\x89PNG\r\n\x1a\nfake-image-payload"
    dom = '<html><body><button data-testid="ico-01"></button></body></html>'
    scene = Scene(url="file:///bench.html", screenshot=png_bytes, dom_snapshot=dom)

    stub_vlm = _StubVision('{"selector": "[data-testid=\\"ico-01\\"]", "confidence": 0.95}')
    rec_vlm = ReplayVisionClient(
        stub_vlm,
        mode="record",
        store=store,
        provider="openai",
        model="qwen3-vl-plus",
        key_mode="scenario",
    )
    with replay_scenario_scope("a2_icon_only"):
        cand_rec = VisualStrategy(client=rec_vlm).repair(scene, "#old-icon", "齿轮设置图标")
    assert cand_rec is not None and cand_rec.selector == '[data-testid="ico-01"]'
    assert cand_rec.confidence == pytest.approx(0.38, abs=1e-3)  # F1: 0.95 * (0.4 + 0.6 * 0.0)
    assert stub_vlm.calls == 1

    # 确认磁盘缓存不含原始图片字节，仅含 image_sha256
    vlm_files = list((tmp_path / "vlm").rglob("*.json"))
    assert len(vlm_files) == 1
    vlm_json = json.loads(vlm_files[0].read_text(encoding="utf-8"))
    assert vlm_json["disclaimer"] == REPLAY_DISCLAIMER
    assert len(vlm_json["image_sha256"]) == 64
    assert "fake-image-payload" not in vlm_files[0].read_text(encoding="utf-8")

    # 2) 通过真实 factory 在零 API Key 下开启 replay 模式回放
    settings = Settings()
    settings.replay = ReplayConfig(mode="replay", cache_dir=str(tmp_path), key_mode="scenario")
    replay_vlm = get_vision_for_settings(settings)
    replay_llm = get_llm_for_settings(settings)
    assert replay_vlm is not None and replay_llm is not None

    with replay_scenario_scope("a2_icon_only"):
        cand_rep = VisualStrategy(client=replay_vlm).repair(scene, "#old-icon", "齿轮设置图标")
    assert cand_rep is not None and cand_rep.selector == '[data-testid="ico-01"]'
    assert cand_rep.confidence == cand_rec.confidence

    # 3) 未命中缓存直接抛 UnavailableError（零网络外呼）
    with replay_scenario_scope("nonexistent_scenario"), pytest.raises(UnavailableError):
        replay_llm.chat([ChatMessage("user", "miss")])


def test_collector_mask_fallback_and_context_assembler_freeze_flag(caplog):
    """mask 遮罩异常时记 warning 并降级无遮罩截图；replay.mode != 'off' 自动透传 freeze_animations=True。"""

    class _MaskFailPage:
        url = "file:///demo.html"

        def __init__(self):
            self.eval_calls = 0
            self.calls: list[dict] = []

        def locator(self, sel: str):
            return f"LOC({sel})"

        def evaluate(self, js, arg=None):
            self.eval_calls += 1

        def screenshot(self, full_page=True, mask=None):
            self.calls.append({"full_page": full_page, "mask": mask})
            if mask is not None:
                raise RuntimeError("mask locator detached")
            return b"clean-png"

        def content(self):
            return "<html></html>"

    page = _MaskFailPage()
    collector = SceneCollector(
        page,
        screenshot_mask_selectors=["input[type='password']"],
        freeze_animations=True,
    )
    with caplog.at_level(logging.WARNING, logger="selfheal.collect.collector"):
        scene = collector.capture()
    assert scene.screenshot == b"clean-png"
    assert page.eval_calls == 1  # 自动冻结动画
    assert len(page.calls) == 2 and page.calls[0]["mask"] == ["LOC(input[type='password'])"]
    assert page.calls[1]["mask"] is None
    assert any("mask 遮罩失败" in r.message for r in caplog.records)

    # ContextAssembler 在 replay.mode != 'off' 时默认开启 freeze_animations
    s_off = Settings()
    asm_off = ContextAssembler(None, s_off)
    assert asm_off._collector._freeze_animations is False
    assert asm_off._collector._screenshot_mask_selectors == ("input[type='password']",)

    s_rec = Settings()
    s_rec.replay = ReplayConfig(mode="replay")
    asm_rec = ContextAssembler(None, s_rec)
    assert asm_rec._collector._freeze_animations is True


def test_gitignore_ignores_llm_replay_dir():
    gitignore = (PROJECT_ROOT / ".gitignore").read_text(encoding="utf-8")
    assert ".cache/llm-replay/" in gitignore
