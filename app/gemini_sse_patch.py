# -*- coding: utf-8 -*-
"""修补 google-genai SDK 的 SSE 流解析器，跳过 SSE 规范允许的注释行。

根因（2026-08-25 定位）：`google.genai._api_client.HttpResponse` 的
`_iter_response_stream` / `_aiter_response_stream` 只认识空行和 "data: " 前缀行，
其余任何非空行（包括 SSE 规范允许的 `:` 开头注释行）都会被当成 JSON 片段
塞进兜底逻辑，最终 json.loads 失败抛出
`google.genai.errors.UnknownApiResponseError`（消息形如
"Failed to parse response as JSON. Raw response: : keep-alive"）。

cli-proxy-api 的 `streaming.keepalive-seconds` 配置会在流式响应静默期插入
`: keep-alive` 维持连接，必然命中这个 bug。

**2026-12-14 复核（google-genai==3.9.0）**：
- SDK 已重构流解析：同步/异步 httpx 与 aiohttp 三条路径统一经
  `_SseLineDecoder` 切行，再由 `_RawJsonLineBuffer`（字符串感知的括号配平）
  兜底；但仍无 SSE 注释行分支，bug 未修复（inspect.getsource 逐行确认）。
- 因此补丁改为包装 `_SseLineDecoder.decode` / `flush`，过滤 `:` 开头行，
  不再整体替换 `_iter_response_stream` / `_aiter_response_stream` 方法体，
  避免覆盖官方新实现（字节级切行、字符串内括号处理等）。
- 旧版（<=2.34.0）的整体替换补丁已随本次升级移除；`apply()` 只认
  `_SseLineDecoder`，符号缺失时跳过并警告，需要人工重新适配。

**升级 google-genai 后必须做的事**：核对 `_SseLineDecoder` 是否仍存在且
decode/flush 仍返回行列表、注释行是否已被官方原生跳过（若已修复，应整个
删除本文件和 gemini_client.py 里的调用），确认后更新 `EXPECTED_VERSION`。
"""
import logging

logger = logging.getLogger(__name__)

EXPECTED_VERSION = "3.9.0"
_PATCHED = False


def apply() -> bool:
    """打上补丁；返回是否成功应用。重复调用是幂等的（不会重复包装）。"""
    global _PATCHED
    if _PATCHED:
        return True

    try:
        import google.genai as genai_pkg
        from google.genai import _api_client
    except ImportError:
        logger.warning("⚠️ [Gemini SSE Patch] google-genai 未安装，跳过补丁")
        return False

    installed_version = getattr(genai_pkg, "__version__", "unknown")
    if installed_version != EXPECTED_VERSION:
        logger.warning(
            "⚠️ [Gemini SSE Patch] google-genai 版本是 %s，补丁验证过的版本是 %s，"
            "请人工核对 _api_client._SseLineDecoder 源码是否仍与本文件假设的"
            "实现一致后再信任此补丁",
            installed_version, EXPECTED_VERSION,
        )

    decoder_cls = getattr(_api_client, "_SseLineDecoder", None)
    if decoder_cls is None or not all(
        callable(getattr(decoder_cls, name, None)) for name in ("decode", "flush")
    ):
        logger.warning(
            "⚠️ [Gemini SSE Patch] SDK 内部符号 _SseLineDecoder 缺失或接口变化，"
            "可能是版本升级改了实现，跳过补丁（流式响应遇到 SSE 注释行仍会"
            "报错，需要人工重新适配本文件）",
        )
        return False

    orig_decode = decoder_cls.decode
    orig_flush = decoder_cls.flush

    def decode(self, chunk):
        # SSE 规范允许的注释行（如 cli-proxy-api 的 `: keep-alive`）。
        # 原版 SDK 没有这个过滤，会误当 JSON 片段解析导致崩溃——这是本
        # 补丁唯一新增的逻辑，其余部分完全走原实现。
        return [line for line in orig_decode(self, chunk) if not line.startswith(":")]

    def flush(self):
        return [line for line in orig_flush(self) if not line.startswith(":")]

    decoder_cls.decode = decode
    decoder_cls.flush = flush
    _PATCHED = True
    logger.info("✅ [Gemini SSE Patch] 已修补 SSE 流解析器，跳过 `:` 开头注释行")
    print("✅ [Gemini SSE Patch] 已修补 google-genai SSE 解析器，跳过 keep-alive 注释行")
    return True
