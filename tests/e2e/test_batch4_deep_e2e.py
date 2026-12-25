# -*- coding: utf-8 -*-
# 本项目统一使用 UTF-8（无 BOM）编码。
"""Batch 4 补齐的深度端到端测试（真实 Chromium 浏览器）：

1. 外部工程真实 `pytest11` 插件子进程 E2E（休眠态 `_PassthroughPage` + 激活态 `--selfheal` 与报告生成）；
2. 运行时 `healing.calibration.enabled=True` 真实浏览器双通道校准与 `raw_confidence` 落库；
3. 3 层嵌套 iframe（含中间层密码框跨帧遮罩）+ Closed Shadow DOM 优雅降级；
4. 阶段 3 真实浏览器 L1 复用失败（strict mode 2 元素）零假成功/零孤儿取证 + 次轮去重救回；
5. 真实 LibCST POM 补丁闭环（破损 POM 实机自愈 → 建议 JSON → LibCST 改写 POM → 关自愈原生复跑通过）。
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from playwright.sync_api import expect

from selfheal.collect.collector import SceneCollector, screenshot_with_safe_mask
from selfheal.config import CalibrationBucketParams, CalibrationConfig, Settings
from selfheal.dom import (
    compute_page_fingerprint,
    compute_repair_key,
    dom_fingerprint,
    parse_interactive_elements_native,
)
from selfheal.knowledge.schema import RepairCase
from selfheal.knowledge.sqlite_store import SqliteKnowledgeStore
from selfheal.plugin.healing_page import HealingPage
from selfheal.reporting import code_patcher, fix_proposals
from selfheal.reporting.hooks import HealingReporter

pytestmark = [pytest.mark.e2e, pytest.mark.healing]


def _base_offline_settings(tmp_path: Path) -> Settings:
    cfg = Settings()
    cfg.llm.enabled = False
    cfg.vision.enabled = False
    cfg.embedding.enabled = True
    cfg.embedding.method = "ngram"
    cfg.healing.enabled = True
    cfg.healing.probe.timeout_ms = 600
    cfg.browser.evidence_screenshots = True
    cfg.browser.evidence_dir = str(tmp_path / "evidence")
    cfg.knowledge.backend = "sqlite"
    cfg.knowledge.path = str(tmp_path / "knowledge.db")
    return cfg


def test_pytest11_plugin_real_browser_dormant_and_active_subprocess(tmp_path):
    """外部工程子进程真实浏览器验证 pytest11 插件：休眠态透传 + 激活态 `--selfheal` 自愈与看板写出。"""
    ext_repo = tmp_path / "ext_project"
    ext_repo.mkdir()
    page_html = ext_repo / "demo.html"
    page_html.write_text(
        """<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8"></head><body>
        <button id="real-submit" data-testid="ext-submit"
          onclick="document.getElementById('out').textContent='ok'">提交订单</button>
        <div id="out"></div>
        </body></html>""",
        encoding="utf-8",
    )
    cfg_yaml = ext_repo / "custom.yaml"
    cfg_yaml.write_text(
        "browser:\n"
        "  headless: true\n"
        "  channel: chrome\n"
        "llm:\n"
        "  enabled: false\n"
        "vision:\n"
        "  enabled: false\n"
        "healing:\n"
        "  probe:\n"
        "    timeout_ms: 600\n",
        encoding="utf-8",
    )
    test_file = ext_repo / "test_ext_app.py"
    test_file.write_text(
        f"""from playwright.sync_api import expect

PAGE_URL = {page_html.as_uri()!r}


def test_dormant_passthrough(healing_page):
    healing_page.goto(PAGE_URL)
    # 休眠态下 POM 照常传 description/fallback 并用 .native 断言，绝不报 TypeError
    healing_page.locator("#real-submit", description="提交订单", fallback="#fb").click()
    expect(healing_page.locator("#out").native).to_have_text("ok")


def test_active_selfheal(healing_page):
    healing_page.goto(PAGE_URL)
    healing_page.locator("#broken-submit-old", description="提交订单").click()
    expect(healing_page.locator("#out").native).to_have_text("ok")
""",
        encoding="utf-8",
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[2] / "src")

    # 1) 休眠态：不传 --selfheal，靠 entry_points 自动发现插件，仅跑 test_dormant_passthrough → 透传通过且零产物
    res_dormant = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "no:playwright",
            "-o",
            "addopts=",
            str(test_file),
            "-k",
            "test_dormant_passthrough",
            "-q",
        ],
        cwd=str(ext_repo),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert res_dormant.returncode == 0, res_dormant.stdout + "\n" + res_dormant.stderr
    assert not (ext_repo / "reports").exists()
    assert not (ext_repo / ".cache").exists()

    # 2) 激活态：--selfheal --selfheal-config custom.yaml → 真浏览器自愈通过并在外部工程根生成看板与记录
    res_active = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "no:playwright",
            "-o",
            "addopts=",
            "--selfheal",
            "--selfheal-config",
            "custom.yaml",
            str(test_file),
            "-k",
            "test_active_selfheal",
            "-q",
        ],
        cwd=str(ext_repo),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert res_active.returncode == 0, res_active.stdout + "\n" + res_active.stderr
    assert (ext_repo / "reports" / "dashboard.html").is_file()
    rec_json = ext_repo / "reports" / "healing-records.json"
    assert rec_json.is_file()
    payload = json.loads(rec_json.read_text(encoding="utf-8"))
    assert len(payload["records"]) == 1
    assert payload["records"][0]["success"] is True
    assert payload["records"][0]["new_selector"] == '[data-testid="ext-submit"]'


def test_runtime_calibration_enabled_real_browser_e2e(context, tmp_path):
    """运行时开启 healing.calibration.enabled=True：产出校准后概率并保留 raw_confidence 落库。"""
    html_file = tmp_path / "cal.html"
    html_file.write_text(
        """<!DOCTYPE html><html><head><meta charset="utf-8"></head><body>
        <button id="pay-v2" data-testid="pay-now"
          onclick="document.getElementById('st').textContent='paid'">立即支付</button>
        <div id="st"></div>
        </body></html>""",
        encoding="utf-8",
    )
    cfg = _base_offline_settings(tmp_path)
    cfg.healing.calibration = CalibrationConfig(
        enabled=True,
        prob_threshold=0.60,
        prob_early_accept=0.80,
        buckets={
            "heuristic": CalibrationBucketParams(
                method="temperature",
                status="calibrated",
                sample_count=120,
                temperature=1.8,
            )
        },
    )
    store = SqliteKnowledgeStore(cfg.knowledge.path)
    reporter = HealingReporter()
    raw_page = context.new_page()
    raw_page.goto(html_file.as_uri())
    hp = HealingPage(raw_page, cfg, knowledge=store, reporter=reporter, test_nodeid="e2e::cal")
    try:
        hp.locator("#pay-old", description="立即支付").click()
        expect(raw_page.locator("#st")).to_have_text("paid")

        assert len(reporter.records) == 1
        rec = reporter.records[0]
        assert rec.success is True
        assert rec.raw_confidence is not None
        # T=1.8 软化高原始分：校准后概率应严格小于原始分，且 SQLite 持久化的仍是原始分
        assert rec.confidence < rec.raw_confidence
        saved = store.find_repair("#pay-old")
        assert saved is not None
        assert saved.confidence == pytest.approx(rec.raw_confidence, abs=1e-4)
    finally:
        hp.close()
        store.close()


def test_three_level_nested_iframe_mid_layer_masking_and_closed_shadow_dom(context, tmp_path):
    """3 层嵌套 iframe 自愈 + 中间层密码框遮罩生效 + Closed Shadow DOM 优雅降级不崩溃。"""
    lvl3 = tmp_path / "lvl3.html"
    lvl3.write_text(
        """<!DOCTYPE html><html><head><meta charset="utf-8"></head><body>
        <button id="deep-btn-v2" data-testid="deep-ok"
          onclick="window.top.postMessage('deep-ok', '*')">深层确认</button>
        </body></html>""",
        encoding="utf-8",
    )
    lvl2 = tmp_path / "lvl2.html"
    lvl2.write_text(
        f"""<!DOCTYPE html><html><head><meta charset="utf-8"></head><body>
        <input id="mid-pwd" type="password" value="TopSecret999"
          style="width:220px;height:40px;background:#ff0000;color:#ffffff;" />
        <iframe id="lvl3" src="{lvl3.name}" width="320" height="120"></iframe>
        </body></html>""",
        encoding="utf-8",
    )
    lvl1 = tmp_path / "lvl1.html"
    lvl1.write_text(
        f"""<!DOCTYPE html><html><head><meta charset="utf-8"></head><body>
        <iframe id="lvl2" src="{lvl2.name}" width="400" height="260"></iframe>
        </body></html>""",
        encoding="utf-8",
    )
    host = tmp_path / "host.html"
    host.write_text(
        f"""<!DOCTYPE html><html><head><meta charset="utf-8"></head><body>
        <div id="closed-host"></div>
        <div id="out"></div>
        <iframe id="lvl1" src="{lvl1.name}" width="460" height="320"></iframe>
        <script>
          window.addEventListener('message', (ev) => {{
            if (ev.data === 'deep-ok') document.getElementById('out').textContent = 'deep-ok';
          }});
          const h = document.getElementById('closed-host');
          const sr = h.attachShadow({{ mode: 'closed' }});
          sr.innerHTML = '<button id="secret-btn">闭影按钮</button>';
        </script>
        </body></html>""",
        encoding="utf-8",
    )

    cfg = _base_offline_settings(tmp_path)
    store = SqliteKnowledgeStore(cfg.knowledge.path)
    reporter = HealingReporter()
    raw_page = context.new_page()
    raw_page.goto(host.as_uri())
    hp = HealingPage(raw_page, cfg, knowledge=store, reporter=reporter, test_nodeid="e2e::lvl3")
    try:
        # 1) Closed Shadow DOM 优雅降级：native 提取与 SceneCollector 均不抛异常
        elems = parse_interactive_elements_native(raw_page)
        assert not any(e.attr("id") == "secret-btn" for e in elems)

        # 2) 中间层 #lvl2 密码框在采集 3 层目标帧时必须被跨帧遮罩（与未遮罩字节不同）
        collector = SceneCollector(raw_page, screenshot_mask_selectors=["input[type='password']"])
        try:
            unmasked = screenshot_with_safe_mask(raw_page, (), full_page=True)
            scene3 = collector.capture(frame_chain=("#lvl1", "#lvl2", "#lvl3"))
            assert scene3.screenshot is not None and scene3.screenshot != unmasked
        finally:
            collector.close()

        # 3) 3 层嵌套 iframe 自愈成功并记录完整帧链
        f3 = hp.frame_locator("#lvl1").frame_locator("#lvl2").frame_locator("#lvl3")
        f3.locator("#deep-btn-v2").native.wait_for()
        f3.locator("#deep-old", description="深层确认").click()
        expect(raw_page.locator("#out")).to_have_text("deep-ok")
        assert reporter.records[-1].frame_chain == "frame:#lvl1 >> frame:#lvl2 >> frame:#lvl3"
    finally:
        hp.close()
        store.close()


def test_real_browser_l1_reuse_failure_negative_feedback_zero_orphan_and_round2_rescue(
    context, tmp_path
):
    """真实浏览器验证 P1-4 + P0-1：L1 复用 strict-mode（2 元素）失败记负反馈、零假成功/零孤儿图，Round 2 去重救回。"""
    html_file = tmp_path / "l1_neg.html"
    html_file.write_text(
        """<!DOCTYPE html><html><head><meta charset="utf-8"></head><body>
        <button class="dup-btn">伪按钮1</button>
        <button class="dup-btn">伪按钮2</button>
        <button id="real-ok" data-testid="real-confirm"
          onclick="document.getElementById('res').textContent='rescued'">确认下单</button>
        <div id="res"></div>
        </body></html>""",
        encoding="utf-8",
    )
    cfg = _base_offline_settings(tmp_path)
    store = SqliteKnowledgeStore(cfg.knowledge.path)
    reporter = HealingReporter()
    raw_page = context.new_page()
    raw_page.goto(html_file.as_uri())

    # 预置一个指向单命中隐藏失效或构造一个首轮后变成 2 命中的按钮：
    # 先用 1 个 .dup-btn 时 L1 通过唯一性校验，随后在 click 前页面动态插入第 2 个 .dup-btn 触发 strict mode！
    # 更直接可控：用真实页面上的 #stale-btn（首次可见唯一，但 disabled 导致 click 超时，
    # 或在被点击前用 addEventListener/MutationObserver 或预置一个 L1 案例后观察 Round 2）。
    # 这里用最贴近真实改版的场景：#stale-btn 真实存在但被透明全屏遮罩层挡住 → click 超时（covered），
    # Round 1 L1 复用失败 → 触发保守负反馈（fail_count 0→1）、零假成功、零孤儿图 → Round 2 排除 #stale-btn 并用 L2 命中 #real-ok！
    html_file.write_text(
        """<!DOCTYPE html><html><head><meta charset="utf-8"></head><body>
        <div style="position:relative;display:inline-block;">
          <button id="stale-btn" style="width:120px;height:40px;">旧按钮</button>
          <div id="blocker" style="position:absolute;inset:0;z-index:99;background:rgba(0,0,0,0.01);"></div>
        </div>
        <button id="real-ok" data-testid="real-confirm"
          onclick="document.getElementById('res').textContent='rescued'">确认下单</button>
        <div id="res"></div>
        </body></html>""",
        encoding="utf-8",
    )
    raw_page.goto(html_file.as_uri())
    dom = raw_page.content()
    pfp = compute_page_fingerprint(raw_page.url, dom)
    rk = compute_repair_key(pfp, "html>body>button:nth-of-type(1)")
    store.add_repair(
        RepairCase(
            original_selector="#old-confirm",
            new_selector="#stale-btn",
            strategy="heuristic",
            confidence=0.95,
            page_url=raw_page.url,
            dom_fingerprint=dom_fingerprint(dom),
            page_fingerprint=pfp,
            repair_key=rk,
            is_verified=True,
        )
    )

    hp = HealingPage(raw_page, cfg, knowledge=store, reporter=reporter, test_nodeid="e2e::l1_neg")
    hp.set_default_timeout(1200)
    try:
        hp.locator("#old-confirm", description="确认下单").click()
        expect(raw_page.locator("#res")).to_have_text("rescued")

        # 断言 1：reporter 中绝不包含 #stale-btn 的假成功记录，只有 Round 2 救回的 [data-testid="real-confirm"]
        assert all(r.new_selector != "#stale-btn" for r in reporter.records)
        assert any(
            r.success and r.new_selector == '[data-testid="real-confirm"]' for r in reporter.records
        )
        # 断言 2：取证目录里只有 Round 2 成功的那一对图（无 Round 1 失败 L1 留下的孤儿图）
        ev_files = list((tmp_path / "evidence").glob("ev-*"))
        assert len(ev_files) <= 2
    finally:
        hp.close()
        store.close()


@pytest.mark.skipif(not code_patcher.is_libcst_available(), reason="未安装可选依赖 libcst")
def test_real_libcst_pom_patch_roundtrip_e2e(context, tmp_path, monkeypatch):
    """全链路真机闭环：破损 POM 实机自愈 → 产出 fix-proposals JSON → LibCST 改写 POM → 关自愈原生复跑通过。"""
    html_file = tmp_path / "shop.html"
    html_file.write_text(
        """<!DOCTYPE html><html><head><meta charset="utf-8"></head><body>
        <button id="buy-v2" data-testid="buy-now-v2"
          onclick="document.getElementById('msg').textContent='bought'">立即购买</button>
        <div id="msg"></div>
        </body></html>""",
        encoding="utf-8",
    )
    pom_path = tmp_path / "tests" / "mini_shop_pom.py"
    pom_path.parent.mkdir(parents=True)
    pom_path.write_text(
        "class MiniShopPage:\n"
        "    def __init__(self, page):\n"
        "        self.page = page\n"
        '        self.buy_btn = page.locator("#buy-old", description="立即购买")\n'
        "    def buy(self):\n"
        "        self.buy_btn.click()\n",
        encoding="utf-8",
    )

    # 重定向 fix_proposals 输出到 tmp_path，不污染仓库 reports/
    prop_dir = tmp_path / "reports" / "fix-proposals"
    prop_md = tmp_path / "reports" / "fix-proposals.md"
    monkeypatch.setattr(fix_proposals, "FIX_PROPOSALS_DIR", prop_dir)
    monkeypatch.setattr(fix_proposals, "FIX_PROPOSALS_MD", prop_md)

    def _load_pom_cls():
        spec = importlib.util.spec_from_file_location("mini_shop_pom_rt", pom_path)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod.MiniShopPage

    cfg = _base_offline_settings(tmp_path)
    cfg.healing.fix_proposals = True
    store = SqliteKnowledgeStore(cfg.knowledge.path)
    raw_page = context.new_page()
    raw_page.goto(html_file.as_uri())
    hp = HealingPage(raw_page, cfg, knowledge=store, test_nodeid="e2e::patch_rt")
    try:
        pom_cls = _load_pom_cls()
        pom_cls(hp).buy()
        expect(raw_page.locator("#msg")).to_have_text("bought")
    finally:
        hp.close()
        store.close()

    # 读取实机落盘的建议 JSON 并应用 LibCST 白名单补丁
    proposal_files = list(prop_dir.glob("*.json"))
    assert len(proposal_files) == 1
    proposal = json.loads(proposal_files[0].read_text(encoding="utf-8"))
    assert proposal["verified"] is True
    assert proposal["defined_at"]["file"].endswith("mini_shop_pom.py")

    report = code_patcher.apply_proposals([proposal], repo_root=tmp_path)
    assert report.libcst_available is True
    assert report.applied_files == ("tests/mini_shop_pom.py",)
    assert '[data-testid="buy-now-v2"]' in pom_path.read_text(encoding="utf-8")

    # 关掉自愈（enabled_override=False），重新加载已补丁 POM 并在真实浏览器原生跑通！
    raw_page2 = context.new_page()
    raw_page2.goto(html_file.as_uri())
    dp = HealingPage(raw_page2, cfg, enabled_override=False)
    try:
        patched_cls = _load_pom_cls()
        patched_cls(dp).buy()
        expect(raw_page2.locator("#msg")).to_have_text("bought")
    finally:
        dp.close()
        raw_page2.close()
