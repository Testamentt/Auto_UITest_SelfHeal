# -*- coding: utf-8 -*-
# 本项目统一使用 UTF-8（无 BOM）编码。
"""Batch 1 回归单测：P0-1 负反馈 strict-mode 精准判定、P1-5 高风险页零采集短路、
P1-6 嵌套 iframe 全链路遮罩与密码框 value 脱敏、P1-11 看板内联路径穿越/体积护栏、
P2-20 notify.py 凭据脱敏与畸形 JSON 兜底。
"""

from __future__ import annotations

import logging
import sys
import urllib.error
from io import BytesIO
from pathlib import Path

import pytest

from selfheal.agent.context import ContextAssembler
from selfheal.agent.persistence import _is_strict_mode_failure
from selfheal.collect.collector import SceneCollector
from selfheal.config import Settings
from selfheal.contracts import FailureContext
from selfheal.dom.parser import _NATIVE_ATTRS_JS, parse_interactive_elements
from selfheal.reporting import dashboard
from selfheal.reporting.hooks import HealingRecord

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import notify  # noqa: E402

pytestmark = pytest.mark.unit


# --- P0-1: _is_strict_mode_failure 不得误伤真实 Playwright 单元素 Call log ---


@pytest.mark.parametrize(
    "msg",
    [
        "Locator.click: Timeout 400ms exceeded.\nCall log:\n  - locator resolved to <button id='ok' disabled>Submit</button>",
        "Locator.click: Timeout 30000ms exceeded.\n  - locator resolved to visible <button>OK</button>",
        "strict mode check: resolved to 1 element",
    ],
)
def test_p0_1_single_element_call_log_not_strict_mode(msg):
    assert _is_strict_mode_failure(FailureContext("TimeoutError", msg)) is False


@pytest.mark.parametrize(
    "msg",
    [
        "Error: strict mode violation: locator('button') resolved to 2 elements:",
        "locator('li') resolved to 10 elements",
        "locator('li') resolved to 11 elements",
        "locator('li') resolved to 123 elements",
    ],
)
def test_p0_1_multi_element_strict_mode_detected_including_teens(msg):
    assert _is_strict_mode_failure(FailureContext("Error", msg)) is True


# --- P1-5: 高风险页豁免前置短路（不触发 screenshot / inline trace / freeze） ---


def test_p1_5_high_risk_url_short_circuits_before_capture(tmp_path):
    called = {"screenshot": 0, "content": 0, "tracing_stop": 0, "evaluate": 0}

    class _Tracing:
        def stop(self, **kwargs):
            called["tracing_stop"] += 1

        def start(self, **kwargs):
            pass

    class _Context:
        tracing = _Tracing()

    class _Page:
        url = "https://shop.example/pay/checkout"
        context = _Context()

        def on(self, *a, **kw):
            pass

        def remove_listener(self, *a, **kw):
            pass

        def screenshot(self, **kwargs):
            called["screenshot"] += 1
            return b"\x89PNG\r\n\x1a\n"

        def content(self):
            called["content"] += 1
            return "<html><body><button>Pay</button></body></html>"

        def evaluate(self, *a, **kw):
            called["evaluate"] += 1

    settings = Settings()
    settings.healing.exclude_url_patterns = ["*://*/pay*"]
    settings.browser.trace_dir = str(tmp_path / "traces")
    settings.replay.mode = "record"

    assembler = ContextAssembler(_Page(), settings, trace_active=lambda: True)
    ctx = assembler.assemble("#pay-btn", "支付")
    assert ctx.excluded is True
    assert ctx.scene.url == "https://shop.example/pay/checkout"
    assert ctx.scene.screenshot is None
    assert ctx.scene.trace_path is None
    assert called == {"screenshot": 0, "content": 0, "tracing_stop": 0, "evaluate": 0}
    assert not (tmp_path / "traces").exists()
    assembler.close()


# --- P1-6: 嵌套 iframe 中间层遮罩 + 不可达帧不入 mask + 密码框 value 脱敏 ---


def test_p1_6_nested_iframe_masks_intermediate_frames_and_skips_unreachable():
    masked_labels: list[str] = []

    class _FakeLoc:
        def __init__(self, label: str):
            self.label = label

        def count(self):
            return 1

    class _FakeHandle:
        def __init__(self, real_frame):
            self._rf = real_frame

        def content_frame(self):
            return self._rf

        def dispose(self):
            pass

    class _FakeOwner:
        def __init__(self, real_frame):
            self._rf = real_frame

        def element_handle(self, timeout=1000):
            return _FakeHandle(self._rf)

    class _FakeRealFrame:
        def content(self):
            return "<html><body><button>OK</button></body></html>"

        def locator(self, sel):
            class _Eval:
                def evaluate_all(self, _js):
                    return []

            return _Eval()

    class _FakeFL:
        def __init__(self, name: str, children=None, real_frame=None):
            self.name = name
            self._children = children or {}
            self.owner = _FakeOwner(real_frame)

        def frame_locator(self, sel: str):
            return self._children[sel]

        def locator(self, sel: str):
            return _FakeLoc(f"{self.name}:{sel}")

    class _FakePage:
        url = "https://app.local/nest"

        def __init__(self, root_fls):
            self._root_fls = root_fls

        def on(self, *a, **kw):
            pass

        def remove_listener(self, *a, **kw):
            pass

        def frame_locator(self, sel: str):
            return self._root_fls[sel]

        def locator(self, sel: str):
            return _FakeLoc(f"page:{sel}")

        def screenshot(self, **kwargs):
            masked_labels.clear()
            for m in kwargs.get("mask") or ():
                masked_labels.append(m.label)
            return b"\x89PNG\r\n\x1a\n"

    inner_ok = _FakeFL("#inner", real_frame=_FakeRealFrame())
    outer_ok = _FakeFL("#outer", children={"#inner": inner_ok}, real_frame=_FakeRealFrame())
    unreachable = _FakeFL("#cross", real_frame=None)
    page = _FakePage({"#outer": outer_ok, "#cross": unreachable})

    collector = SceneCollector(page, screenshot_mask_selectors=["input[type='password']"])
    collector.capture(frame_chain=("#outer", "#inner"))
    assert "page:input[type='password']" in masked_labels
    assert "#outer:input[type='password']" in masked_labels
    assert "#inner:input[type='password']" in masked_labels

    # 不可达 iframe 不得送入 mask
    collector.capture(frame_chain=("#cross",))
    assert masked_labels == ["page:input[type='password']"]
    collector.close()


def test_p1_6_password_value_stripped_in_parser_and_native_js():
    els = parse_interactive_elements(
        '<input id="pwd" type="password" value="s3cr3t"><input id="sub" type="submit" value="登录">'
    )
    pwd = next(el for el in els if el.attr("id") == "pwd")
    sub = next(el for el in els if el.attr("id") == "sub")
    assert "value" not in pwd.attrs
    assert sub.attr("value") == "登录"
    assert "isPassword && n === 'value'" in _NATIVE_ATTRS_JS


# --- P1-11: dashboard --embed-images 路径穿越拒绝、非图片拒绝与 2MB 体积上限 ---


def _make_png_bytes(w: int = 16, h: int = 16) -> bytes:
    from PIL import Image

    buf = BytesIO()
    Image.new("RGB", (w, h), (40, 120, 200)).save(buf, format="PNG")
    return buf.getvalue()


def test_p1_11_dashboard_embed_blocks_traversal_non_image_and_budget(tmp_path, monkeypatch):
    # 1) 仓外敏感文件（路径穿越）必须被拒绝
    outside = tmp_path / "secret.png"
    outside.write_bytes(_make_png_bytes())
    proj = tmp_path / "proj"
    proj.mkdir()
    # 2) 仓内非图片敏感文件（如 .env）必须被拒绝
    dotenv = proj / ".env"
    dotenv.write_text("SECRET_KEY=top-secret-token", encoding="utf-8")
    # 3) 合法图片
    ev_dir = proj / "reports" / "evidence"
    ev_dir.mkdir(parents=True)
    ok_img = ev_dir / "ev-1.png"
    ok_img.write_bytes(_make_png_bytes())

    rec_traversal = HealingRecord(
        "#a", "#b", "heuristic", 0.9, "not_found", True, before_image="../secret.png"
    )
    rec_dotenv = HealingRecord("#a", "#b", "heuristic", 0.9, "not_found", True, before_image=".env")
    rec_ok = HealingRecord(
        "#a",
        "#b",
        "heuristic",
        0.9,
        "not_found",
        True,
        before_image="reports/evidence/ev-1.png",
        after_image="reports/evidence/ev-1.png",
    )

    html = dashboard.render_dashboard(
        [rec_traversal, rec_dotenv],
        embed_images=True,
        base_dir=proj,
        html_dir=proj / "reports",
    )
    assert "路径越界" in html
    assert "非合法图片文件" in html
    assert "top-secret-token" not in html
    assert "data:image/" not in html

    # 4) 累计体积上限保护：调小预算验证第 2 张被优雅跳过
    monkeypatch.setattr(dashboard, "EMBED_MAX_TOTAL_BYTES", 200)
    html_cap = dashboard.render_dashboard(
        [rec_ok],
        embed_images=True,
        base_dir=proj,
        html_dir=proj / "reports",
    )
    assert "data:image/png;base64," in html_cap
    assert "超过单文件内联体积上限" in html_cap


# --- P2-20: notify.py 脱敏 Webhook Token、协议校验与畸形 JSON 零崩溃 ---


def test_p2_20_notify_redacts_webhook_token_and_blocks_bad_scheme(monkeypatch, caplog):
    secret_url = "https://oapi.dingtalk.com/robot/send?access_token=SUPER_SECRET_12345"

    def boom(req, timeout):
        raise urllib.error.HTTPError(secret_url, 403, "Forbidden", hdrs=None, fp=None)

    monkeypatch.setattr(notify.urllib.request, "urlopen", boom)
    with caplog.at_level(logging.WARNING, logger="selfheal.notify"):
        assert notify.send(secret_url, {"msgtype": "markdown"}) is False
    combined = "\n".join(r.getMessage() for r in caplog.records)
    assert "SUPER_SECRET_12345" not in combined
    assert "https://oapi.dingtalk.com/robot/send" in combined

    # 非 http/https 协议直接拒绝
    assert notify.send("file:///etc/passwd", {}) is False


@pytest.mark.parametrize("payload", ["[]", '{"records": null, "cost": "bad"}'])
def test_p2_20_notify_main_handles_malformed_json_shapes_exit_0(
    monkeypatch, tmp_path, capsys, payload
):
    monkeypatch.setenv("WEBHOOK_URL", "https://hook.example/x")
    monkeypatch.setattr(notify, "send", lambda url, data, **kw: True)
    bad = tmp_path / "bad.json"
    bad.write_text(payload, encoding="utf-8")
    assert notify.main(["--summary-file", str(bad)]) == 0
    assert "::warning::" in capsys.readouterr().out
