# -*- coding: utf-8 -*-
"""Prompt Cache 通用基础设施：历史窗口锚定、多轮 cache_control 断点与会话缓存键。

为什么单独抽成纯模块：
1. 钉钉群聊满窗（MAX_HISTORY_LENGTH）后，滑动窗口每轮弹出最早一条消息会使
   100% 历史前缀缓存失效；迟滞锚定（anchor + stride）允许历史在 [base, base+stride]
   内严格只追加，超限时统一 rebase 一次，把前缀失效频率从每轮 1 次降到每 ~20 轮 1 次。
2. Anthropic / OpenRouter 仅靠 system prompt 断点无法缓存多轮对话历史，需要在
   当前 user 消息前的最后一条历史消息上追加 1 个 ephemeral 断点（且总断点数 <= 4）。
3. 钉钉禁用了 previous_response_id（conversation_id=""），但 OpenAI Responses API
   和 sub2api 多账号粘性调度仍需要稳定的 prompt_cache_key / X-Session-Id。
"""
from __future__ import annotations

import hashlib
import re
import threading
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple


_SAFE_CACHE_KEY_RE = re.compile(r"^dtbot-[a-z0-9_-]{8,58}$")
_MAX_ANCHOR_ENTRIES = 512
_DWS_MAX_LIST_LIMIT = 100
_DWS_ANCHOR_SAFE_CEILING = 90
_DWS_NOISE_HEADROOM = 30
_SESSION_KEY_PREFIXES = ("dingtalk_", "wecom_")


@dataclass(frozen=True)
class HistoryWindowAnchor:
    """单个 (bot_id, conversation_id, cutoff_at, max_history_length) 的历史前缀起点。"""

    message_id: str
    timestamp: str
    updated_at: float


@dataclass(frozen=True)
class HistoryAnchorDecision:
    """只读锚定决策；需在所有 fail-closed 校验通过后再提交到进程内状态。"""

    start_idx: int
    anchor_hit: bool
    key: Tuple[str, str, str, int]
    pending_anchor: Optional[HistoryWindowAnchor] = None
    clear_key: bool = False
    clear_generation: int = 0


_history_anchors: Dict[Tuple[str, str, str, int], HistoryWindowAnchor] = {}
_anchor_clear_seq: int = 0
_anchor_clear_floor: int = 0
_anchor_clear_generations: Dict[Tuple[str, str], int] = {}
_anchor_wildcard_clear_generations: Dict[str, int] = {}
_history_anchors_lock = threading.RLock()


def build_cache_session_key(bot_id: str, session_id: str, purpose: str = "chat") -> str:
    """构造稳定、脱敏、满足 OpenAI <=64 字符限制的缓存路由与粘性会话键。"""
    cleaned_session = str(session_id or "").strip()
    if not cleaned_session:
        return ""
    if _SAFE_CACHE_KEY_RE.fullmatch(cleaned_session):
        return cleaned_session
    cleaned_bot = str(bot_id or "default").strip() or "default"
    cleaned_purpose = str(purpose or "chat").strip() or "chat"
    raw = f"{cleaned_bot}:{cleaned_purpose}:{cleaned_session}"
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]
    return f"dtbot-{digest}"


def count_cache_control_breakpoints(messages: Sequence[Mapping[str, Any]]) -> int:
    """统计消息列表中已存在的 cache_control 断点总数。"""
    total = 0
    for msg in messages:
        if not isinstance(msg, Mapping):
            continue
        if isinstance(msg.get("cache_control"), Mapping):
            total += 1
        content = msg.get("content")
        if isinstance(content, list):
            for block in content:
                if isinstance(block, Mapping) and isinstance(block.get("cache_control"), Mapping):
                    total += 1
    return total


def attach_history_cache_breakpoint(
    messages: List[Dict[str, Any]],
    *,
    responses_format: bool = False,
    max_breakpoints: int = 4,
) -> List[Dict[str, Any]]:
    """在当前 user 回合之前的最后一条有效历史消息上添加 ephemeral cache_control 断点。

    不原地修改入参，保留 reasoning_details 等附加字段，且确保总断点数不超过上限（Anthropic 为 4）。
    """
    if not messages or max_breakpoints <= 0:
        return list(messages)
    if count_cache_control_breakpoints(messages) >= max_breakpoints:
        return list(messages)

    last_user_idx: Optional[int] = None
    for idx in range(len(messages) - 1, -1, -1):
        msg = messages[idx]
        if isinstance(msg, Mapping) and msg.get("role") == "user":
            last_user_idx = idx
            break
    if last_user_idx is None or last_user_idx <= 0:
        return list(messages)

    result = list(messages)
    for idx in range(last_user_idx - 1, -1, -1):
        msg = messages[idx]
        if not isinstance(msg, Mapping):
            continue
        role = msg.get("role")
        if role not in ("user", "assistant"):
            continue
        content = msg.get("content")

        if isinstance(content, str):
            if not content.strip():
                continue
            block_type = (
                ("output_text" if role == "assistant" else "input_text")
                if responses_format
                else "text"
            )
            updated_msg = dict(msg)
            updated_msg["content"] = [
                {
                    "type": block_type,
                    "text": content,
                    "cache_control": {"type": "ephemeral"},
                }
            ]
            result[idx] = updated_msg
            return result

        if isinstance(content, list) and content:
            target_block_idx: Optional[int] = None
            allowed_text_types = ("input_text", "output_text") if responses_format else ("text",)
            for b_idx in range(len(content) - 1, -1, -1):
                blk = content[b_idx]
                if not isinstance(blk, Mapping):
                    continue
                btype = blk.get("type")
                if btype in allowed_text_types or (not responses_format and btype in ("input_text", "output_text")):
                    if str(blk.get("text") or "").strip():
                        target_block_idx = b_idx
                        break
                elif responses_format and btype in ("input_image", "image"):
                    # OpenRouter SDK 的 image_url Pydantic 模型会静默丢弃 cache_control，
                    # 故非 Responses 格式仅在非空 text block 上挂断点，确保断点真实到达上游。
                    target_block_idx = b_idx
                    break
            if target_block_idx is None:
                continue
            target_block = content[target_block_idx]
            if isinstance(target_block.get("cache_control"), Mapping):
                return result
            updated_blocks = list(content)
            updated_block = dict(target_block)
            updated_block["cache_control"] = {"type": "ephemeral"}
            updated_blocks[target_block_idx] = updated_block
            updated_msg = dict(msg)
            updated_msg["content"] = updated_blocks
            result[idx] = updated_msg
            return result

    return result


def _anchor_key(
    bot_id: str,
    conversation_id: str,
    cutoff_at: Optional[str],
    max_history_length: int,
) -> Tuple[str, str, str, int]:
    return (
        str(bot_id or "").strip(),
        str(conversation_id or "").strip(),
        str(cutoff_at or "").strip(),
        int(max_history_length),
    )


def _effective_stride(max_history_length: int, stride: int) -> int:
    """将迟滞步长限制在 dws 列表上限安全区间与基础窗口预算之内。"""
    base = max(0, int(max_history_length))
    if base <= 0:
        return 0
    return min(
        max(0, int(stride)),
        base,
        max(0, _DWS_ANCHOR_SAFE_CEILING - base),
    )


def _get_unexpired_anchor(
    key: Tuple[str, str, str, int],
    ttl_seconds: int,
    now: float,
    *,
    prune_expired: bool = False,
) -> Optional[HistoryWindowAnchor]:
    with _history_anchors_lock:
        anchor = _history_anchors.get(key)
        if anchor is None:
            return None
        if ttl_seconds > 0 and (now - anchor.updated_at) > ttl_seconds:
            if prune_expired:
                _history_anchors.pop(key, None)
            return None
        return anchor


def _current_clear_generation(bot_id: str, conversation_id: str) -> int:
    return max(
        _anchor_clear_floor,
        _anchor_clear_generations.get((bot_id, conversation_id), 0),
        _anchor_wildcard_clear_generations.get(conversation_id, 0),
    )


def _record_clear_generation(target_bot: str, conversation_ids: set[str]) -> None:
    global _anchor_clear_seq, _anchor_clear_floor
    _anchor_clear_seq += 1
    seq = _anchor_clear_seq
    if target_bot:
        for cid in conversation_ids:
            _anchor_clear_generations[(target_bot, cid)] = seq
        while len(_anchor_clear_generations) > _MAX_ANCHOR_ENTRIES * 2:
            oldest_k = min(_anchor_clear_generations, key=_anchor_clear_generations.__getitem__)
            oldest_seq = _anchor_clear_generations.pop(oldest_k)
            if oldest_seq > _anchor_clear_floor:
                _anchor_clear_floor = oldest_seq
    else:
        for cid in conversation_ids:
            _anchor_wildcard_clear_generations[cid] = seq
        while len(_anchor_wildcard_clear_generations) > _MAX_ANCHOR_ENTRIES * 2:
            oldest_cid = min(
                _anchor_wildcard_clear_generations,
                key=_anchor_wildcard_clear_generations.__getitem__,
            )
            oldest_seq = _anchor_wildcard_clear_generations.pop(oldest_cid)
            if oldest_seq > _anchor_clear_floor:
                _anchor_clear_floor = oldest_seq


def _evict_oldest_anchor_if_needed() -> None:
    with _history_anchors_lock:
        if len(_history_anchors) < _MAX_ANCHOR_ENTRIES:
            return
        oldest_key = min(_history_anchors, key=lambda k: _history_anchors[k].updated_at)
        _history_anchors.pop(oldest_key, None)


def get_anchor_fetch_limit(
    *,
    bot_id: str,
    conversation_id: str,
    cutoff_at: Optional[str],
    max_history_length: int,
    base_limit: int,
    current_count: int,
    stride: int,
    ttl_seconds: int,
    now: Optional[float] = None,
) -> int:
    """计算 dws 拉取条数：已有有效锚点时预留迟滞窗口与噪声余量，冷启动保持原预算。"""
    min_limit = min(_DWS_MAX_LIST_LIMIT, max(int(base_limit), int(max_history_length) + max(0, int(current_count))))
    eff_stride = _effective_stride(max_history_length, stride)
    if not conversation_id or eff_stride <= 0:
        return min_limit

    ts = time.monotonic() if now is None else now
    key = _anchor_key(bot_id, conversation_id, cutoff_at, max_history_length)
    if _get_unexpired_anchor(key, ttl_seconds, ts) is None:
        return min_limit

    anchored_limit = int(max_history_length) + eff_stride + max(0, int(current_count)) + _DWS_NOISE_HEADROOM
    return min(_DWS_MAX_LIST_LIMIT, max(min_limit, anchored_limit))


def resolve_history_cache_anchor(
    items: Sequence[Mapping[str, Any]],
    *,
    bot_id: str,
    conversation_id: str,
    cutoff_at: Optional[str],
    max_history_length: int,
    stride: int,
    ttl_seconds: int,
    now: Optional[float] = None,
) -> HistoryAnchorDecision:
    """纯只读计算历史窗口起点，不修改进程内状态；调用方应在 fail-closed 门禁通过后提交。"""
    base = max(0, int(max_history_length))
    total = len(items)
    ts = time.monotonic() if now is None else now
    key = _anchor_key(bot_id, conversation_id, cutoff_at, base)

    if base <= 0:
        with _history_anchors_lock:
            clear_gen = _current_clear_generation(key[0], key[1])
        return HistoryAnchorDecision(
            start_idx=total, anchor_hit=False, key=key, clear_generation=clear_gen
        )

    eff_stride = _effective_stride(base, stride)
    with _history_anchors_lock:
        clear_gen = _current_clear_generation(key[0], key[1])
        anchor = (
            _get_unexpired_anchor(key, ttl_seconds, ts, prune_expired=False)
            if (total > 0 and conversation_id and eff_stride > 0)
            else None
        )

    if total == 0:
        return HistoryAnchorDecision(
            start_idx=0, anchor_hit=False, key=key, clear_key=True, clear_generation=clear_gen
        )

    if anchor is not None:
        for idx, item in enumerate(items):
            if str(item.get("message_id") or "") != anchor.message_id:
                continue
            if anchor.timestamp and str(item.get("timestamp") or "") != anchor.timestamp:
                continue
            window_len = total - idx
            if window_len <= base + eff_stride:
                return HistoryAnchorDecision(
                    start_idx=idx,
                    anchor_hit=True,
                    key=key,
                    pending_anchor=HistoryWindowAnchor(
                        message_id=anchor.message_id,
                        timestamp=anchor.timestamp,
                        updated_at=ts,
                    ),
                    clear_generation=clear_gen,
                )
            break

    start_idx = max(0, total - base)
    first_item = items[start_idx]
    first_id = str(first_item.get("message_id") or "").strip()
    pending = (
        HistoryWindowAnchor(
            message_id=first_id,
            timestamp=str(first_item.get("timestamp") or "").strip(),
            updated_at=ts,
        )
        if (conversation_id and first_id)
        else None
    )
    return HistoryAnchorDecision(
        start_idx=start_idx,
        anchor_hit=False,
        key=key,
        pending_anchor=pending,
        clear_key=pending is None and bool(conversation_id),
        clear_generation=clear_gen,
    )


def commit_history_cache_anchor(decision: Optional[HistoryAnchorDecision]) -> None:
    """将已通过安全校验的锚定决策落入进程内状态；若期间触发过失效则放弃陈旧提交。"""
    if decision is None:
        return
    with _history_anchors_lock:
        if decision.clear_generation < _current_clear_generation(decision.key[0], decision.key[1]):
            return
        if decision.clear_key:
            _history_anchors.pop(decision.key, None)
            return
        if decision.pending_anchor is not None:
            if decision.key not in _history_anchors:
                _evict_oldest_anchor_if_needed()
            _history_anchors[decision.key] = decision.pending_anchor


def apply_history_cache_anchor(
    items: Sequence[Mapping[str, Any]],
    *,
    bot_id: str,
    conversation_id: str,
    cutoff_at: Optional[str],
    max_history_length: int,
    stride: int,
    ttl_seconds: int,
    now: Optional[float] = None,
) -> Tuple[int, bool]:
    """为可见历史计算起始下标并立即提交状态，返回 (start_idx, anchor_hit)。

    - 命中未过期锚点且窗口长度 <= max_history_length + effective_stride：
      沿用旧起点，保证历史前缀逐字节稳定。
    - 冷启动 / 锚点过期 / 锚点消息被撤回或滑出窗口 / 超出迟滞上限：
      统一 rebase 到最近 max_history_length 条并记录新锚点。
    """
    with _history_anchors_lock:
        decision = resolve_history_cache_anchor(
            items,
            bot_id=bot_id,
            conversation_id=conversation_id,
            cutoff_at=cutoff_at,
            max_history_length=max_history_length,
            stride=stride,
            ttl_seconds=ttl_seconds,
            now=now,
        )
        commit_history_cache_anchor(decision)
        return decision.start_idx, decision.anchor_hit


def _candidate_conversation_ids(identifier: str) -> set[str]:
    """兼容原始 conversation_id 与带渠道前缀的 session_key（如 dingtalk_<cid>）。"""
    cleaned = str(identifier or "").strip()
    if not cleaned:
        return set()
    candidates = {cleaned}
    for prefix in _SESSION_KEY_PREFIXES:
        if cleaned.startswith(prefix) and len(cleaned) > len(prefix):
            candidates.add(cleaned[len(prefix):])
    return candidates


def clear_history_cache_anchor(conversation_id: str, bot_id: Optional[str] = None) -> int:
    """清除指定会话的历史锚点（用于 /clear、/resume 立即失效旧窗口）。"""
    candidates = _candidate_conversation_ids(conversation_id)
    if not candidates:
        return 0
    if bot_id is None:
        from app import config as cfg
        target_bot = str(getattr(cfg, "BOT_ID", "") or "").strip()
    else:
        target_bot = str(bot_id or "").strip()

    removed = 0
    with _history_anchors_lock:
        _record_clear_generation(target_bot, candidates)
        for key in list(_history_anchors.keys()):
            if key[1] in candidates and (not target_bot or key[0] == target_bot):
                _history_anchors.pop(key, None)
                removed += 1
    return removed


def reset_history_cache_anchors() -> None:
    """清空全部进程内历史锚点（供测试隔离使用）。"""
    global _anchor_clear_seq, _anchor_clear_floor
    with _history_anchors_lock:
        _history_anchors.clear()
        _anchor_clear_generations.clear()
        _anchor_wildcard_clear_generations.clear()
        _anchor_clear_seq = 0
        _anchor_clear_floor = 0
