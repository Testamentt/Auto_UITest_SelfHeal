# -*- coding: utf-8 -*-
# 本项目统一使用 UTF-8（无 BOM）编码。
"""OpenAI 兼容视觉模型（VLM）客户端。

qwen3-vl-plus 等多模态模型走 OpenAI 兼容端点；analyze_image 把 base64 图片经
chat completions（content 数组含 image_url）发给模型，返回文本分析。
openai SDK 惰性导入，缺失时抛 UnavailableError，由上层优雅降级（决策 D7）。

实现要点：
- `max_image_bytes` 护栏——`full_page` 长截图可达数 MB，base64 再膨胀 1.33 倍，
  超服务端请求体上限即 400 → 视觉策略表现为"永不生效"。Pillow 可用时自动降质/缩放转 JPEG；
  Pillow 缺失时记 warning 后按原图发送（不引入硬依赖，best-effort）。
- 异常分级 + `max_retries` 显式设置 + 错误信息带 provider/model/端点主机。
- `analyze_image()` 的 `**kwargs` 改为**显式拒绝**（与 LLM 侧同一约定，见
  openai_client.reject_unsupported_kwargs）：调用方转发 kwargs 时不再被静默丢弃。
  同时把确定性解码参数写回 wire（`temperature=0.0`）——此前 VLM 请求**完全不带**
  temperature，端点默认值随服务端而异（隐性不确定），与文本侧"temperature 由配置固定"不对称。
"""

from __future__ import annotations

import base64
import contextlib
import logging
import threading
from typing import Any

from selfheal.llm._exceptions import UnavailableError, classify_sdk_error
from selfheal.llm.base import VisionClient
from selfheal.llm.openai_client import (
    MaxTokensField,
    _check_truncation,
    _normalize_content,
    reject_unsupported_kwargs,
)
from selfheal.llm.registry import register_vision

logger = logging.getLogger(__name__)

# JPEG 质量阶梯与缩放阶梯（先降质量、再降分辨率，取第一个达标的组合）
_QUALITY_LADDER = (85, 70, 55, 40)
_SCALE_LADDER = (1.0, 0.75, 0.5, 0.35)

# 媒体类型按**魔术字节**判定，而不是按"是否超过体积上限"猜。
# 此前超出上限才返回 image/jpeg、否则一律 image/png——一张本来就小的 JPEG 会被标成
# image/png（data-url 前缀与实际字节不符，严格校验的端点直接 400/invalid image）。
_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_JPEG_SIGNATURE = b"\xff\xd8\xff"


def detect_media_type(image: bytes) -> str:
    """按图片头字节判定 media type（无法识别时保守回退 image/png）。"""
    if image[:8] == _PNG_SIGNATURE:
        return "image/png"
    if image[:3] == _JPEG_SIGNATURE:
        return "image/jpeg"
    if image[:4] == b"RIFF" and image[8:12] == b"WEBP":
        return "image/webp"
    if image[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    return "image/png"


def shrink_image(image: bytes, max_bytes: int) -> tuple[bytes, str] | None:
    """把图片压到 `max_bytes` 以内（JPEG）。

    返回 `(字节, media_type)`；Pillow 不可用、图片无法解码、或**穷举阶梯后仍超限**时
    返回 None（调用方按原图发送）。

    Args:
        image: 原始图片字节（通常为 Playwright 的 PNG 截图）。
        max_bytes: 目标上限（字节）。

    Returns:
        压缩后的 `(data, "image/jpeg")`，或 None（无法压到上限内）。
    """
    if max_bytes <= 0 or len(image) <= max_bytes:
        return image, detect_media_type(image)
    try:
        from io import BytesIO

        from PIL import Image  # 惰性导入：Pillow 为可选依赖
    except ImportError:
        return None
    try:
        with contextlib.ExitStack() as stack:
            img = stack.enter_context(Image.open(BytesIO(image)))
            if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
                with img.convert("RGBA") as rgba:
                    bg = stack.enter_context(Image.new("RGB", rgba.size, (255, 255, 255)))
                    bg.paste(rgba, mask=rgba.split()[3])
                    source = bg
            elif img.mode not in ("RGB", "L"):
                source = stack.enter_context(img.convert("RGB"))
            else:
                source = img
            smallest = len(image)
            for scale in _SCALE_LADDER:
                with contextlib.ExitStack() as step_stack:
                    if scale != 1.0:
                        size = (
                            max(1, int(source.width * scale)),
                            max(1, int(source.height * scale)),
                        )
                        target = step_stack.enter_context(source.resize(size))
                    else:
                        target = source
                    for quality in _QUALITY_LADDER:
                        buffer = BytesIO()
                        target.save(buffer, format="JPEG", quality=quality, optimize=True)
                        data = buffer.getvalue()
                        if len(data) <= max_bytes:
                            return data, "image/jpeg"
                        smallest = min(smallest, len(data))
            # 阶梯穷举后仍超限：返回 None 让调用方走"原图 + 一次性 warning"的既有兜底。
            # 早期实现返回"最小但仍超限"的字节且不打日志，调用方误以为压缩成功，
            # 服务端按请求体上限 400 → 视觉策略永久"永不生效"（正是护栏要消灭的故障模式）。
            logger.warning(
                "截图无法压到 %d 字节以内（原图 %d 字节，阶梯穷举后最小值 %d）",
                max_bytes,
                len(image),
                smallest,
            )
            return None
    except Exception:  # noqa: BLE001 - 解码/编码失败：按原图发送，由上层降级
        logger.warning("截图压缩失败（按原图发送）", exc_info=True)
        return None


class OpenAICompatibleVLM(VisionClient):
    """基于 openai SDK 的视觉模型客户端（惰性初始化底层 client）。"""

    def __init__(
        self,
        api_key: str,
        model: str,
        *,
        base_url: str | None = None,
        temperature: float = 0.0,
        timeout_s: float = 20.0,
        max_tokens: int = 500,
        max_tokens_field: MaxTokensField = "max_tokens",
        max_retries: int = 2,
        max_image_bytes: int = 1_500_000,
        provider: str = "openai",
    ):
        self._api_key = api_key
        self._model = model
        self._base_url = base_url
        self._temperature = temperature
        self._timeout_s = timeout_s
        self._max_tokens = max_tokens
        self._max_tokens_field = max_tokens_field
        self._max_retries = max_retries
        self._max_image_bytes = max_image_bytes
        self._provider = provider
        self._client: Any | None = None
        self._client_lock = threading.Lock()
        self._oversize_warned = False
        self._temperature_ignored_warned = False

    def _ensure_client(self) -> Any:
        """惰性创建底层 OpenAI client（双检锁线程安全）；SDK 缺失时抛 UnavailableError。"""
        if self._client is None:
            with self._client_lock:
                if self._client is None:
                    try:
                        from openai import OpenAI  # 惰性导入：避免顶层强依赖
                    except ImportError as exc:
                        raise UnavailableError("未安装 openai 包，无法使用 VLM 能力") from exc
                    kwargs: dict[str, Any] = {
                        "api_key": self._api_key,
                        "timeout": self._timeout_s,
                        "max_retries": self._max_retries,  # 显式重试，不继承 SDK 默认值
                    }
                    if self._base_url:
                        kwargs["base_url"] = self._base_url
                    self._client = OpenAI(**kwargs)
        return self._client

    def _prepare_image(self, image: bytes) -> tuple[bytes, str]:
        """校验非空并按护栏压缩截图；无法压缩且超限时记一次 warning 后原样返回。"""
        if not image:
            raise ValueError("截图字节为空，无法进行视觉分析")
        if len(image) <= self._max_image_bytes:
            return image, detect_media_type(image)
        shrunk = shrink_image(image, self._max_image_bytes)
        if shrunk is None:
            if not self._oversize_warned:
                self._oversize_warned = True
                logger.warning(
                    "截图 %d 字节超过 max_image_bytes=%d 且无法压缩（未装 Pillow / 压不到上限内），"
                    "按原图发送，服务端可能拒绝",
                    len(image),
                    self._max_image_bytes,
                )
            return image, detect_media_type(image)
        logger.debug("截图压缩：%d → %d 字节（%s）", len(image), len(shrunk[0]), shrunk[1])
        return shrunk

    def analyze_image(self, image: bytes, prompt: str, **kwargs: Any) -> str:
        """发送截图 + 提示词，返回模型文本分析。

        降级契约收敛：SDK 异常统一转抛 UnavailableError（from exc），调用方捕获即可降级。
        转抛分级子类，信息含 provider/model/端点主机。
        未支持的调用期参数显式抛 ``TypeError``（与文本侧同一约定）。
        """
        reject_unsupported_kwargs("OpenAICompatibleVLM.analyze_image", kwargs)
        prepared, media_type = self._prepare_image(image)
        client = self._ensure_client()
        b64 = base64.b64encode(prepared).decode("utf-8")
        payload: dict[str, Any] = {
            "model": self._model,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {
                            "type": "image_url",
                            "image_url": {"url": f"data:{media_type};base64,{b64}"},
                        },
                    ],
                }
            ],
            self._max_tokens_field: self._max_tokens,
        }
        if self._max_tokens_field == "max_completion_tokens":
            if self._temperature != 1.0 and not self._temperature_ignored_warned:
                self._temperature_ignored_warned = True
                logger.warning(
                    "max_tokens_field=max_completion_tokens：该模型族不支持自定义 temperature，"
                    "已省略（配置值 %.2f 不生效；需要固定温度请改用 max_tokens 字段族）",
                    self._temperature,
                )
        else:
            payload["temperature"] = self._temperature
        try:
            resp = client.chat.completions.create(**payload)
        except UnavailableError:
            raise
        except Exception as exc:  # noqa: BLE001 - SDK 网络/鉴权/限流异常归一化
            raise classify_sdk_error(
                exc, provider=self._provider, model=self._model, base_url=self._base_url
            ) from exc
        choices = getattr(resp, "choices", None) if resp is not None else None
        if not choices:
            raise UnavailableError("模型返回了空 choices")
        choice = choices[0]
        if choice is None:
            raise UnavailableError("模型返回了空 choice")
        _check_truncation(choice, provider=self._provider, model=self._model)
        message = getattr(choice, "message", None)
        if message is None:
            raise UnavailableError("模型返回了空 message")
        content = getattr(message, "content", None)
        if content is None:
            raise UnavailableError("模型返回了空内容")
        return _normalize_content(content)

    def close(self) -> None:
        """幂等释放底层 client（线程安全，与 OpenAICompatibleLLM 对齐）。"""
        with self._client_lock:
            client = self._client
            self._client = None
        if client is not None:
            # 释放失败不掩盖业务异常（suppress 等价于 try-except-pass）
            with contextlib.suppress(Exception):
                client.close()


@register_vision("openai")
def _openai_vision_factory(api_key: str, model: str, **kwargs: Any) -> OpenAICompatibleVLM:
    """openai provider 的视觉客户端注册工厂。"""
    return OpenAICompatibleVLM(api_key, model, **kwargs)
