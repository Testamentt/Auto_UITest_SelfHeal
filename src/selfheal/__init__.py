# -*- coding: utf-8 -*-
# 本项目统一使用 UTF-8（无 BOM）编码。
"""AutoAiSelfHeal —— 带 AI 自愈能力的 UI 自动化测试框架。

六层单向依赖架构（详见 docs/architecture.md，由 tests/unit/test_layering.py AST 强制守护）：
- reporting/  展示层（Allure 桥 / 指标 / 离屏视觉取证 / HTML 看板 / LibCST 白名单补丁 / 修复建议）
- plugin/     装配层（PEP 562 懒导出 / HealingPage 组合根 / 默认休眠 pytest11 插件）
- agent/      AI 自愈 Agent 层（编排闭环 / 诊断 / 分桶置信度校准 / 持久化与负反馈 / 多策略修复）
  - llm/      模型层（provider 无关 LLM/VLM 抽象、工厂、韧性、录放缓存与本地向量）
  - knowledge/ 知识库层（KnowledgeBackend 抽象、SQLite WAL / Memory 后端）
- contracts.py · dom/ 中立层（纯标准库跨层 DTO、帧链归一、DOM 解析、W3C AccName 与指纹）
- collect/    采集层（跨帧解析、跨帧脱敏截图、局部裁剪 ElementClip、DOM/网络日志、内联 trace）
- engine/     能力层（Playwright 封装、HealingLocator / HealingFrameLocator、PopupGuard、smart_wait）
外围独立入口：config.py（集中式严格配置校验）、cli.py（统一命令行入口 `selfheal`）。
"""

__version__ = "0.1.0"
