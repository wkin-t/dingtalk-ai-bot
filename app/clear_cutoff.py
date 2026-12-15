# app/clear_cutoff.py
# -*- coding: utf-8 -*-
"""按 (BOT_ID, session_key) 记录"上下文起始时间戳"。

当用户在群里发 /clear，记录当前北京时间为 cutoff。
该 bot 后续读取 dws 时先排除 timestamp <= cutoff 的消息，
format_history_with_meta 继续执行过滤；其他 agent 不受影响。

不删除钉钉或旧数据库记录，只过滤本 bot 的可见范围。

Schema: data/clear_cutoff/{BOT_ID}__{session_key}.json
  {"cutoff_at": "2026-05-18 14:30:15", "set_by": "stafffx_xxx", "set_by_nick": "张三"}
"""
import os
import json
from datetime import datetime, timezone, timedelta
from typing import Optional, Dict, Any

from app.config import BOT_ID


CUTOFF_DIR = "data/clear_cutoff"
os.makedirs(CUTOFF_DIR, exist_ok=True)

_BEIJING = timezone(timedelta(hours=8))


def _file_path(session_key: str) -> str:
    safe = session_key.replace("/", "_").replace(":", "_")
    return os.path.join(CUTOFF_DIR, f"{BOT_ID}__{safe}.json")


def get_cutoff(session_key: str) -> Optional[str]:
    """返回 cutoff 时间戳字符串（"%Y-%m-%d %H:%M:%S"），无则 None。"""
    path = _file_path(session_key)
    if not os.path.exists(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data.get("cutoff_at")
    except Exception as e:
        print(f"⚠️ [clear_cutoff] 读失败 {path}: {e}")
        return None


def get_cutoff_record(session_key: str) -> Optional[Dict[str, Any]]:
    """返回完整记录（含 set_by 等）"""
    path = _file_path(session_key)
    if not os.path.exists(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def set_cutoff(session_key: str, *, set_by: str, set_by_nick: str) -> str:
    """记录当前北京时间为 cutoff，返回该时间戳字符串。

    Deprecated（旧续接兼容）：仍清理已有 previous_response_id；当前钉钉
    已禁用该续接，清理保留用于旧调用方及历史状态。
    """
    now = datetime.now(_BEIJING).strftime("%Y-%m-%d %H:%M:%S")
    data = {"cutoff_at": now, "set_by": set_by, "set_by_nick": set_by_nick}
    path = _file_path(session_key)
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"⚠️ [clear_cutoff] 写失败 {path}: {e}")

    try:
        from app.responses_state import clear_response_id
        clear_response_id(session_key)
    except Exception as e:
        print(f"⚠️ [clear_cutoff] clear_response_id 失败: {e}")

    try:
        from app.ai.prompt_cache import clear_history_cache_anchor
        clear_history_cache_anchor(session_key, bot_id=BOT_ID)
    except Exception as e:
        print(f"⚠️ [clear_cutoff] clear_history_cache_anchor 失败: {e}")

    return now


def reset_cutoff(session_key: str) -> None:
    """取消 cutoff，恢复当前 bot 在 dws 近期窗口及条数上限内的可见历史。

    Deprecated（旧续接兼容）：仍清除 previous_response_id，避免旧调用方的
    response_id 只记得 cutoff 后的子集，导致遗漏恢复后的历史。
    """
    path = _file_path(session_key)
    if os.path.exists(path):
        try:
            os.remove(path)
        except Exception as e:
            print(f"⚠️ [clear_cutoff] 删失败 {path}: {e}")

    try:
        from app.responses_state import clear_response_id
        clear_response_id(session_key)
    except Exception as e:
        print(f"⚠️ [clear_cutoff] clear_response_id 失败: {e}")

    try:
        from app.ai.prompt_cache import clear_history_cache_anchor
        clear_history_cache_anchor(session_key, bot_id=BOT_ID)
    except Exception as e:
        print(f"⚠️ [clear_cutoff] clear_history_cache_anchor 失败: {e}")
