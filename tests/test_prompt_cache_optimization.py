# -*- coding: utf-8 -*-
"""Prompt Cache 全链路优化单元测试与真实 SDK 序列化验证。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import openai
import pytest

os.environ.setdefault("GEMINI_API_KEY", "test-dummy-key")
os.environ.setdefault("OPENROUTER_API_KEY", "test-dummy-openrouter-key")


class TestCacheSessionKey:
    """脱敏缓存路由键构造测试。"""

    def test_empty_session_returns_empty(self):
        from app.ai.prompt_cache import build_cache_session_key

        assert build_cache_session_key("gemini", "") == ""
        assert build_cache_session_key("gemini", "   ") == ""

    def test_deterministic_hashed_bounded_and_isolated(self):
        from app.ai.prompt_cache import build_cache_session_key

        raw_cid = "cid_secret_group_1234567890=="
        k1 = build_cache_session_key("openai", raw_cid)
        k2 = build_cache_session_key("openai", raw_cid)
        k_other_bot = build_cache_session_key("gemini", raw_cid)
        k_router = build_cache_session_key("openai", raw_cid, purpose="router")

        assert k1 == k2
        assert k1 != k_other_bot
        assert k1 != k_router
        assert raw_cid not in k1
        assert k1.startswith("dtbot-")
        assert len(k1) <= 64
        # 幂等：已脱敏键不重复哈希
        assert build_cache_session_key("openai", k1) == k1


class TestHistoryCacheBreakpoint:
    """Anthropic / OpenRouter 多轮历史 cache_control 断点测试。"""

    def test_responses_format_tags_last_assistant_before_current_user_without_mutating_input(self):
        from app.ai.prompt_cache import attach_history_cache_breakpoint, count_cache_control_breakpoints

        original = [
            {
                "role": "system",
                "content": [
                    {"type": "input_text", "text": "稳定段", "cache_control": {"type": "ephemeral"}},
                    {"type": "input_text", "text": "半稳段", "cache_control": {"type": "ephemeral"}},
                    {"type": "input_text", "text": "日期"},
                ],
            },
            {"role": "user", "content": "问题1"},
            {"role": "assistant", "content": "回答1"},
            {"role": "user", "content": "问题2"},
        ]

        tagged = attach_history_cache_breakpoint(original, responses_format=True)

        # 原入参未被原地修改
        assert original[2]["content"] == "回答1"
        assert tagged[2]["content"] == [
            {"type": "output_text", "text": "回答1", "cache_control": {"type": "ephemeral"}}
        ]
        assert tagged[3] == {"role": "user", "content": "问题2"}
        assert count_cache_control_breakpoints(tagged) == 3

    def test_chat_format_preserves_reasoning_details_and_tags_text_block_for_openrouter_compat(self):
        from app.ai.prompt_cache import attach_history_cache_breakpoint

        rd = [{"type": "reasoning.encrypted", "data": "blob"}]
        messages = [
            {"role": "user", "content": "看图"},
            {
                "role": "assistant",
                "content": [
                    {"type": "text", "text": "图里是一只猫"},
                    {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAA"}},
                ],
                "reasoning_details": rd,
            },
            {"role": "user", "content": "继续"},
        ]

        tagged = attach_history_cache_breakpoint(messages, responses_format=False)

        assert tagged[1]["reasoning_details"] == rd
        # OpenRouter SDK 的 image_url Pydantic 模型会静默丢弃 cache_control，必须挂在非空 text block 上
        assert tagged[1]["content"][0]["cache_control"] == {"type": "ephemeral"}
        assert "cache_control" not in tagged[1]["content"][1]
        # 原 list 与 dict 均未被原地修改
        assert "cache_control" not in messages[1]["content"][0]

        # 若最后一条历史仅有 image_url 无非空文本，Chat Completions 格式应回退到更早的非空文本历史
        img_only_last = [
            {"role": "user", "content": "更早的有效文本"},
            {
                "role": "user",
                "content": [{"type": "image_url", "image_url": {"url": "data:image/png;base64,BBB"}}],
            },
            {"role": "user", "content": "当前问题"},
        ]
        tagged_fallback = attach_history_cache_breakpoint(img_only_last, responses_format=False)
        assert tagged_fallback[0]["content"] == [
            {"type": "text", "text": "更早的有效文本", "cache_control": {"type": "ephemeral"}}
        ]
        assert "cache_control" not in tagged_fallback[1]["content"][0]

        # Responses 格式下 OpenAI SDK 会保留 input_image 的 cache_control
        responses_img = [
            {
                "role": "user",
                "content": [
                    {"type": "input_text", "text": "看图"},
                    {"type": "input_image", "image_url": "data:image/png;base64,CCC"},
                ],
            },
            {"role": "user", "content": "追问"},
        ]
        tagged_resp = attach_history_cache_breakpoint(responses_img, responses_format=True)
        assert tagged_resp[0]["content"][1]["cache_control"] == {"type": "ephemeral"}

    def test_skips_single_turn_empty_history_and_respects_max_four_breakpoints(self):
        from app.ai.prompt_cache import attach_history_cache_breakpoint, count_cache_control_breakpoints

        # 单轮（只有 system + user）不给当前 user 贴断点
        single = [
            {"role": "system", "content": [{"type": "text", "text": "sys", "cache_control": {"type": "ephemeral"}}]},
            {"role": "user", "content": "hi"},
        ]
        assert attach_history_cache_breakpoint(single, responses_format=False) == single

        # 紧邻当前 user 的空文本历史消息被跳过，向前寻找最近非空历史消息
        with_empty = [
            {"role": "user", "content": "有效历史"},
            {"role": "assistant", "content": "   "},
            {"role": "user", "content": "当前问题"},
        ]
        tagged = attach_history_cache_breakpoint(with_empty, responses_format=True)
        assert tagged[1]["content"] == "   "
        assert tagged[0]["content"] == [
            {"type": "input_text", "text": "有效历史", "cache_control": {"type": "ephemeral"}}
        ]

        # 已有 4 个断点时不再追加
        at_limit = [
            {
                "role": "system",
                "content": [
                    {"type": "text", "text": f"b{i}", "cache_control": {"type": "ephemeral"}}
                    for i in range(4)
                ],
            },
            {"role": "user", "content": "q1"},
            {"role": "assistant", "content": "a1"},
            {"role": "user", "content": "q2"},
        ]
        unchanged = attach_history_cache_breakpoint(at_limit, responses_format=False)
        assert count_cache_control_breakpoints(unchanged) == 4
        assert unchanged[2]["content"] == "a1"


class TestHistoryCacheAnchor:
    """迟滞历史窗口锚定状态机与 dws 集成测试。"""

    def setup_method(self):
        from app.ai.prompt_cache import reset_history_cache_anchors

        reset_history_cache_anchors()

    def teardown_method(self):
        from app.ai.prompt_cache import reset_history_cache_anchors

        reset_history_cache_anchors()

    def test_anchor_preserves_prefix_until_stride_overflow_then_rebases(self):
        from app.ai.prompt_cache import apply_history_cache_anchor

        def make_items(count: int):
            return [
                {"message_id": f"m{i}", "timestamp": f"2026-12-07 10:00:{i:02d}"}
                for i in range(count)
            ]

        # Turn 1 (冷启动)：15 条历史，预算 10 → 选 [m5..m14]，锚定 m5
        items1 = make_items(15)
        start1, hit1 = apply_history_cache_anchor(
            items1, bot_id="gemini", conversation_id="g1", cutoff_at=None,
            max_history_length=10, stride=4, ttl_seconds=3600, now=100.0,
        )
        assert hit1 is False
        assert [x["message_id"] for x in items1[start1:]] == [f"m{i}" for i in range(5, 15)]

        # Turn 2~5 (追加至 14 条 <= 10+4)：始终锚定 m5，前缀 100% 稳定
        for total_count in (16, 17, 18, 19):
            items_n = make_items(total_count)
            start_n, hit_n = apply_history_cache_anchor(
                items_n, bot_id="gemini", conversation_id="g1", cutoff_at=None,
                max_history_length=10, stride=4, ttl_seconds=3600, now=120.0,
            )
            assert hit_n is True
            sliced = items_n[start_n:]
            assert sliced[0]["message_id"] == "m5"
            assert [x["message_id"] for x in sliced[:10]] == [f"m{i}" for i in range(5, 15)]

        # Turn 6 (达到 15 条 > 10+4)：统一 rebase 回最新 10 条 [m10..m19]
        items_over = make_items(20)
        start_over, hit_over = apply_history_cache_anchor(
            items_over, bot_id="gemini", conversation_id="g1", cutoff_at=None,
            max_history_length=10, stride=4, ttl_seconds=3600, now=150.0,
        )
        assert hit_over is False
        assert [x["message_id"] for x in items_over[start_over:]] == [f"m{i}" for i in range(10, 20)]

    def test_anchor_rebases_on_ttl_expiry_recall_and_clear(self):
        from app.ai.prompt_cache import apply_history_cache_anchor, clear_history_cache_anchor

        items = [{"message_id": f"m{i}", "timestamp": f"2026-12-07 10:00:{i:02d}"} for i in range(16)]
        apply_history_cache_anchor(
            items[:15], bot_id="openai", conversation_id="g2", cutoff_at=None,
            max_history_length=10, stride=4, ttl_seconds=600, now=100.0,
        )

        # TTL 过期 → rebase
        start_exp, hit_exp = apply_history_cache_anchor(
            items, bot_id="openai", conversation_id="g2", cutoff_at=None,
            max_history_length=10, stride=4, ttl_seconds=600, now=800.0,
        )
        assert hit_exp is False
        assert items[start_exp]["message_id"] == "m6"

        # 锚点消息 m6 被撤回 → rebase，且不泄漏 m6
        items_recalled = [x for x in items if x["message_id"] != "m6"] + [
            {"message_id": "m16", "timestamp": "2026-12-07 10:00:16"}
        ]
        start_rec, hit_rec = apply_history_cache_anchor(
            items_recalled, bot_id="openai", conversation_id="g2", cutoff_at=None,
            max_history_length=10, stride=4, ttl_seconds=600, now=810.0,
        )
        assert hit_rec is False
        assert "m6" not in [x["message_id"] for x in items_recalled[start_rec:]]

        # 显式 clear 立即失效（兼容原始 conversation_id 与 dingtalk_/wecom_ 前缀 session_key）
        assert clear_history_cache_anchor("g2", bot_id="openai") == 1
        apply_history_cache_anchor(
            items[:15], bot_id="openai", conversation_id="cid_prefixed_test", cutoff_at=None,
            max_history_length=10, stride=4, ttl_seconds=600, now=820.0,
        )
        assert clear_history_cache_anchor("dingtalk_cid_prefixed_test", bot_id="openai") == 1
        apply_history_cache_anchor(
            items[:15], bot_id="openai", conversation_id="cid_wecom_test", cutoff_at=None,
            max_history_length=10, stride=4, ttl_seconds=600, now=825.0,
        )
        assert clear_history_cache_anchor("wecom_cid_wecom_test", bot_id="openai") == 1

    def test_anchor_headroom_and_default_ttl_align_with_empirical_cache_bounds(self):
        from app import config as app_config
        from app.ai import prompt_cache

        assert prompt_cache._DWS_NOISE_HEADROOM == 30
        assert app_config.HISTORY_CACHE_ANCHOR_TTL_SECONDS == 1800 or os.getenv("HISTORY_CACHE_ANCHOR_TTL_SECONDS")
        items = [{"message_id": f"m{i}", "timestamp": f"2026-12-07 10:00:{i:02d}"} for i in range(50)]
        prompt_cache.apply_history_cache_anchor(
            items, bot_id="gemini", conversation_id="g-headroom", cutoff_at=None,
            max_history_length=50, stride=20, ttl_seconds=1800, now=100.0,
        )
        # 50 + 20 + 1 + 30 = 101 → 封顶 dws 单页上限 100，最大化容纳系统/噪声消息防锚点早掉
        limit = prompt_cache.get_anchor_fetch_limit(
            bot_id="gemini", conversation_id="g-headroom", cutoff_at=None,
            max_history_length=50, base_limit=40, current_count=1,
            stride=20, ttl_seconds=1800, now=120.0,
        )
        assert limit == 100

    def test_anchor_store_evicts_oldest_when_over_capacity(self):
        from app.ai import prompt_cache

        for i in range(prompt_cache._MAX_ANCHOR_ENTRIES + 20):
            items = [{"message_id": f"m{i}", "timestamp": "2026-12-07 10:00:00"}]
            prompt_cache.apply_history_cache_anchor(
                items, bot_id="gemini", conversation_id=f"conv-{i}", cutoff_at=None,
                max_history_length=10, stride=5, ttl_seconds=3600, now=float(i),
            )
        assert len(prompt_cache._history_anchors) <= prompt_cache._MAX_ANCHOR_ENTRIES

    @pytest.mark.asyncio
    async def test_dws_bundle_multi_turn_prefix_stability_and_canonical_current_meta(self, monkeypatch):
        from app.dws_context import (
            DwsCorpCheckResult,
            fetch_dws_context_bundle,
            reset_dws_RuntimeState_for_tests,
        )

        reset_dws_RuntimeState_for_tests()
        monkeypatch.setattr("app.dws_context.cfg.MAX_HISTORY_LENGTH", 10)
        monkeypatch.setattr("app.dws_context.cfg.DWS_CONTEXT_LIMIT", 10)
        monkeypatch.setattr("app.dws_context.cfg.ENABLE_HISTORY_CACHE_ANCHOR", True)
        monkeypatch.setattr("app.dws_context.cfg.HISTORY_CACHE_ANCHOR_STRIDE", 5)

        base_time = datetime(2026, 12, 7, 10, 0, 0)
        all_rows = [
            {
                "messageId": f"msg-{i}",
                "sender": "我司曾工" if i % 2 == 0 else "马毅杰",
                "text": f"讨论第 {i} 条",
                "createTime": (base_time + timedelta(seconds=i)).strftime("%Y-%m-%d %H:%M:%S"),
            }
            for i in range(30)
        ]

        seen_limits = []

        async def run_turn(upto_idx: int, *, use_anchor: bool = True):
            window_rows = all_rows[: upto_idx + 1]
            curr_row = window_rows[-1]

            async def fake_query(args, **_kwargs):
                limit = int(args[args.index("--limit") + 1])
                seen_limits.append(limit)
                return {"messages": window_rows[-limit:]}

            incoming = SimpleNamespace(
                message_id=curr_row["messageId"],
                sender_nick="旧昵称",
                chatbot_user_id="bot",
                chatbot_corp_id="corp",
                text=SimpleNamespace(content=curr_row["text"], extensions={}),
                extensions={},
            )
            with patch("app.dws_context.check_dws_corp_access", new_callable=AsyncMock, return_value=DwsCorpCheckResult(allowed=True)), \
                 patch("app.dws_context.run_dws_readonly_json", side_effect=fake_query):
                return await fetch_dws_context_bundle(
                    conversation_id="conv-anchor-e2e",
                    is_group=False,
                    incoming_messages=[incoming],
                    current_message_ids=[curr_row["messageId"]],
                    raw_user_content=curr_row["text"],
                    history_messages=[],
                    dws_only=True,
                    use_history_cache_anchor=use_anchor,
                )

        # Turn 1：冷启动取 msg-10..msg-19（10 条），同时回填规范时间戳与发送人
        b1 = await run_turn(20)
        ids1 = [m["message_id"] for m in b1.merged_history]
        assert ids1 == [f"msg-{i}" for i in range(10, 20)]
        assert b1.current_message_timestamp == all_rows[20]["createTime"]
        assert b1.current_message_sender == all_rows[20]["sender"]

        # 命令读取（use_history_cache_anchor=False）不能干扰已建锚点
        b_cmd = await run_turn(22, use_anchor=False)
        assert len(b_cmd.merged_history) == 10

        # Turn 2：新增 2 条消息，锚点命中，拉取上限自动放宽，前缀 msg-10..msg-19 100% 稳定
        b2 = await run_turn(22)
        ids2 = [m["message_id"] for m in b2.merged_history]
        assert ids2[:10] == ids1
        assert ids2 == [f"msg-{i}" for i in range(10, 22)]
        assert seen_limits[-1] > 11

        # Turn 3：超过 10+5=15 条（累计 16 条）→ 统一 rebase 回最新 10 条 msg-16..msg-25
        b3 = await run_turn(26)
        ids3 = [m["message_id"] for m in b3.merged_history]
        assert ids3 == [f"msg-{i}" for i in range(16, 26)]

    @pytest.mark.asyncio
    async def test_historical_image_label_does_not_renumber_earlier_messages(self, monkeypatch):
        from app.dws_context import (
            DwsCorpCheckResult,
            fetch_dws_context_bundle,
            reset_dws_RuntimeState_for_tests,
        )
        from app.dws_files import QuotedMediaAndDocsResult

        reset_dws_RuntimeState_for_tests()
        monkeypatch.setattr("app.dws_context.cfg.MAX_HISTORY_LENGTH", 10)
        monkeypatch.setattr("app.dws_context.cfg.DWS_MAX_QUOTE_IMAGES", 4)

        def img_row(mid, sender, ts):
            return {
                "messageId": mid,
                "conversationId": "cid-img",
                "sender": sender,
                "messageType": "picture",
                "text": "[图片]",
                "createTime": ts,
                "resources": [{"resourceId": mid, "resourceIdType": "mediaId", "resourceType": "image"}],
            }

        row1 = img_row("img-1", "甲", "2026-12-07 10:00:01")
        row2 = img_row("img-2", "乙", "2026-12-07 10:00:02")

        async def fetch(rows):
            with patch("app.dws_context.check_dws_corp_access", new_callable=AsyncMock, return_value=DwsCorpCheckResult(allowed=True)), \
                 patch("app.dws_context.run_dws_readonly_json", new_callable=AsyncMock, return_value={"messages": rows}), \
                 patch("app.dws_context.fetch_quoted_media_and_docs", new_callable=AsyncMock,
                       side_effect=lambda **kw: QuotedMediaAndDocsResult(images=[b"\x89PNG\r\n\x1a\n" + kw["quotes"][0].message_id.encode()])):
                return await fetch_dws_context_bundle(
                    conversation_id="cid-img", is_group=False, incoming_messages=[],
                    current_message_ids=[], raw_user_content="看图", history_messages=[], dws_only=True,
                )

        b1 = await fetch([row1])
        b2 = await fetch([row1, row2])

        # 新增 img-2 后，img-1 的内容必须逐字节完全一致（不出现 历史图片1/2 漂移）
        assert b1.merged_history[0]["content"] == b2.merged_history[0]["content"]
        assert "[历史图片，2026-12-07 10:00:01，发送人 甲]" in b2.merged_history[0]["content"]
        assert "[历史图片1" not in b2.merged_history[0]["content"]

    @pytest.mark.asyncio
    async def test_failed_quote_recall_turn_does_not_mutate_history_cache_anchor(self, monkeypatch):
        from app.ai import prompt_cache
        from app.dws_context import (
            DwsAuthIdentity,
            DwsCorpCheckResult,
            fetch_dws_context_bundle,
            reset_dws_RuntimeState_for_tests,
        )

        reset_dws_RuntimeState_for_tests()
        monkeypatch.setattr("app.dws_context.cfg.MAX_HISTORY_LENGTH", 2)
        monkeypatch.setattr("app.dws_context.cfg.DWS_CONTEXT_LIMIT", 2)
        monkeypatch.setattr("app.dws_context.cfg.ENABLE_HISTORY_CACHE_ANCHOR", True)
        monkeypatch.setattr("app.dws_context.cfg.HISTORY_CACHE_ANCHOR_STRIDE", 1)

        # 预先建立一个指向 m1 的锚点。用远早于当前 monotonic 的时间戳，
        # 避免锚点是否过期取决于机器 uptime（CI 新 runner 上 monotonic 很小，
        # now=100.0 会让锚点“未过期”并扩窗跳过邻居查询，测试随环境漂移）。
        existing_items = [
            {"message_id": "m1", "timestamp": "2026-12-07 10:00:01"},
            {"message_id": "m2", "timestamp": "2026-12-07 10:00:02"},
        ]
        prompt_cache.apply_history_cache_anchor(
            existing_items,
            bot_id=prompt_cache._anchor_key(
                __import__("app.config", fromlist=["BOT_ID"]).BOT_ID, "cid-abort", None, 2
            )[0],
            conversation_id="cid-abort",
            cutoff_at=None,
            max_history_length=2,
            stride=1,
            ttl_seconds=1800,
            now=time.monotonic() - 10000.0,
        )
        before_snapshot = dict(prompt_cache._history_anchors)

        # 本轮有 4 条可见历史（若提交将强制 rebase 到 m3），但引用邻居查出当前消息已撤回并 fail-closed 中止
        recent_rows = [
            {"messageId": "m1", "conversationId": "cid-abort", "sender": "甲", "text": "旧1", "createTime": "2026-12-07 10:00:01"},
            {"messageId": "m2", "conversationId": "cid-abort", "sender": "甲", "text": "旧2", "createTime": "2026-12-07 10:00:02"},
            {"messageId": "m3", "conversationId": "cid-abort", "sender": "甲", "text": "旧3", "createTime": "2026-12-07 10:00:03"},
            {"messageId": "m4", "conversationId": "cid-abort", "sender": "甲", "text": "旧4", "createTime": "2026-12-07 10:00:04"},
            {
                "messageId": "curr-1",
                "conversationId": "cid-abort",
                "sender": "乙",
                "text": "追问",
                "createTime": "2026-12-07 10:00:05",
                "quotedMessage": {
                    "messageId": "m1",
                    "conversationId": "cid-abort",
                    "sender": "甲",
                    "text": "旧1",
                    "createTime": "2026-12-07 10:00:01",
                },
            },
        ]

        async def fake_query(args, **_kwargs):
            if "--direction" in args:
                # 邻居查询发现当前消息已撤回
                return {"messages": [{"messageId": "curr-1", "isRecalled": True}]}
            return {"messages": recent_rows}

        incoming = SimpleNamespace(
            message_id="curr-1",
            sender_nick="乙",
            chatbot_user_id="bot",
            chatbot_corp_id="corp",
            text=SimpleNamespace(content="追问", extensions={}),
            extensions={},
        )
        with patch(
            "app.dws_context.check_dws_corp_access",
            new_callable=AsyncMock,
            return_value=DwsCorpCheckResult(allowed=True, identity=DwsAuthIdentity(corp_id="corp")),
        ), patch("app.dws_context.run_dws_readonly_json", side_effect=fake_query):
            bundle = await fetch_dws_context_bundle(
                conversation_id="cid-abort",
                is_group=False,
                incoming_messages=[incoming],
                current_message_ids=["curr-1"],
                raw_user_content="追问",
                history_messages=[],
                dws_only=True,
                quote_before=5,
                quote_after=5,
            )

        assert bundle.context_error
        # fail-closed 中止的轮次绝不能覆盖/rebase 既有锚点
        assert prompt_cache._history_anchors == before_snapshot

    @pytest.mark.asyncio
    async def test_restored_bqb_card_does_not_redownload_sticker_or_evict_user_history_image(self, monkeypatch):
        from app.dws_context import (
            DwsAuthIdentity,
            DwsCorpCheckResult,
            fetch_dws_context_bundle,
            reset_dws_RuntimeState_for_tests,
        )
        from app.dws_files import QuotedMediaAndDocsResult

        reset_dws_RuntimeState_for_tests()
        monkeypatch.setattr("app.dws_context.cfg.MAX_HISTORY_LENGTH", 10)
        monkeypatch.setattr("app.dws_context.cfg.DWS_MAX_QUOTE_IMAGES", 1)

        rows = [
            {
                "messageId": "user-photo",
                "conversationId": "cid-bqb",
                "sender": "甲",
                "messageType": "picture",
                "text": "[图片]",
                "createTime": "2026-12-07 10:00:01",
                "resources": [{"resourceId": "@luser-real-photo", "resourceIdType": "mediaId", "resourceType": "image"}],
            },
            {
                "messageId": "bot-bqb-card",
                "conversationId": "cid-bqb",
                "sender": "Gem",
                "senderId": "bot-1",
                "sendType": "robot",
                "flowStatus": 3,
                "messageType": "interactiveCard",
                "text": "扎心了老铁\n\n![灵魂快要出窍](@lAHPM2UXZxcSticker)\n\nref:cb1-token",
                "createTime": "2026-12-07 10:00:02",
            },
        ]

        async def fake_restore(items, **_scope):
            return [
                {**it, "display_text": "扎心了老铁 [[bqb:金馆长熊猫 灵魂快要出窍]]"}
                if it["message_id"] == "bot-bqb-card"
                else it
                for it in items
            ]

        fetched_ids = []

        async def fake_fetch_media(**kwargs):
            qid = kwargs["quotes"][0].message_id
            fetched_ids.append(qid)
            return QuotedMediaAndDocsResult(images=[f"bytes-{qid}".encode()])

        with patch(
            "app.dws_context.check_dws_corp_access",
            new_callable=AsyncMock,
            return_value=DwsCorpCheckResult(allowed=True, identity=DwsAuthIdentity(corp_id="corp")),
        ), patch("app.dws_context.run_dws_readonly_json", new_callable=AsyncMock, return_value={"messages": rows}), \
             patch("app.dws_context.restore_card_bodies", side_effect=fake_restore), \
             patch("app.dws_context.fetch_quoted_media_and_docs", side_effect=fake_fetch_media):
            bundle = await fetch_dws_context_bundle(
                conversation_id="cid-bqb",
                is_group=False,
                incoming_messages=[],
                current_message_ids=[],
                raw_user_content="继续",
                history_messages=[],
                dws_only=True,
            )

        # BQB 卡片被 canonical body 恢复后不再作为视觉图片下载，且不挤占仅有的 1 个历史图片预算
        assert fetched_ids == ["user-photo"]
        assert bundle.context_images == [b"bytes-user-photo"]
        bqb_entry = next(m for m in bundle.merged_history if m["message_id"] == "bot-bqb-card")
        assert "[[bqb:金馆长熊猫 灵魂快要出窍]]" in bqb_entry["content"]
        assert "images" not in bqb_entry

        # 对照：AI 生图卡片未写 card_body（restore_card_bodies 原样返回），其生成图片必须继续回读
        gen_rows = [
            {
                "messageId": "bot-gen-card",
                "conversationId": "cid-gen",
                "sender": "Gem",
                "senderId": "bot-1",
                "sendType": "robot",
                "flowStatus": 3,
                "messageType": "interactiveCard",
                "text": "已为你生成图片：\n\n![生成图片1](@lgen-card-image-1)",
                "createTime": "2026-12-07 10:01:00",
            },
        ]
        gen_fetched_ids = []

        async def fake_fetch_gen(**kwargs):
            qid = kwargs["quotes"][0].message_id
            gen_fetched_ids.append(qid)
            return QuotedMediaAndDocsResult(images=[b"generated-image-bytes"])

        with patch(
            "app.dws_context.check_dws_corp_access",
            new_callable=AsyncMock,
            return_value=DwsCorpCheckResult(allowed=True, identity=DwsAuthIdentity(corp_id="corp")),
        ), patch("app.dws_context.run_dws_readonly_json", new_callable=AsyncMock, return_value={"messages": gen_rows}), \
             patch("app.dws_context.restore_card_bodies", side_effect=lambda items, **_s: list(items)), \
             patch("app.dws_context.fetch_quoted_media_and_docs", side_effect=fake_fetch_gen):
            gen_bundle = await fetch_dws_context_bundle(
                conversation_id="cid-gen",
                is_group=False,
                incoming_messages=[],
                current_message_ids=[],
                raw_user_content="再改一下",
                history_messages=[],
                dws_only=True,
            )

        assert gen_fetched_ids == ["bot-gen-card"]
        assert gen_bundle.context_images == [b"generated-image-bytes"]


class TestSystemPromptAndMemberStability:
    """系统提示分段布局与群成员确定性排序测试。"""

    def test_parse_members_sorts_deterministically_by_id(self):
        from app.dws_members import parse_members

        payload_a = {
            "complete": True,
            "users": [
                {"openDingtalkId": "u-zeta", "name": "张伟"},
                {"openDingtalkId": "u-alpha", "name": "曾工"},
                {"openDingtalkId": "u-mid", "name": "杰少"},
            ],
        }
        payload_b = {"complete": True, "users": list(reversed(payload_a["users"]))}

        members_a, _ = parse_members(payload_a)
        members_b, _ = parse_members(payload_b)
        assert members_a == members_b
        assert [m["id"] for m in members_a] == ["u-alpha", "u-mid", "u-zeta"]

    def test_member_context_placed_inside_semi_stable_cached_block_before_date(self):
        from app.ai.system_prompt import build_system_prompt_blocks

        fixed = datetime(2026, 12, 7, 9, 0, 0, tzinfo=timezone(timedelta(hours=8)))
        blocks = build_system_prompt_blocks(
            group_info={"name": "AI群"},
            soul_content="简洁直接",
            bot_name="小克",
            current_date=fixed,
            member_context="以下是当前群成员数据：[{编号: 1}]",
        )
        assert len(blocks) == 3
        assert blocks[1]["cache_control"] == {"type": "ephemeral"}
        assert "当前群成员数据" in blocks[1]["text"]
        assert "当前群成员数据" not in blocks[2]["text"]
        assert "## 时间" in blocks[2]["text"]

    def test_search_summary_inserted_after_existing_system_message(self):
        from app.openai_client import _inject_search_summary_message

        msgs = [
            {"role": "system", "content": "静态系统提示"},
            {"role": "user", "content": "今天新闻"},
        ]
        out = _inject_search_summary_message(msgs, "摘要内容")
        assert out[0] == {"role": "system", "content": "静态系统提示"}
        assert out[1]["role"] == "system" and "摘要内容" in out[1]["content"]
        assert out[2] == {"role": "user", "content": "今天新闻"}


class TestBackendCachePropagationAndRouters:
    """各后端 prompt_cache_key、X-Session-Id、历史断点与路由前缀稳定测试。"""

    @pytest.mark.asyncio
    async def test_openai_gpt_sends_prompt_cache_key_and_session_header_without_prev_id(self, monkeypatch):
        import app.openai_client as oc

        captured_bodies = []
        captured_headers = []

        async def handle(request):
            captured_bodies.append(json.loads(request.content))
            captured_headers.append(dict(request.headers))
            resp = {
                "id": "resp_1", "object": "response", "created_at": 1,
                "status": "completed", "model": "gpt-6.1-terra", "output": [],
            }
            events = [
                {"type": "response.created", "response": resp},
                {"type": "response.output_text.delta", "delta": "OK"},
                {"type": "response.completed", "response": resp},
            ]
            body = "".join(f"data: {json.dumps(e)}\n\n" for e in events) + "data: [DONE]\n\n"
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body)

        transport = httpx.AsyncClient(transport=httpx.MockTransport(handle), trust_env=False)
        client = openai.AsyncOpenAI(api_key="test", base_url="http://127.0.0.1:12345/v1", http_client=transport)
        monkeypatch.setattr(oc, "_build_client", lambda: client)
        monkeypatch.setattr(
            oc, "get_litellm_model_config",
            lambda _: {
                "model": "gpt-6.1-terra", "region": "global",
                "supports_reasoning": True, "supports_search": False, "supports_vision": True,
            },
        )
        try:
            chunks = [
                c async for c in oc.call_openai_stream(
                    [{"role": "user", "content": "你好"}],
                    target_model="fast",
                    conversation_id="",  # 钉钉保持禁用 previous_response_id
                    cache_session_id="group-123",
                )
            ]
        finally:
            await client.close()

        assert "".join(c.get("content", "") for c in chunks) == "OK"
        assert "previous_response_id" not in captured_bodies[0]
        key = captured_bodies[0]["prompt_cache_key"]
        assert key.startswith("dtbot-") and len(key) <= 64
        assert captured_headers[0]["x-session-id"] == key

    @pytest.mark.asyncio
    async def test_openai_claude_attaches_history_breakpoint_and_omits_prompt_cache_key(self, monkeypatch):
        import app.openai_client as oc

        captured_bodies = []
        captured_headers = []

        async def handle(request):
            captured_bodies.append(json.loads(request.content))
            captured_headers.append(dict(request.headers))
            resp = {
                "id": "resp_c", "object": "response", "created_at": 1,
                "status": "completed", "model": "claude-sonnet-5-5-low", "output": [],
            }
            events = [
                {"type": "response.created", "response": resp},
                {"type": "response.output_text.delta", "delta": "收到"},
                {"type": "response.completed", "response": resp},
            ]
            body = "".join(f"data: {json.dumps(e)}\n\n" for e in events) + "data: [DONE]\n\n"
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body)

        transport = httpx.AsyncClient(transport=httpx.MockTransport(handle), trust_env=False)
        client = openai.AsyncOpenAI(api_key="test", base_url="http://127.0.0.1:12345/v1", http_client=transport)
        monkeypatch.setattr(oc, "_build_client", lambda: client)
        monkeypatch.setattr(
            oc, "get_litellm_model_config",
            lambda _: {
                "model": "claude-sonnet-5-5-low", "region": "global",
                "supports_reasoning": True, "supports_search": False, "supports_vision": True,
            },
        )
        messages = [
            {
                "role": "system",
                "content": [
                    {"type": "text", "text": "稳定段", "cache_control": {"type": "ephemeral"}},
                    {"type": "text", "text": "半稳段", "cache_control": {"type": "ephemeral"}},
                    {"type": "text", "text": "日期"},
                ],
            },
            {"role": "user", "content": "上一问"},
            {"role": "assistant", "content": "上一答"},
            {"role": "user", "content": "当前追问"},
        ]
        try:
            chunks = [
                c async for c in oc.call_openai_stream(
                    messages,
                    target_model="fast",
                    conversation_id="",
                    cache_session_id="group-claude",
                )
            ]
        finally:
            await client.close()

        assert "".join(c.get("content", "") for c in chunks) == "收到"
        req = captured_bodies[0]
        assert "prompt_cache_key" not in req
        assert captured_headers[0]["x-session-id"].startswith("dtbot-")
        assert req["input"][2]["role"] == "assistant"
        assert req["input"][2]["content"] == [
            {"type": "output_text", "text": "上一答", "cache_control": {"type": "ephemeral"}}
        ]
        assert req["input"][3] == {"role": "user", "content": "当前追问"}

    @pytest.mark.asyncio
    async def test_openai_chat_completions_extracts_cached_tokens(self):
        from app.openai_client import call_openai_stream

        chunk_content = MagicMock()
        chunk_content.model = "gemini-4-neon"
        delta = MagicMock(content="答案", reasoning_content=None, thinking=None, model_extra={})
        chunk_content.choices = [MagicMock(delta=delta)]
        chunk_content.usage = None

        chunk_usage = MagicMock()
        chunk_usage.choices = []
        chunk_usage.usage = MagicMock(
            prompt_tokens=2000,
            completion_tokens=50,
            prompt_tokens_details=MagicMock(cached_tokens=1500),
        )

        async def aiter():
            yield chunk_content
            yield chunk_usage

        mock_client = MagicMock()
        mock_client.chat.completions.create = AsyncMock(return_value=aiter())
        with patch("app.openai_client._build_client", return_value=mock_client), \
             patch("app.openai_client.get_litellm_model_config", return_value={
                 "model": "gemini-4-neon", "region": "global",
                 "supports_reasoning": False, "supports_search": False, "supports_vision": True,
             }):
            chunks = [
                c async for c in call_openai_stream(
                    [{"role": "user", "content": "hi"}],
                    target_model="fast",
                    cache_session_id="gem-group",
                )
            ]

        usage = next(c["usage"] for c in chunks if "usage" in c)
        assert usage["cached_tokens"] == 1500
        assert mock_client.chat.completions.create.call_args.kwargs["extra_headers"]["X-Session-Id"].startswith("dtbot-")

    @pytest.mark.asyncio
    async def test_gemini_stream_and_router_send_session_header_and_stable_prefix(self):
        from app import gemini_client

        router_calls = []

        async def fake_router_stream(**kwargs):
            router_calls.append(kwargs)
            part = MagicMock(thought=False, text='{"route_slot":"fast","thinking_level":"low","need_search":false}')
            chunk = MagicMock(candidates=[MagicMock(content=MagicMock(parts=[part]))])

            async def gen():
                yield chunk

            return gen()

        mock_client = MagicMock()
        mock_client.aio.models.generate_content_stream = AsyncMock(side_effect=fake_router_stream)
        with patch.object(gemini_client, "client", mock_client):
            await gemini_client.analyze_complexity_with_model("问题A", has_images=False)
            await gemini_client.analyze_complexity_with_model("完全不同的问题B", has_images=True)

        assert len(router_calls) == 2
        # 静态路由规则在 system_instruction 中逐字节一致，且附带稳定 X-Session-Id
        assert router_calls[0]["config"].system_instruction == router_calls[1]["config"].system_instruction
        assert "问题A" not in router_calls[0]["config"].system_instruction
        assert router_calls[0]["config"].http_options.headers["X-Session-Id"] == (
            router_calls[1]["config"].http_options.headers["X-Session-Id"]
        )

        # 主对话流：带 cache_session_id 时注入 X-Session-Id，且图片工具说明位于 system_instruction 前部
        stream_calls = []

        async def fake_main_stream(**kwargs):
            stream_calls.append(kwargs)
            part = MagicMock(thought=False, text="ok")
            cand = MagicMock(content=MagicMock(parts=[part]), finish_reason="STOP", grounding_metadata=None)
            chunk = MagicMock(candidates=[cand], usage_metadata=None, model_version="gemini-4-neon")

            async def gen():
                yield chunk

            return gen()

        mock_client.aio.models.generate_content_stream = AsyncMock(side_effect=fake_main_stream)
        with patch.object(gemini_client, "client", mock_client):
            _ = [
                c async for c in gemini_client.call_gemini_stream(
                    [
                        {"role": "system", "content": "稳定部分\n\n## 时间\n2026年12月7日"},
                        {"role": "user", "content": "hi"},
                    ],
                    target_model="gemini-4-neon",
                    cache_session_id="conv-gem-1",
                    enable_image_tools=True,
                )
            ]

        cfg_sent = stream_calls[0]["config"]
        assert cfg_sent.http_options.headers["X-Session-Id"].startswith("dtbot-")
        assert cfg_sent.system_instruction.index("generate and edit images") < cfg_sent.system_instruction.index("## 时间")

    @pytest.mark.asyncio
    async def test_openai_router_static_prefix_and_claude_bad_request_fallback(self, monkeypatch):
        import app.openai_client as oc

        calls = []
        resp = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content='{"model":"fast","thinking_level":"low"}'))]
        )

        # 场景 1：GPT 路由 — system 消息逐字节一致，带 prompt_cache_key 与 X-Session-Id
        async def create_gpt(**kwargs):
            calls.append(kwargs)
            return resp

        client = MagicMock()
        client.chat.completions.create = create_gpt
        monkeypatch.setattr(oc, "_build_client", lambda: client)
        monkeypatch.setattr(oc, "MODEL_ROUTER", "gpt-6-luna")
        await oc.analyze_complexity_with_openai("问题1")
        await oc.analyze_complexity_with_openai("另一个问题2")

        assert calls[0]["messages"][0] == calls[1]["messages"][0]
        assert calls[0]["messages"][0]["role"] == "system"
        assert calls[0]["prompt_cache_key"] == calls[1]["prompt_cache_key"]
        assert calls[0]["extra_headers"]["X-Session-Id"] == calls[0]["prompt_cache_key"]

        # 场景 2：Claude 路由 — 若网关拒绝数组形态 system content (400)，降级纯文本 system 重试一次
        claude_calls = []

        async def create_claude(**kwargs):
            claude_calls.append(kwargs)
            if isinstance(kwargs["messages"][0]["content"], list):
                req = httpx.Request("POST", "http://127.0.0.1/v1/chat/completions")
                raise openai.BadRequestError("array system unsupported", response=httpx.Response(400, request=req), body=None)
            return resp

        client.chat.completions.create = create_claude
        monkeypatch.setattr(oc, "MODEL_ROUTER", "claude-sonnet-5-5-low")
        result = await oc.analyze_complexity_with_openai("测试降级")
        assert result["model"] == "fast"
        assert len(claude_calls) == 2
        assert isinstance(claude_calls[0]["messages"][0]["content"], list)
        assert claude_calls[0]["messages"][0]["content"][0]["cache_control"] == {"type": "ephemeral"}
        assert isinstance(claude_calls[1]["messages"][0]["content"], str)
        assert "prompt_cache_key" not in claude_calls[0]

    @pytest.mark.asyncio
    async def test_openrouter_stream_uses_cache_session_id_and_history_breakpoint(self, monkeypatch):
        from openrouter import OpenRouter
        import app.openrouter_client as orc

        requests = []

        async def handle(request):
            requests.append(json.loads(request.content))
            ev = {
                "id": "gen-1", "object": "chat.completion.chunk", "created": 1,
                "model": "anthropic/claude-sonnet-4-6",
                "usage": {"prompt_tokens": 100, "completion_tokens": 5, "total_tokens": 105},
                "choices": [{"index": 0, "delta": {"content": "OK"}, "finish_reason": None}],
            }
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=f"data: {json.dumps(ev)}\n\ndata: [DONE]\n\n",
            )

        transport = httpx.AsyncClient(transport=httpx.MockTransport(handle))
        client = OpenRouter(api_key="test", server_url="http://127.0.0.1:12345/api/v1", async_client=transport)
        monkeypatch.setattr(orc, "_build_client", lambda: client)
        monkeypatch.setattr(
            orc, "OPENROUTER_MODEL_CONFIG",
            {"fast": {
                "model": "anthropic/claude-sonnet-4-6", "provider_order": ["Anthropic"],
                "supports_reasoning": False, "supports_vision": True, "supports_search": False,
            }},
        )
        try:
            chunks = [
                c async for c in orc.call_openrouter_stream(
                    [
                        {"role": "system", "content": [{"type": "text", "text": "sys", "cache_control": {"type": "ephemeral"}}]},
                        {"role": "user", "content": "q1"},
                        {"role": "assistant", "content": "a1"},
                        {"role": "user", "content": "q2"},
                    ],
                    target_model="fast",
                    conversation_id="",
                    cache_session_id="conv-or-1",
                )
            ]
        finally:
            await transport.aclose()

        assert "".join(c.get("content", "") for c in chunks) == "OK"
        assert requests[0]["session_id"].startswith("dtbot-")
        assert requests[0]["messages"][2]["content"] == [
            {"text": "a1", "type": "text", "cache_control": {"type": "ephemeral"}}
        ]

    @pytest.mark.asyncio
    async def test_openrouter_sdk_preserves_breakpoint_on_multimodal_history_and_router_provider(self, monkeypatch):
        from openrouter import OpenRouter
        import app.openrouter_client as orc

        requests = []

        async def handle(request):
            requests.append(json.loads(request.content))
            ev = {
                "id": "gen-2", "object": "chat.completion.chunk", "created": 1,
                "model": "anthropic/claude-haiku-4-5",
                "usage": {"prompt_tokens": 50, "completion_tokens": 10, "total_tokens": 60},
                "choices": [{
                    "index": 0,
                    "delta": {"content": '{"model":"fast","thinking_level":"low","need_search":false}'},
                    "finish_reason": None,
                }],
            }
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=f"data: {json.dumps(ev)}\n\ndata: [DONE]\n\n",
            )

        transport = httpx.AsyncClient(transport=httpx.MockTransport(handle))
        client = OpenRouter(api_key="test", server_url="http://127.0.0.1:12345/api/v1", async_client=transport)
        monkeypatch.setattr(orc, "_build_client", lambda: client)
        monkeypatch.setattr(
            orc, "OPENROUTER_MODEL_CONFIG",
            {
                "lite": {
                    "model": "anthropic/claude-haiku-4-5", "provider_order": ["Anthropic"],
                    "supports_reasoning": False, "supports_vision": True, "supports_search": False,
                },
                "fast": {
                    "model": "anthropic/claude-sonnet-4-6", "provider_order": ["Anthropic"],
                    "supports_reasoning": False, "supports_vision": True, "supports_search": False,
                },
            },
        )
        try:
            # 1. 多模态历史消息经过真实 OpenRouter SDK 序列化后，cache_control 必须存活在 text block 上而非被 image_url 静默丢弃
            _ = [
                c async for c in orc.call_openrouter_stream(
                    [
                        {"role": "system", "content": [{"type": "text", "text": "sys", "cache_control": {"type": "ephemeral"}}]},
                        {
                            "role": "user",
                            "content": [
                                {"type": "text", "text": "[2026-12-07 10:00:00] 甲: 看这张图"},
                                {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
                            ],
                        },
                        {"role": "user", "content": "解释一下"},
                    ],
                    target_model="fast",
                    cache_session_id="conv-or-mm",
                )
            ]
            # 2. 路由调用必须携带 provider.order=["Anthropic"] + session_id + system cache_control
            route = await orc.analyze_complexity_with_openrouter("帮我分析代码", has_images=False)
            # 3. 简单后台调用同样携带 provider.order=["Anthropic"] + session_id
            simple_out = await orc.call_openrouter_simple("总结一下")
        finally:
            await transport.aclose()

        assert route["model"] == "fast"
        assert simple_out
        assert len(requests) == 3

        mm_hist = requests[0]["messages"][1]["content"]
        assert mm_hist[0]["type"] == "text"
        assert mm_hist[0]["cache_control"] == {"type": "ephemeral"}
        assert "cache_control" not in mm_hist[1]

        router_req = requests[1]
        assert router_req["provider"]["order"] == ["Anthropic"]
        assert router_req["session_id"].startswith("dtbot-")
        assert router_req["messages"][0]["content"][0]["cache_control"] == {"type": "ephemeral"}

        simple_req = requests[2]
        assert simple_req["provider"]["order"] == ["Anthropic"]
        assert simple_req["session_id"].startswith("dtbot-")

    @pytest.mark.asyncio
    async def test_claude_bridge_logs_cache_metrics(self, monkeypatch, capsys):
        import app.openai_client as oc

        events = [
            {
                "type": "response.created",
                "response": {"id": "r-br", "model": "claude-sonnet-5-5-low", "status": "in_progress"},
            },
            {"type": "response.output_text.delta", "delta": "桥接回复"},
            {
                "type": "response.completed",
                "response": {
                    "id": "r-br",
                    "model": "claude-sonnet-5-5-low",
                    "status": "completed",
                    "usage": {
                        "input_tokens": 4000,
                        "output_tokens": 120,
                        "input_tokens_details": {"cached_tokens": 3000},
                    },
                },
            },
        ]

        async def fake_stream():
            for ev in events:
                yield ev

        mock_client = MagicMock()
        mock_client.responses.create = AsyncMock(return_value=fake_stream())
        chunks = [
            c async for c in oc._stream_via_claude_bridge(
                mock_client,
                "claude-sonnet-5-5-low",
                {"supports_reasoning": False, "supports_vision": True, "supports_search": False},
                [{"role": "user", "content": "今天天气"}],
                0.7,
                None,
                "low",
                0.0,
                cache_session_id="conv-bridge",
            )
        ]
        captured_out = capsys.readouterr().out
        assert any(c.get("usage", {}).get("cached_tokens") == 3000 for c in chunks)
        assert "💾 [Cache] OpenAI/claude-bridge | cached=3000/4000 (75%)" in captured_out

    @pytest.mark.asyncio
    async def test_soul_evolution_prompt_places_static_rules_before_dynamic_conversation(self):
        from app import dingtalk_bot

        captured = []

        async def fake_ask(prompt: str) -> str:
            captured.append(prompt)
            return '{"changed": false}'

        dingtalk_bot._evolve_timestamps.pop("conv-soul-cache", None)
        with patch.object(dingtalk_bot, "_ask_lightweight_model", side_effect=fake_ask), \
             patch.object(dingtalk_bot, "_load_soul", return_value="冷静务实"):
            await dingtalk_bot._maybe_evolve_soul(
                "conv-soul-cache", [{"role": "user", "content": "第一轮内容"}], "回复一"
            )
            dingtalk_bot._evolve_timestamps.pop("conv-soul-cache", None)
            await dingtalk_bot._maybe_evolve_soul(
                "conv-soul-cache", [{"role": "user", "content": "第二轮完全不同的内容"}], "回复二"
            )

        assert len(captured) == 2
        marker = "你当前的性格设定（Soul）:"
        assert captured[0].split(marker)[0] == captured[1].split(marker)[0]
        assert "只返回 JSON" in captured[0].split(marker)[0]

    @pytest.mark.asyncio
    async def test_dingtalk_handler_wires_canonical_timestamp_member_block_and_cache_session_id(self):
        from app.dingtalk_bot import GeminiBotHandler
        from app.dws_context import DwsContextBundle

        handler = object.__new__(GeminiBotHandler)
        handler.card_template_id = "test"
        handler.card_helper = MagicMock()
        handler.card_helper.set_processing_reaction = AsyncMock(return_value=True)
        handler.card_helper.create_and_deliver = AsyncMock(return_value="track")
        handler.card_helper.stream_update = AsyncMock()
        handler.card_helper.update_card = AsyncMock(return_value=True)

        incoming = SimpleNamespace(
            sender_id="u1",
            sender_nick="流昵称",
            sender_staff_id="u1",
            conversation_type="2",
            message_id="m-now",
        )
        bundle = DwsContextBundle(
            dws_available=True,
            merged_history=[
                {"role": "user", "content": "历史1", "sender_nick": "甲", "timestamp": "2026-12-07 10:00:00"},
                {"role": "assistant", "content": "答复1", "bot_id": "openai"},
            ],
            members=[{"id": "u1", "name": "我司曾工"}],
            members_complete=True,
            current_message_timestamp="2026-12-07 10:01:02",
            current_message_sender="我司曾工",
        )
        route = {
            "model": "fast", "thinking_level": "low", "need_search": False,
            "temperature": "balanced", "thinking_text": "思考中", "reason": "test",
        }
        captured = {}

        async def fake_stream():
            yield {"content": "好的"}

        def capture_backend(messages, **kwargs):
            captured["messages"] = messages
            captured["kwargs"] = kwargs
            return fake_stream()

        with patch("app.dingtalk_bot.AI_BACKEND", "openai"), \
             patch("app.dingtalk_bot.BOT_ID", "openai"), \
             patch("app.config.AI_BACKEND", "openai"), \
             patch("app.config.ENABLE_CACHE_BLOCKS", True), \
             patch("app.ai.messages_pipeline.AI_BACKEND", "openai"), \
             patch("app.ai.messages_pipeline.ENABLE_ROLE_REWRITE", True), \
             patch("app.dingtalk_bot.ENABLE_BQB", False), \
             patch("app.dingtalk_bot.DINGTALK_TYPING_ENABLED", False), \
             patch("app.dingtalk_bot.DINGTALK_REFERENCE_AUTO_ENABLED", False), \
             patch("app.dingtalk_bot.USE_STATS", False), \
             patch("app.dingtalk_bot.get_session_key", return_value="session-cache-e2e"), \
             patch("app.dingtalk_bot._load_soul", return_value="务实"), \
             patch("app.dingtalk_bot.fetch_dws_context_bundle", new_callable=AsyncMock, return_value=bundle), \
             patch("app.dingtalk_bot._analyze_with_openai", new_callable=AsyncMock, return_value=route), \
             patch("app.ai.sampling_pipeline.resolve_sampling", return_value=(0.7, None, {})), \
             patch("app.ai.backend.create_backend_stream", side_effect=capture_backend), \
             patch("app.dingtalk_bot._maybe_evolve_soul", new=MagicMock(return_value=None)), \
             patch("app.dingtalk_bot.asyncio.create_task"):
            await handler.handle_ai_stream(
                incoming, "继续聊聊", "cid-cache-e2e", [], current_message_ids=["m-now"]
            )

        # 1. 钉钉保持 conversation_id=""（禁 previous_response_id），同时透传脱敏 cache_session_id
        assert captured["kwargs"]["conversation_id"] == ""
        assert captured["kwargs"]["cache_session_id"].startswith("dtbot-")
        # 2. 群成员数据位于半稳缓存段，且排在每日变动的 ## 时间 之前
        sys_blocks = captured["messages"][0]["content"]
        assert isinstance(sys_blocks, list)
        assert "我司曾工" in sys_blocks[1]["text"]
        assert sys_blocks[1]["cache_control"] == {"type": "ephemeral"}
        assert "## 时间" in sys_blocks[2]["text"]
        assert "我司曾工" not in sys_blocks[2]["text"]
        # 3. 当前 user 消息使用 dws 规范时间戳与发送人
        assert captured["messages"][-1]["content"] == "[2026-12-07 10:01:02] 我司曾工: 继续聊聊"

    def test_clear_and_resume_cutoff_invalidate_history_cache_anchor(self, tmp_path, monkeypatch):
        from app import clear_cutoff
        from app.ai.prompt_cache import (
            apply_history_cache_anchor,
            reset_history_cache_anchors,
        )

        reset_history_cache_anchors()
        monkeypatch.setattr(clear_cutoff, "CUTOFF_DIR", str(tmp_path))
        monkeypatch.setattr(clear_cutoff, "BOT_ID", "gemini")
        monkeypatch.setattr("app.responses_state.clear_response_id", lambda _: None)

        items = [{"message_id": f"m{i}", "timestamp": f"2026-12-07 10:00:{i:02d}"} for i in range(15)]
        apply_history_cache_anchor(
            items[:12], bot_id="gemini", conversation_id="cid-clear", cutoff_at=None,
            max_history_length=10, stride=5, ttl_seconds=1800, now=100.0,
        )
        # 生产环境中 clear_cutoff 接收带渠道前缀的 session_key（dingtalk_<cid>），必须能清掉 raw cid 锚点
        clear_cutoff.set_cutoff("dingtalk_cid-clear", set_by="u1", set_by_nick="甲")
        # 锚点已清除：即使传 cutoff_at=None 也应重新冷启动而非命中旧锚点
        start_after_clear, hit_after_clear = apply_history_cache_anchor(
            items, bot_id="gemini", conversation_id="cid-clear", cutoff_at=None,
            max_history_length=10, stride=5, ttl_seconds=1800, now=110.0,
        )
        assert hit_after_clear is False
        assert items[start_after_clear]["message_id"] == "m5"

        clear_cutoff.reset_cutoff("dingtalk_cid-clear")
        start_after_resume, hit_after_resume = apply_history_cache_anchor(
            items, bot_id="gemini", conversation_id="cid-clear", cutoff_at=None,
            max_history_length=10, stride=5, ttl_seconds=1800, now=120.0,
        )
        assert hit_after_resume is False
        assert items[start_after_resume]["message_id"] == "m5"

    @pytest.mark.asyncio
    async def test_dingtalk_clear_and_resume_delegate_anchor_invalidation_once_via_clear_cutoff(
        self, tmp_path, monkeypatch
    ):
        from app import clear_cutoff, dingtalk_bot
        from app.ai import prompt_cache
        from app.dingtalk_bot import GeminiBotHandler

        prompt_cache.reset_history_cache_anchors()
        monkeypatch.setattr(clear_cutoff, "CUTOFF_DIR", str(tmp_path))
        monkeypatch.setattr(clear_cutoff, "BOT_ID", "gemini")
        monkeypatch.setattr(dingtalk_bot, "BOT_ID", "gemini")
        monkeypatch.setattr("app.responses_state.clear_response_id", lambda _: None)

        handler = object.__new__(GeminiBotHandler)
        handler.reply_markdown = MagicMock()
        handler._sync_dws_for_command = AsyncMock(return_value=True)
        handler._read_dws_command_history = AsyncMock(
            return_value=[{"timestamp": "2026-12-07 10:00:00", "content": "历史"}]
        )

        items = [{"message_id": f"m{i}", "timestamp": f"2026-12-07 10:00:{i:02d}"} for i in range(12)]

        def make_incoming(msg_id: str, text: str):
            return SimpleNamespace(
                message_id=msg_id,
                message_type="text",
                text=SimpleNamespace(content=text),
                sender_id="u1",
                sender_staff_id="u1",
                sender_nick="甲",
                conversation_id="cid-cmd-single-source",
                conversation_type="2",
                is_in_at_list=True,
                at_users=[],
                extensions={},
            )

        with patch.object(
            prompt_cache,
            "clear_history_cache_anchor",
            wraps=prompt_cache.clear_history_cache_anchor,
        ) as spy_clear, patch(
            "app.dingtalk_bot.dingtalk_stream.ChatbotMessage.from_dict",
            side_effect=[
                make_incoming("cmd-clear-1", "/clear"),
                make_incoming("cmd-resume-1", "/resume"),
            ],
        ):
            # 1. /clear：仅通过 clear_cutoff.set_cutoff 清理一次锚点，无重复调用
            prompt_cache.apply_history_cache_anchor(
                items,
                bot_id="gemini",
                conversation_id="cid-cmd-single-source",
                cutoff_at=None,
                max_history_length=10,
                stride=5,
                ttl_seconds=1800,
                now=100.0,
            )
            await handler.process(SimpleNamespace(data={}))
            assert spy_clear.call_count == 1
            assert not any(k[1] == "cid-cmd-single-source" for k in prompt_cache._history_anchors)

            # 2. /resume：仅通过 clear_cutoff.reset_cutoff 清理一次锚点，无重复调用
            prompt_cache.apply_history_cache_anchor(
                items,
                bot_id="gemini",
                conversation_id="cid-cmd-single-source",
                cutoff_at=None,
                max_history_length=10,
                stride=5,
                ttl_seconds=1800,
                now=110.0,
            )
            await handler.process(SimpleNamespace(data={}))
            assert spy_clear.call_count == 2
            assert not any(k[1] == "cid-cmd-single-source" for k in prompt_cache._history_anchors)


class TestRemainingCacheHardening:
    """针对引用邻居 BQB 剪枝、群聊 @机器人跨轮一致、按后端 TTL 默认值与锚点并发锁的回归测试。"""

    def setup_method(self):
        from app.ai.prompt_cache import reset_history_cache_anchors

        reset_history_cache_anchors()

    def teardown_method(self):
        from app.ai.prompt_cache import reset_history_cache_anchors

        reset_history_cache_anchors()

    @pytest.mark.asyncio
    async def test_quote_neighbor_and_explicit_quote_bqb_card_prune_sticker_without_hurting_gen_card(
        self, monkeypatch
    ):
        from app.dws_context import (
            DwsAuthIdentity,
            DwsCorpCheckResult,
            fetch_dws_context_bundle,
            reset_dws_RuntimeState_for_tests,
        )
        from app.dws_files import QuotedMediaAndDocsResult

        reset_dws_RuntimeState_for_tests()
        monkeypatch.setattr("app.dws_context.cfg.MAX_HISTORY_LENGTH", 1)
        monkeypatch.setattr("app.dws_context.cfg.DWS_MAX_QUOTE_IMAGES", 1)

        # 场景 1：可见窗口外的引用邻居包含 1 条真实图片 + 1 条被恢复为 canonical body 的 BQB 卡片
        # BQB 卡片若未在引用邻居分支剪枝，会在 reversed(media_sources) 中抢先耗尽仅有 1 张图片预算
        rows = [
            {
                "messageId": "neighbor-photo",
                "conversationId": "cid-nb",
                "sender": "甲",
                "messageType": "picture",
                "text": "[图片]",
                "createTime": "2026-12-07 10:00:00",
                "resources": [
                    {"resourceId": "@lneighbor-photo", "resourceIdType": "mediaId", "resourceType": "image"}
                ],
            },
            {
                "messageId": "quote-target",
                "conversationId": "cid-nb",
                "sender": "乙",
                "text": "被引用讨论点",
                "createTime": "2026-12-07 10:00:01",
            },
            {
                # 真实 dws 机器人卡片投影可能仅带 sendType="robot" + flowStatus=3（不含 senderType/interactiveCard）
                "messageId": "neighbor-bqb-card",
                "conversationId": "cid-nb",
                "sender": "Gem",
                "senderId": "bot-1",
                "sendType": "robot",
                "flowStatus": 3,
                "text": "收到啦\n\n![开心](@lAHPM2NeighborSticker)\n\nref:cb1-token",
                "createTime": "2026-12-07 10:00:02",
            },
            {
                "messageId": "latest-msg",
                "conversationId": "cid-nb",
                "sender": "丙",
                "text": "最新普通消息",
                "createTime": "2026-12-07 10:00:03",
            },
            {
                "messageId": "curr-nb",
                "conversationId": "cid-nb",
                "sender": "丁",
                "text": "@Gemini小助手 看看引用附近",
                "createTime": "2026-12-07 10:00:04",
                "quotedMessage": {
                    "messageId": "quote-target",
                    "conversationId": "cid-nb",
                    "sender": "乙",
                    "text": "被引用讨论点",
                    "createTime": "2026-12-07 10:00:01",
                },
            },
        ]

        async def fake_restore(items, **_scope):
            return [
                {**it, "display_text": "收到啦 [[bqb:熊猫 开心]]"}
                if it["message_id"] == "neighbor-bqb-card"
                else it
                for it in items
            ]

        fetched_ids: list[str] = []

        async def fake_fetch_media(**kwargs):
            q = kwargs["quotes"][0]
            if not q.resources:
                return QuotedMediaAndDocsResult()
            fetched_ids.append(q.message_id)
            return QuotedMediaAndDocsResult(images=[f"bytes-{q.message_id}".encode()])

        incoming = SimpleNamespace(
            message_id="curr-nb",
            sender_nick="丁",
            conversation_id="cid-nb",
            conversation_type="2",
            chatbot_user_id="bot",
            chatbot_corp_id="corp",
            text=SimpleNamespace(content="看看引用附近", extensions={}),
            extensions={},
        )

        with patch(
            "app.dws_context.check_dws_corp_access",
            new_callable=AsyncMock,
            return_value=DwsCorpCheckResult(allowed=True, identity=DwsAuthIdentity(corp_id="corp")),
        ), patch("app.dws_context.run_dws_readonly_json", new_callable=AsyncMock, return_value={"messages": rows}), \
             patch("app.dws_context.restore_card_bodies", side_effect=fake_restore), \
             patch("app.dws_context.fetch_quoted_media_and_docs", side_effect=fake_fetch_media):
            bundle = await fetch_dws_context_bundle(
                conversation_id="cid-nb",
                is_group=True,
                incoming_messages=[incoming],
                current_message_ids=["curr-nb"],
                raw_user_content="看看引用附近",
                history_messages=[],
                dws_only=True,
                quote_before=1,
                quote_after=1,
            )

        assert "neighbor-bqb-card" not in fetched_ids
        assert "neighbor-photo" in fetched_ids
        assert bundle.context_images == [b"bytes-neighbor-photo"]
        assert "[[bqb:熊猫 开心]]" in bundle.quote_prompt_block

        # 场景 2：显式引用一张被恢复的 BQB 卡片也不应下载表情包；而显式引用 AI 生图卡片仍正常回读
        explicit_bqb_rows = [
            {
                "messageId": "quoted-bqb",
                "conversationId": "cid-eq",
                "sender": "Gem",
                "senderId": "bot-1",
                "sendType": "robot",
                "flowStatus": 3,
                "messageType": "interactiveCard",
                "text": "好的\n\n![赞](@lAHPM2ExplicitSticker)\n\nref:cb1-token",
                "createTime": "2026-12-07 10:01:00",
            },
            {
                "messageId": "curr-eq",
                "conversationId": "cid-eq",
                "sender": "甲",
                "text": "解释下这条",
                "createTime": "2026-12-07 10:01:01",
                "quotedMessage": {
                    "messageId": "quoted-bqb",
                    "conversationId": "cid-eq",
                    "sender": "Gem",
                    "text": "好的\n\n![赞](@lAHPM2ExplicitSticker)\n\nref:cb1-token",
                    "createTime": "2026-12-07 10:01:00",
                },
            },
        ]

        async def fake_restore_eq(items, **_scope):
            return [
                {**it, "display_text": "好的 [[bqb:点赞]]"}
                if it["message_id"] == "quoted-bqb"
                else it
                for it in items
            ]

        explicit_quote_resources: list[list[dict]] = []

        async def fake_fetch_eq(**kwargs):
            for q in kwargs["quotes"]:
                explicit_quote_resources.append(list(q.resources))
            return QuotedMediaAndDocsResult()

        with patch(
            "app.dws_context.check_dws_corp_access",
            new_callable=AsyncMock,
            return_value=DwsCorpCheckResult(allowed=True, identity=DwsAuthIdentity(corp_id="corp")),
        ), patch(
            "app.dws_context.run_dws_readonly_json",
            new_callable=AsyncMock,
            return_value={"messages": explicit_bqb_rows},
        ), patch("app.dws_context.restore_card_bodies", side_effect=fake_restore_eq), \
             patch("app.dws_context.fetch_quoted_media_and_docs", side_effect=fake_fetch_eq):
            eq_bundle = await fetch_dws_context_bundle(
                conversation_id="cid-eq",
                is_group=False,
                incoming_messages=[SimpleNamespace(message_id="curr-eq", sender_nick="甲", chatbot_corp_id="corp", text=SimpleNamespace(content="解释下这条", extensions={}), extensions={})],
                current_message_ids=["curr-eq"],
                raw_user_content="解释下这条",
                history_messages=[],
                dws_only=True,
            )

        assert eq_bundle.quotes[0].text == "好的 [[bqb:点赞]]"
        assert eq_bundle.quotes[0].resources == []
        assert explicit_quote_resources == [[]]

        # 对照：引用邻居为未写 card_body 的 AI 生图卡片（restore_card_bodies 原样返回）时，图片资源必须保留并回读
        gen_neighbor_rows = [
            {
                "messageId": "quote-target-gen",
                "conversationId": "cid-nb-gen",
                "sender": "乙",
                "text": "帮我画张图",
                "createTime": "2026-12-07 10:02:01",
            },
            {
                "messageId": "neighbor-gen-card",
                "conversationId": "cid-nb-gen",
                "sender": "Gem",
                "senderId": "bot-1",
                "sendType": "robot",
                "flowStatus": 3,
                "text": "已为你生成图片：\n\n![生成图片1](@lgen-neighbor-img)",
                "createTime": "2026-12-07 10:02:02",
            },
            {
                "messageId": "latest-gen",
                "conversationId": "cid-nb-gen",
                "sender": "丙",
                "text": "最新消息",
                "createTime": "2026-12-07 10:02:03",
            },
            {
                "messageId": "curr-nb-gen",
                "conversationId": "cid-nb-gen",
                "sender": "丁",
                "text": "再改一下",
                "createTime": "2026-12-07 10:02:04",
                "quotedMessage": {
                    "messageId": "quote-target-gen",
                    "conversationId": "cid-nb-gen",
                    "sender": "乙",
                    "text": "帮我画张图",
                    "createTime": "2026-12-07 10:02:01",
                },
            },
        ]
        gen_nb_fetched: list[str] = []

        async def fake_fetch_gen_nb(**kwargs):
            q = kwargs["quotes"][0]
            if not q.resources:
                return QuotedMediaAndDocsResult()
            gen_nb_fetched.append(q.message_id)
            return QuotedMediaAndDocsResult(images=[b"gen-neighbor-bytes"])

        with patch(
            "app.dws_context.check_dws_corp_access",
            new_callable=AsyncMock,
            return_value=DwsCorpCheckResult(allowed=True, identity=DwsAuthIdentity(corp_id="corp")),
        ), patch(
            "app.dws_context.run_dws_readonly_json",
            new_callable=AsyncMock,
            return_value={"messages": gen_neighbor_rows},
        ), patch("app.dws_context.restore_card_bodies", side_effect=lambda items, **_s: list(items)), \
             patch("app.dws_context.fetch_quoted_media_and_docs", side_effect=fake_fetch_gen_nb):
            gen_nb_bundle = await fetch_dws_context_bundle(
                conversation_id="cid-nb-gen",
                is_group=False,
                incoming_messages=[
                    SimpleNamespace(
                        message_id="curr-nb-gen",
                        sender_nick="丁",
                        chatbot_corp_id="corp",
                        text=SimpleNamespace(content="再改一下", extensions={}),
                        extensions={},
                    )
                ],
                current_message_ids=["curr-nb-gen"],
                raw_user_content="再改一下",
                history_messages=[],
                dws_only=True,
                quote_before=1,
                quote_after=1,
            )

        assert gen_nb_fetched == ["neighbor-gen-card"]
        assert gen_nb_bundle.context_images == [b"gen-neighbor-bytes"]

        # 场景 3：同一张 BQB 卡片同时处于可见历史窗口和引用邻居列表中；
        # 即使二次 restore_card_bodies 遭遇瞬态失败，也必须复用已恢复并剪枝的可见历史副本，不重下表情包也不挤占真实图片预算
        monkeypatch.setattr("app.dws_context.cfg.MAX_HISTORY_LENGTH", 5)
        monkeypatch.setattr("app.dws_context.cfg.DWS_MAX_QUOTE_IMAGES", 1)
        shared_rows = [
            {
                "messageId": "shared-photo",
                "conversationId": "cid-shared",
                "sender": "甲",
                "messageType": "picture",
                "text": "[图片]",
                "createTime": "2026-12-07 10:03:00",
                "resources": [
                    {"resourceId": "@lshared-photo", "resourceIdType": "mediaId", "resourceType": "image"}
                ],
            },
            {
                "messageId": "shared-quote-target",
                "conversationId": "cid-shared",
                "sender": "乙",
                "text": "讨论原点",
                "createTime": "2026-12-07 10:03:01",
            },
            {
                "messageId": "shared-bqb-card",
                "conversationId": "cid-shared",
                "sender": "Gem",
                "senderId": "bot-1",
                "sendType": "robot",
                "flowStatus": 3,
                "text": "太稳了\n\n![稳](@lAHPM2SharedSticker)\n\nref:cb1-token",
                "createTime": "2026-12-07 10:03:02",
            },
            {
                "messageId": "curr-shared",
                "conversationId": "cid-shared",
                "sender": "丙",
                "text": "接着说",
                "createTime": "2026-12-07 10:03:03",
                "quotedMessage": {
                    "messageId": "shared-quote-target",
                    "conversationId": "cid-shared",
                    "sender": "乙",
                    "text": "讨论原点",
                    "createTime": "2026-12-07 10:03:01",
                },
            },
        ]
        restore_calls: list[list[str]] = []
        bqb_card_seen_count = 0

        async def fake_restore_flaky_second(items, **_scope):
            nonlocal bqb_card_seen_count
            ids = [it["message_id"] for it in items]
            restore_calls.append(ids)
            if "shared-bqb-card" in ids:
                bqb_card_seen_count += 1
                if bqb_card_seen_count == 1:
                    return [
                        {**it, "display_text": "太稳了 [[bqb:熊猫 稳]]"}
                        if it["message_id"] == "shared-bqb-card"
                        else it
                        for it in items
                    ]
            # 若同一卡片被二次请求则模拟 Redis 瞬态超时原样返回
            return list(items)

        shared_fetched: list[str] = []

        async def fake_fetch_shared(**kwargs):
            q = kwargs["quotes"][0]
            if not q.resources:
                return QuotedMediaAndDocsResult()
            shared_fetched.append(q.message_id)
            return QuotedMediaAndDocsResult(images=[f"bytes-{q.message_id}".encode()])

        with patch(
            "app.dws_context.check_dws_corp_access",
            new_callable=AsyncMock,
            return_value=DwsCorpCheckResult(allowed=True, identity=DwsAuthIdentity(corp_id="corp")),
        ), patch(
            "app.dws_context.run_dws_readonly_json",
            new_callable=AsyncMock,
            return_value={"messages": shared_rows},
        ), patch("app.dws_context.restore_card_bodies", side_effect=fake_restore_flaky_second), \
             patch("app.dws_context.fetch_quoted_media_and_docs", side_effect=fake_fetch_shared):
            shared_bundle = await fetch_dws_context_bundle(
                conversation_id="cid-shared",
                is_group=False,
                incoming_messages=[
                    SimpleNamespace(
                        message_id="curr-shared",
                        sender_nick="丙",
                        chatbot_corp_id="corp",
                        text=SimpleNamespace(content="接着说", extensions={}),
                        extensions={},
                    )
                ],
                current_message_ids=["curr-shared"],
                raw_user_content="接着说",
                history_messages=[],
                dws_only=True,
                quote_before=1,
                quote_after=1,
            )

        assert shared_fetched == ["shared-photo"]
        assert shared_bundle.context_images == [b"bytes-shared-photo"]
        assert "[[bqb:熊猫 稳]]" in shared_bundle.quote_prompt_block
        # 已在可见历史中恢复的 shared-bqb-card 不应在引用邻居分支重复触发 restore_card_bodies
        assert bqb_card_seen_count == 1
        assert sum("shared-bqb-card" in call_ids for call_ids in restore_calls) == 1

    def test_strip_self_bot_mentions_handles_all_edge_cases(self):
        from app.dws_context import restore_at_mentions_from_dws_text, strip_self_bot_mentions

        # 普通群聊前缀 & 保留 @人类同事 / @其他机器人
        assert strip_self_bot_mentions("@Gemini小助手 帮我看下日志", bot_id="gemini") == "帮我看下日志"
        assert (
            strip_self_bot_mentions("@Gemini小助手 通知 @曾健华(我司曾工) 和 @小克 一起看", bot_id="gemini")
            == "通知 @曾健华(我司曾工) 和 @小克 一起看"
        )
        # 跨 bot 精确识别：不因默认 BOT_ID=gemini 而误剥 @Gem
        assert (
            strip_self_bot_mentions("@小克 看看 @Gem 和 @GPT小助手 的结论", bot_id="anthropic")
            == "看看 @Gem 和 @GPT小助手 的结论"
        )
        assert (
            strip_self_bot_mentions("@GPT小助手 看看 @小克 和 @Gem 的结论", bot_id="openai")
            == "看看 @小克 和 @Gem 的结论"
        )
        # 多行正文保留代码缩进
        multiline = "@Gemini小助手 帮我看下：\n    def foo():\n        return 1"
        assert (
            strip_self_bot_mentions(multiline, bot_id="gemini")
            == "帮我看下：\n    def foo():\n        return 1"
        )
        # 连续自提及 / 行尾自提及 / 邮箱不误伤
        assert strip_self_bot_mentions("@Gemini小助手   @Gem 看看", bot_id="gemini") == "看看"
        assert strip_self_bot_mentions("第一行 @Gemini小助手\n第二行", bot_id="gemini") == "第一行\n第二行"
        assert strip_self_bot_mentions("发邮件给 ops@gemini.com 处理", bot_id="gemini") == "发邮件给 ops@gemini.com 处理"
        # 紧贴中英文标点、成对括号与句中 @当前机器人：精确剥离且绝不吞掉正文或外层括号
        assert strip_self_bot_mentions("@Gemini小助手，请看下", bot_id="gemini") == "，请看下"
        assert (
            strip_self_bot_mentions("请帮我看下 @Gemini小助手，这个报错怎么修", bot_id="gemini")
            == "请帮我看下，这个报错怎么修"
        )
        assert (
            strip_self_bot_mentions("@Gemini小助手，帮我看下 @曾健华(我司曾工) 的PR", bot_id="gemini")
            == "，帮我看下 @曾健华(我司曾工) 的PR"
        )
        assert strip_self_bot_mentions("@Gemini小助手：请看下", bot_id="gemini") == "：请看下"
        assert strip_self_bot_mentions("@Gemini小助手, hello", bot_id="gemini") == ", hello"
        assert strip_self_bot_mentions("ask @Gemini小助手, hello", bot_id="gemini") == "ask, hello"
        assert strip_self_bot_mentions("@Gem，帮我看下", bot_id="gemini") == "，帮我看下"
        assert strip_self_bot_mentions("@小克，帮我看下", bot_id="anthropic") == "，帮我看下"
        assert strip_self_bot_mentions("@Claude，帮我看下", bot_id="anthropic") == "，帮我看下"
        assert strip_self_bot_mentions("问下 @Claude，这个问题怎么解", bot_id="anthropic") == "问下，这个问题怎么解"
        assert strip_self_bot_mentions("问下 @GPT小助手，帮我看下日志", bot_id="openai") == "问下，帮我看下日志"
        assert strip_self_bot_mentions("@小G，帮我看下", bot_id="openai") == "，帮我看下"
        assert strip_self_bot_mentions("请看 @Gemini小助手。然后告诉我", bot_id="gemini") == "请看。然后告诉我"
        assert strip_self_bot_mentions("（问下 @Gemini小助手）帮我看下", bot_id="gemini") == "（问下）帮我看下"
        assert strip_self_bot_mentions("(问下 @Gemini小助手) 帮我看下", bot_id="gemini") == "(问下) 帮我看下"
        assert strip_self_bot_mentions("@Gem(测试) 帮我看下", bot_id="gemini") == "帮我看下"
        assert strip_self_bot_mentions("(@Gemini小助手(测试))帮我看下", bot_id="gemini") == "()帮我看下"
        # 不误伤正文包含模型关键词的 @人类同事 提及
        assert strip_self_bot_mentions("问下 @张三帮我看下claude怎么用", bot_id="anthropic") == "问下 @张三帮我看下claude怎么用"
        assert strip_self_bot_mentions("问下 @李四用gpt写的", bot_id="openai") == "问下 @李四用gpt写的"
        assert strip_self_bot_mentions("问下 @王五聊claw", bot_id="openclaw") == "问下 @王五聊claw"
        # 支持含空格的显式 BOT_NAME，且检查右边界防截断更长昵称
        assert strip_self_bot_mentions("@Gemini Bot 帮我看下", bot_id="gemini", bot_name="Gemini Bot") == "帮我看下"
        assert strip_self_bot_mentions("@我的 助手 帮我看下", bot_id="gemini", bot_name="我的 助手") == "帮我看下"
        assert (
            strip_self_bot_mentions("@我的 助手长 帮我看下", bot_id="gemini", bot_name="我的 助手")
            == "@我的 助手长 帮我看下"
        )
        # 句中 @当前机器人 经 Stream 挖除后留下的双空格/标点前空格在 Turn 1 同步规范化，与 Turn 2 一致
        assert (
            restore_at_mentions_from_dws_text("帮我看下  这个问题", "帮我看下 @Gemini小助手 这个问题", bot_id="gemini")
            == "帮我看下 这个问题"
        )
        assert (
            restore_at_mentions_from_dws_text(
                "请帮我看下 ，这个报错怎么修",
                "请帮我看下 @Gemini小助手，这个报错怎么修",
                bot_id="gemini",
            )
            == "请帮我看下，这个报错怎么修"
        )
        # dws 或部分客户端发送消息时 Stream 文本保留 @当前机器人，需同步剥离以与下轮 dws 历史逐字节一致
        assert (
            restore_at_mentions_from_dws_text("@Gemini小助手 你好", "@Gemini小助手 你好", bot_id="gemini")
            == "你好"
        )
        # 纯 @机器人 防空保留原文；restore_at_mentions_from_dws_text 不应被防空回退干扰
        assert strip_self_bot_mentions("@Gemini小助手", bot_id="gemini", preserve_if_empty=True) == "@Gemini小助手"
        assert strip_self_bot_mentions("@Gemini小助手", bot_id="gemini", preserve_if_empty=False) == ""
        assert (
            restore_at_mentions_from_dws_text(
                "用户本轮只 @ 了你，没有附加文字。",
                "@Gemini小助手",
                bot_id="gemini",
            )
            == "用户本轮只 @ 了你，没有附加文字。"
        )

    @pytest.mark.asyncio
    async def test_group_dws_only_self_mention_is_byte_identical_across_turns_and_preserves_edges(
        self, monkeypatch
    ):
        from app.ai.history_format import format_history_with_meta
        from app.dws_context import (
            DwsAuthIdentity,
            DwsCorpCheckResult,
            fetch_dws_context_bundle,
            reset_dws_RuntimeState_for_tests,
        )

        reset_dws_RuntimeState_for_tests()
        monkeypatch.setattr("app.dws_context.cfg.BOT_ID", "gemini")
        monkeypatch.setattr("app.dws_context.cfg.BOT_NAME", "")
        monkeypatch.setattr("app.dws_context.cfg.MAX_HISTORY_LENGTH", 20)

        base_history = [
            {
                "messageId": "h-other-bot",
                "conversationId": "cid-g",
                "sender": "甲",
                "text": "@小克 帮我写个脚本",
                "createTime": "2026-12-07 10:00:01",
            },
            {
                "messageId": "h-pure-at",
                "conversationId": "cid-g",
                "sender": "甲",
                "text": "@Gemini小助手",
                "createTime": "2026-12-07 10:00:02",
            },
            {
                "messageId": "h-fwd",
                "conversationId": "cid-g",
                "sender": "甲",
                "text": "@Gemini小助手 看下记录",
                "createTime": "2026-12-07 10:00:03",
                "forwardMessages": [
                    {
                        "messageId": "sub-1",
                        "sender": "乙",
                        "text": "@Gemini小助手 原转发内部发言",
                        "createTime": "2026-12-07 09:50:00",
                    }
                ],
            },
        ]

        # Turn 1A：普通群聊 @当前机器人
        t1_simple = {
            "messageId": "t1-simple",
            "conversationId": "cid-g",
            "sender": "我司曾工",
            "text": "@Gemini小助手 分析下这个慢查询",
            "createTime": "2026-12-07 10:00:10",
        }
        # Turn 1B：含 @人类同事 + @其他机器人 + @当前机器人
        t1_multi = {
            "messageId": "t1-multi",
            "conversationId": "cid-g",
            "sender": "我司曾工",
            "text": "@Gemini小助手 通知 @曾健华(我司曾工) 并让 @小克 复核",
            "createTime": "2026-12-07 10:00:20",
        }
        # Turn 1C：句中 @当前机器人（Stream 剥离后留下双空格）
        t1_mid = {
            "messageId": "t1-mid",
            "conversationId": "cid-g",
            "sender": "我司曾工",
            "text": "帮我看下 @Gemini小助手 这个问题",
            "createTime": "2026-12-07 10:00:22",
        }
        # Turn 1D：紧贴中文逗号的 @当前机器人
        t1_punct = {
            "messageId": "t1-punct",
            "conversationId": "cid-g",
            "sender": "我司曾工",
            "text": "请帮我看下 @Gemini小助手，这个报错怎么修",
            "createTime": "2026-12-07 10:00:23",
        }
        t1_reply = {
            "messageId": "t1-reply",
            "conversationId": "cid-g",
            "sender": "Gem",
            "senderId": "bot-gem-id",
            "sendType": "robot",
            "flowStatus": 3,
            "messageType": "interactiveCard",
            "text": "好的，已经整理完毕。",
            "createTime": "2026-12-07 10:00:25",
        }
        t2_curr = {
            "messageId": "t2-curr",
            "conversationId": "cid-g",
            "sender": "我司曾工",
            "text": "@Gemini小助手 第二点再展开讲讲",
            "createTime": "2026-12-07 10:00:40",
        }

        async def run_fetch(rows, *, incoming, current_id, raw_content, is_group=True):
            async def fake_query(args, **_kwargs):
                if args[:2] == ["chat", "+chat-members-list"]:
                    return {"complete": True, "users": []}
                return {"messages": rows}

            with patch(
                "app.dws_context.check_dws_corp_access",
                new_callable=AsyncMock,
                return_value=DwsCorpCheckResult(allowed=True, identity=DwsAuthIdentity(corp_id="corp")),
            ), patch(
                "app.dws_context.resolve_card_sender_id",
                new_callable=AsyncMock,
                return_value="bot-gem-id",
            ), patch("app.dws_context.run_dws_readonly_json", side_effect=fake_query), \
                 patch("app.dws_context.restore_card_bodies", side_effect=lambda items, **_s: list(items)):
                return await fetch_dws_context_bundle(
                    conversation_id="cid-g",
                    is_group=is_group,
                    incoming_messages=[incoming],
                    current_message_ids=[current_id],
                    raw_user_content=raw_content,
                    history_messages=[],
                    dws_only=True,
                )

        # Turn 1A 发送给模型的 user 消息
        inc1a = SimpleNamespace(
            message_id="t1-simple",
            sender_nick="曾工",
            conversation_type="2",
            chatbot_user_id="bot-stream",
            chatbot_corp_id="corp",
            at_users=[SimpleNamespace(dingtalk_id="bot-stream")],
            text=SimpleNamespace(content="分析下这个慢查询", extensions={}),
            extensions={},
        )
        b1a = await run_fetch([*base_history, t1_simple], incoming=inc1a, current_id="t1-simple", raw_content="分析下这个慢查询")
        turn1a_wire_user = f"[{b1a.current_message_timestamp}] {b1a.current_message_sender}: {b1a.restored_user_content or '分析下这个慢查询'}"

        # Turn 1B 发送给模型的 user 消息（带 @他人 与 @其他机器人，经 restored_user_content 还原）
        inc1b = SimpleNamespace(
            message_id="t1-multi",
            sender_nick="曾工",
            conversation_type="2",
            chatbot_user_id="bot-stream",
            chatbot_corp_id="corp",
            at_users=[SimpleNamespace(dingtalk_id="bot-stream"), SimpleNamespace(dingtalk_id="u-zeng")],
            text=SimpleNamespace(content="通知  并让  复核", extensions={}),
            extensions={},
        )
        b1b = await run_fetch([*base_history, t1_simple, t1_multi], incoming=inc1b, current_id="t1-multi", raw_content="通知  并让  复核")
        turn1b_wire_user = f"[{b1b.current_message_timestamp}] {b1b.current_message_sender}: {b1b.restored_user_content or '通知  并让  复核'}"

        inc1c = SimpleNamespace(
            message_id="t1-mid",
            sender_nick="曾工",
            conversation_type="2",
            chatbot_user_id="bot-stream",
            chatbot_corp_id="corp",
            at_users=[SimpleNamespace(dingtalk_id="bot-stream")],
            text=SimpleNamespace(content="帮我看下  这个问题", extensions={}),
            extensions={},
        )
        b1c = await run_fetch([*base_history, t1_simple, t1_multi, t1_mid], incoming=inc1c, current_id="t1-mid", raw_content="帮我看下  这个问题")
        turn1c_wire_user = f"[{b1c.current_message_timestamp}] {b1c.current_message_sender}: {b1c.restored_user_content or '帮我看下  这个问题'}"

        inc1d = SimpleNamespace(
            message_id="t1-punct",
            sender_nick="曾工",
            conversation_type="2",
            chatbot_user_id="bot-stream",
            chatbot_corp_id="corp",
            at_users=[SimpleNamespace(dingtalk_id="bot-stream")],
            text=SimpleNamespace(content="请帮我看下 ，这个报错怎么修", extensions={}),
            extensions={},
        )
        b1d = await run_fetch([*base_history, t1_simple, t1_multi, t1_mid, t1_punct], incoming=inc1d, current_id="t1-punct", raw_content="请帮我看下 ，这个报错怎么修")
        turn1d_wire_user = f"[{b1d.current_message_timestamp}] {b1d.current_message_sender}: {b1d.restored_user_content or '请帮我看下 ，这个报错怎么修'}"

        # Turn 2：t1-simple / t1-multi / t1-mid / t1-punct 进入 dws_only=True 历史
        inc2 = SimpleNamespace(
            message_id="t2-curr",
            sender_nick="曾工",
            conversation_type="2",
            chatbot_user_id="bot-stream",
            chatbot_corp_id="corp",
            at_users=[SimpleNamespace(dingtalk_id="bot-stream")],
            text=SimpleNamespace(content="第二点再展开讲讲", extensions={}),
            extensions={},
        )
        b2 = await run_fetch(
            [*base_history, t1_simple, t1_multi, t1_mid, t1_punct, t1_reply, t2_curr],
            incoming=inc2,
            current_id="t2-curr",
            raw_content="第二点再展开讲讲",
        )
        formatted_t2 = format_history_with_meta(b2.merged_history, "gemini")
        by_id_raw = {m["message_id"]: m["content"] for m in b2.merged_history}
        by_id_wire = {m["message_id"]: f["content"] for m, f in zip(b2.merged_history, formatted_t2)}

        # 核心断言：Turn 1 与 Turn 2 逐字节完全一致！
        assert by_id_wire["t1-simple"] == turn1a_wire_user
        assert by_id_wire["t1-multi"] == turn1b_wire_user
        assert by_id_wire["t1-mid"] == turn1c_wire_user
        assert by_id_wire["t1-punct"] == turn1d_wire_user
        assert by_id_raw["t1-mid"] == "帮我看下 这个问题"
        assert by_id_raw["t1-punct"] == "请帮我看下，这个报错怎么修"
        assert "@Gemini小助手" not in by_id_wire["t1-simple"]
        assert "@Gemini小助手" not in by_id_wire["t1-multi"]
        assert "@曾健华(我司曾工)" in by_id_wire["t1-multi"]
        assert "@小克" in by_id_wire["t1-multi"]

        # 边界保护断言：保留 @其他机器人、纯 @机器人防空、has_forwarded 原文
        assert by_id_raw["h-other-bot"] == "@小克 帮我写个脚本"
        assert by_id_raw["h-pure-at"] == "@Gemini小助手"
        assert "@Gemini小助手 看下记录" in by_id_raw["h-fwd"]
        assert "@Gemini小助手 原转发内部发言" in by_id_raw["h-fwd"]

        # 单聊（is_group=False）不剥离手打 @Gemini小助手，与单聊 Stream 原文保持一致
        dm_bundle = await run_fetch(
            [t1_simple, t2_curr],
            incoming=inc2,
            current_id="t2-curr",
            raw_content="@Gemini小助手 第二点再展开讲讲",
            is_group=False,
        )
        assert dm_bundle.merged_history[0]["content"] == "@Gemini小助手 分析下这个慢查询"

    def test_history_cache_anchor_ttl_defaults_by_backend_and_respects_env_override(self, tmp_path):
        from app.config import resolve_default_history_cache_anchor_ttl_seconds

        # 1. 纯函数覆盖全部后端与模型家族组合
        assert resolve_default_history_cache_anchor_ttl_seconds("gemini", models=("gemini-4-carbon", "gemini-4-neon", "gemini-4-hydrogen")) == 1800
        assert resolve_default_history_cache_anchor_ttl_seconds("openai", models=("gpt-6.1-terra", "gpt-6-luna", "gpt-6-luna")) == 1800
        assert resolve_default_history_cache_anchor_ttl_seconds("openai", models=("claude-opus-4-6-thinking", "claude-sonnet-4-6", "claude-sonnet-4-6")) == 300
        assert resolve_default_history_cache_anchor_ttl_seconds("openai", models=("gemini-claude-sonnet-4-6", "", "")) == 300
        assert resolve_default_history_cache_anchor_ttl_seconds("openai", models=("", "anthropic/claude-sonnet-4-6", "")) == 300
        assert resolve_default_history_cache_anchor_ttl_seconds("openrouter", models=("openai/gpt-5", "openai/gpt-5-mini", "")) == 300
        assert resolve_default_history_cache_anchor_ttl_seconds("anthropic", models=("", "", "")) == 300
        assert resolve_default_history_cache_anchor_ttl_seconds("claude", models=("", "", "")) == 300
        assert resolve_default_history_cache_anchor_ttl_seconds("openai", models=("", "", ""), bot_id="anthropic") == 300

        # 2. 独立干净子进程验证模块顶层初始化（避免 cwd 下 .env 干扰，也不污染当前 pytest 进程）
        repo_root = str(Path(__file__).resolve().parent.parent)

        def eval_ttl(extra_env: dict[str, str]) -> int:
            env = {
                k: v
                for k, v in os.environ.items()
                if k
                not in {
                    "AI_BACKEND",
                    "BOT_ID",
                    "MODEL_ROUTER",
                    "MODEL_LITE",
                    "MODEL_FAST",
                    "MODEL_PRO",
                    "HISTORY_CACHE_ANCHOR_TTL_SECONDS",
                }
            }
            env["PYTHONPATH"] = repo_root
            env.setdefault("GEMINI_API_KEY", "test-dummy")
            env.setdefault("OPENROUTER_API_KEY", "test-dummy")
            env.update(extra_env)
            proc = subprocess.run(
                [sys.executable, "-c", "import app.config as c; print(c.HISTORY_CACHE_ANCHOR_TTL_SECONDS)"],
                cwd=str(tmp_path),
                env=env,
                capture_output=True,
                text=True,
                check=True,
                timeout=15,
            )
            return int(proc.stdout.strip().splitlines()[-1])

        assert eval_ttl({"AI_BACKEND": "gemini"}) == 1800
        assert eval_ttl({"AI_BACKEND": "openai", "MODEL_PRO": "gpt-6.1-terra", "MODEL_FAST": "gpt-6-luna", "MODEL_LITE": "gpt-6-luna"}) == 1800
        assert eval_ttl({"AI_BACKEND": "openai", "MODEL_PRO": "claude-opus-4-6-thinking", "MODEL_FAST": "claude-sonnet-4-6"}) == 300
        assert eval_ttl({"AI_BACKEND": "openai", "BOT_ID": "anthropic"}) == 300
        assert eval_ttl({"AI_BACKEND": "openrouter"}) == 300
        # 显式环境变量覆盖优先（含上下方向与最小值 60s 保护）
        assert eval_ttl({"AI_BACKEND": "openai", "MODEL_PRO": "claude-sonnet-4-6", "HISTORY_CACHE_ANCHOR_TTL_SECONDS": "900"}) == 900
        assert eval_ttl({"AI_BACKEND": "gemini", "HISTORY_CACHE_ANCHOR_TTL_SECONDS": "120"}) == 120
        assert eval_ttl({"AI_BACKEND": "gemini", "HISTORY_CACHE_ANCHOR_TTL_SECONDS": "15"}) == 60

    def test_history_anchor_store_is_thread_safe_under_concurrent_rw_and_clear(self):
        from app.ai import prompt_cache

        # 验证使用可重入锁（同线程二次获取不阻塞）
        with prompt_cache._history_anchors_lock:
            assert prompt_cache._history_anchors_lock.acquire(blocking=False) is True
            prompt_cache._history_anchors_lock.release()

        errors: list[BaseException] = []
        items = [{"message_id": f"m{i}", "timestamp": f"2026-12-07 10:00:{i:02d}"} for i in range(25)]

        def worker(tid: int) -> None:
            try:
                for step in range(150):
                    cid = f"conv-{(tid * 37 + step) % 600}"
                    if step % 5 == 0:
                        prompt_cache.clear_history_cache_anchor(f"dingtalk_{cid}", bot_id="gemini")
                    elif step % 3 == 0:
                        prompt_cache.get_anchor_fetch_limit(
                            bot_id="gemini",
                            conversation_id=cid,
                            cutoff_at=None,
                            max_history_length=10,
                            base_limit=10,
                            current_count=1,
                            stride=5,
                            ttl_seconds=300,
                            now=float(step),
                        )
                    else:
                        prompt_cache.apply_history_cache_anchor(
                            items[: 12 + (step % 10)],
                            bot_id="gemini",
                            conversation_id=cid,
                            cutoff_at=None,
                            max_history_length=10,
                            stride=5,
                            ttl_seconds=300,
                            now=float(step),
                        )
            except BaseException as exc:  # pragma: no cover - 仅失败时收集
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(tid,)) for tid in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert errors == []
        assert len(prompt_cache._history_anchors) <= prompt_cache._MAX_ANCHOR_ENTRIES

        # 验证 resolve → 并发 clear_history_cache_anchor → commit 不会复活已被 /clear 或 /resume 清空的陈旧锚点
        prompt_cache.reset_history_cache_anchors()
        stale_decision = prompt_cache.resolve_history_cache_anchor(
            items[:12],
            bot_id="gemini",
            conversation_id="cid-race",
            cutoff_at=None,
            max_history_length=10,
            stride=5,
            ttl_seconds=300,
            now=200.0,
        )
        unrelated_decision = prompt_cache.resolve_history_cache_anchor(
            items[:12],
            bot_id="gemini",
            conversation_id="cid-keep",
            cutoff_at=None,
            max_history_length=10,
            stride=5,
            ttl_seconds=300,
            now=200.0,
        )
        prompt_cache.clear_history_cache_anchor("dingtalk_cid-race", bot_id="gemini")
        prompt_cache.commit_history_cache_anchor(stale_decision)
        prompt_cache.commit_history_cache_anchor(unrelated_decision)
        assert not any(k[1] == "cid-race" for k in prompt_cache._history_anchors)
        assert any(k[1] == "cid-keep" for k in prompt_cache._history_anchors)
        # HistoryWindowAnchor 不可变，防锁外误改
        kept_anchor = next(v for k, v in prompt_cache._history_anchors.items() if k[1] == "cid-keep")
        with pytest.raises(AttributeError):
            kept_anchor.message_id = "mutated"  # type: ignore[misc]

    def test_restore_at_mentions_strips_self_mention_retained_in_stream_text(self):
        """dws/部分客户端发送消息时 Stream 文本可能保留 @机器人名，需与下轮 dws 历史剥离结果逐字节一致。"""
        from app.dws_context import restore_at_mentions_from_dws_text, strip_self_bot_mentions

        stream_text = "@Gemini小助手 [缓存测试 1/3] 请总结代码评审要点。"
        dws_text = "@Gemini小助手  [缓存测试 1/3] 请总结代码评审要点。"
        current_out = restore_at_mentions_from_dws_text(
            stream_text,
            dws_text,
            bot_id="gemini",
            bot_name="Gemini小助手",
        )
        history_out = strip_self_bot_mentions(
            dws_text,
            bot_id="gemini",
            bot_name="Gemini小助手",
        )
        assert current_out == "[缓存测试 1/3] 请总结代码评审要点。"
        assert current_out == history_out
