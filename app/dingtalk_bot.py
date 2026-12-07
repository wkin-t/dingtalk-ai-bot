import asyncio

import time
import base64
import json
import re
import weakref
from dataclasses import dataclass
import dingtalk_stream
from dingtalk_stream import AckMessage
from app.config import (
    DINGTALK_CLIENT_ID,
    DINGTALK_CLIENT_SECRET,
    MAX_HISTORY_LENGTH,
    DEFAULT_MODEL,
    GEMINI_MODEL_LITE,
    GEMINI_MODEL_FAST,
    CARD_TEMPLATE_ID,
    get_model_pricing,
    AVAILABLE_MODELS,
    AI_BACKEND,
    IMAGE_BACKEND,
    ENABLE_IMAGE_TOOLS,
    BOT_ID,
    OPENCLAW_CONTEXT_MESSAGES,
    OPENCLAW_TOOLS_URL,
    OPENCLAW_TOOLS_TOKEN,
    OPENCLAW_ASR_TOOL_NAME,
    OPENCLAW_FILE_TOOL_NAME,
    OPENCLAW_VISION_TOOL_NAME,
    OPENCLAW_GATEWAY_TRANSPORT,
    DINGTALK_TYPING_ENABLED,
    DINGTALK_TYPING_INTERVAL_MS,
    DINGTALK_TYPING_FRAMES_RAW,
    DINGTALK_REFERENCE_AUTO_ENABLED,
    DINGTALK_IMAGE_MSG_KEY,
    DINGTALK_IMAGE_MSG_PARAM_TEMPLATE,
    STREAM_UPDATE_THROTTLE,
    ENABLE_BQB,
    DWS_EXPECTED_CORP_ID,
)
from app.bqb import (
    strip_bqb_tags_for_streaming,
    resolve_bqb_tags,
    schedule_bqb_index_warmup,
)
from app.dws_context import DwsContextBundle, fetch_dws_context_bundle, check_dws_corp_access
from app.memory import get_session_key
from app.ai.handler import TEMPERATURE_MAP
from app.ai.router import should_force_search
from app.ai.sampling_clamp import clamp_temperature
from app.dingtalk_card import DingTalkCardHelper
from app.card_body import prepare_card_body, confirm_card_body
from app.gemini_client import (
    analyze_complexity_with_model as _analyze_with_gemini,
    call_gemini_sync,
    safe_error_summary,
    safe_display_text,
    safe_model_name,
)
from app.image_gen import generate_image, edit_image
from app.openclaw_tools_client import invoke_tool, build_asr_arguments, build_file_arguments, build_vision_arguments
from app.reference import maybe_inject_reference
from app.dws_members import members_prompt, resolve_mentions
from app.dingtalk_reactions import ProcessingReactionScope, collect_processing_message_ids

# 尝试导入使用统计模块
try:
    from app.database import usage_stats, UsageStats
    USE_STATS = True
except Exception as e:
    USE_STATS = False
    print(f"⚠️ 使用统计模块不可用: {e}")

# --- 全局变量定义 ---
message_buffer = {}

_IMAGE_ERROR_SAFE_PREFIXES = (
    "图片生成被安全过滤器拒绝",
    "无法生成图片",
    "生图 API 未返回任何图片",
    "改图 API 未返回任何图片",
    "图片生成返回数量不足",
    "图片文件过大",
    "图片像素过大",
    "图片格式",
    "钉钉媒体上传未返回有效 media_id",
    "图片内容为空",
)

IMAGE_CANCEL_FINALIZE_TIMEOUT_SECONDS = 1.0


def _safe_image_error(error: BaseException) -> str:
    """图片分支只保留稳定业务摘要，避免把上游响应或凭据写入卡片/日志。"""
    message = str(error)
    for prefix in _IMAGE_ERROR_SAFE_PREFIXES:
        if message.startswith(prefix):
            return prefix
    return safe_error_summary(error, "provider")


async def _finalize_cancelled_image(card_helper, out_track_id: str, content: str) -> None:
    """在有限预算内尽力结束图片卡片，并保留原始取消异常。"""
    try:
        await asyncio.wait_for(
            card_helper.stream_update(
                out_track_id,
                content,
                is_finalize=True,
                is_full=True,
            ),
            timeout=IMAGE_CANCEL_FINALIZE_TIMEOUT_SECONDS,
        )
    except asyncio.CancelledError:
        raise
    except asyncio.TimeoutError:
        print("⚠️ [图片] 取消收尾超时")
    except Exception as error:
        print(f"⚠️ [图片] 取消收尾失败（{type(error).__name__}）")


@dataclass
class BufferedTurnContext:
    incoming_messages: list
    current_message_ids: list
    at_user_ids: list
    group_info: dict | None

# 等待者和持有者保留强引用，空闲会话的锁可自动释放，避免群聊锁永久积累。
session_locks = weakref.WeakValueDictionary()
processing_sessions = set()  # 正在处理的会话集合
group_info_cache = {}  # 群信息缓存 (conversation_id -> {"name": str, "timestamp": float})

# 消息去重缓存 (message_id -> timestamp)
# 使用 dict 存储最近处理过的消息 ID，定期清理过期条目
processed_messages = {}
MESSAGE_ID_CACHE_SIZE = 1000  # 最多缓存 1000 条
MESSAGE_ID_TTL = 300  # 消息 ID 缓存 5 分钟


def _extract_image_gen_json_block(text: str) -> tuple[str, dict | None]:
    """
    Deprecated：旧 OpenClaw 生图 JSON 协议，仅保留旧后端兼容。

    Expected marker: "【生图结果JSON】"
    Supported formats:
    - 【生图结果JSON】```json { ... } ```
    - 【生图结果JSON】{ ... }

    Returns:
    - cleaned_text: original text with the JSON block removed (trimmed)
    - payload: parsed JSON dict or None
    """
    marker = "【生图结果JSON】"
    if marker not in (text or ""):
        return (text or "").strip(), None

    src = text or ""
    start = src.find(marker)
    if start < 0:
        return src.strip(), None

    tail = src[start + len(marker):]

    # Prefer fenced ```json blocks
    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", tail, flags=re.IGNORECASE | re.DOTALL)
    json_str = None
    end_in_tail = None
    if m:
        json_str = m.group(1)
        end_in_tail = m.end()
    else:
        # Fallback: parse from first '{' to matching '}' using brace counting.
        i = tail.find("{")
        if i >= 0:
            depth = 0
            in_str = False
            esc = False
            for j in range(i, len(tail)):
                ch = tail[j]
                if in_str:
                    if esc:
                        esc = False
                    elif ch == "\\":
                        esc = True
                    elif ch == "\"":
                        in_str = False
                    continue
                if ch == "\"":
                    in_str = True
                    continue
                if ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0:
                        json_str = tail[i : j + 1]
                        end_in_tail = j + 1
                        break

    if not json_str or end_in_tail is None:
        return src.strip(), None

    payload = None
    try:
        payload = json.loads(json_str)
    except Exception:
        payload = None

    # Remove marker + parsed block segment
    remove_end = start + len(marker) + end_in_tail
    cleaned = (src[:start] + src[remove_end:]).strip()
    return cleaned, payload if isinstance(payload, dict) else None


def _resolve_temperature(temp_label) -> float:
    temperature = TEMPERATURE_MAP.get(str(temp_label), 0.7)
    return clamp_temperature(temperature, AI_BACKEND)

def _soul_filename(conversation_id: str) -> str:
    """将 conversation_id 转为安全的文件名，含 BOT_ID 前缀区分不同机器人"""
    safe_cid = conversation_id.replace("/", "_").replace("\\", "_").replace(":", "_")
    safe_bot = BOT_ID.replace("/", "_").replace("\\", "_").replace(":", "_")
    return f"{safe_bot}__{safe_cid}"


def _load_soul(conversation_id: str) -> str:
    """
    加载群级 Soul 配置
    优先读取 data/souls/{conversation_id}.md，不存在则读取 default.md
    """
    import os
    soul_dir = os.path.join(os.path.dirname(os.path.dirname(__file__)), "data", "souls")
    soul_file = os.path.join(soul_dir, f"{_soul_filename(conversation_id)}.md")
    default_file = os.path.join(soul_dir, "default.md")

    target = soul_file if os.path.isfile(soul_file) else (default_file if os.path.isfile(default_file) else None)
    if not target:
        return ""

    try:
        with open(target, "r", encoding="utf-8") as f:
            content = f.read().strip()
        if content:
            print(f"🎭 [Soul] 加载: {os.path.basename(target)}")
        return content
    except Exception as e:
        print(f"⚠️ [Soul] 读取失败: {safe_error_summary(e, 'soul')}")
        return ""





def _shorten_model_name(model: str) -> str:
    """归一化模型名用于 UI 显示：去掉 provider 前缀、版本后缀、Gemini 系列前缀"""
    if not isinstance(model, str) or not model:
        return "unknown"
    if "/" in model:
        model = model.split("/")[-1]
    model = re.sub(r'[@:].*$', '', model)
    return model.replace("gemini-", "").replace("-preview", "")


def _build_model_status(usage_info: dict | None, target_model: str) -> str:
    """构建模型状态栏；fallback 时先显示实际模型，再显示主模型错误。"""
    usage_info = usage_info if isinstance(usage_info, dict) else {}
    if not usage_info.get("fallback"):
        actual_model = _shorten_model_name(usage_info.get("model") or target_model)
        actual_display = safe_display_text(actual_model, 160)
        return f"🤖 {actual_display}"

    actual_model = safe_model_name(usage_info.get("model") or target_model)
    actual_display = safe_display_text(actual_model, 160)
    requested_model = safe_model_name(usage_info.get("requested_model") or target_model)
    requested_display = safe_display_text(requested_model, 160)
    fallback_error = "circuit open" if usage_info.get("circuit_open") else (
        usage_info.get("fallback_error") or "circuit open"
    )
    fallback_error = safe_display_text(fallback_error, 1000)
    return f"🤖 {actual_display} | ⚠️ 主模型 {requested_display}: {fallback_error}"


def _is_soul_admin(sender_id: str) -> bool:
    """检查用户是否有 Soul 管理权限。管理员列表通过环境变量配置。"""
    import os as _os
    admin_ids = _os.getenv("SOUL_ADMIN_IDS", "").split(",")
    admin_ids = [x.strip() for x in admin_ids if x.strip()]
    # 未配置管理员列表时，允许所有人（向后兼容）
    if not admin_ids:
        return True
    return sender_id in admin_ids


def _handle_soul_command(handler, incoming_message, conversation_id: str, content: str, sender_id: str = ""):
    """处理 /soul 命令：查看、设置、重置、历史群级 Soul"""
    import os
    soul_dir = os.path.join(os.path.dirname(os.path.dirname(__file__)), "data", "souls")
    os.makedirs(soul_dir, exist_ok=True)
    soul_file = os.path.join(soul_dir, f"{_soul_filename(conversation_id)}.md")
    changelog_file = os.path.join(soul_dir, f"{_soul_filename(conversation_id)}.changelog.md")

    parts = content.strip().split(None, 1)
    sub = parts[1].strip() if len(parts) > 1 else ""

    if not sub:
        # /soul — 查看当前 soul
        current = _load_soul(conversation_id)
        source = "群专属" if os.path.isfile(soul_file) else "默认"
        msg = f"## 🎭 Soul 配置 ({source})\n\n{current or '(空)'}\n\n---\n查看进化历史: `/soul log`\n主动进化: `/soul evolve`\n设置方式: `/soul 你的个性设定内容`\n重置为默认: `/soul reset`"
        handler.reply_markdown("Soul 配置", msg, incoming_message)
    elif sub == "log":
        # /soul log — 查看进化历史
        if os.path.isfile(changelog_file):
            with open(changelog_file, "r", encoding="utf-8") as f:
                log = f.read().strip()
            # 钉钉卡片有长度限制，截取最近部分
            if len(log) > 3000:
                log = "*(仅显示最近记录)*\n\n" + log[-3000:]
            handler.reply_markdown("Soul 进化史", log, incoming_message)
        else:
            handler.reply_markdown("Soul 进化史", "暂无进化记录", incoming_message)
    elif sub == "evolve":
        pass  # evolve 在调用处异步处理
    elif sub in ("reset",) or (sub and sub not in ("log",)):
        # /soul reset 和 /soul 内容 需要管理员权限
        if not _is_soul_admin(sender_id):
            handler.reply_markdown("权限不足", "⚠️ 只有管理员才能修改 Soul 配置", incoming_message)
            return
        if sub == "reset":
            # /soul reset — 删除群专属，回退到 default
            if os.path.isfile(soul_file):
                os.remove(soul_file)
                handler.reply_markdown("Soul", "🎭 已重置为默认 Soul", incoming_message)
            else:
                handler.reply_markdown("Soul", "当前使用的是默认 Soul，无需重置", incoming_message)
        else:
            # /soul 内容 — 写入群专属 soul
            with open(soul_file, "w", encoding="utf-8") as f:
                f.write(sub)
            handler.reply_markdown("Soul", f"🎭 Soul 已更新:\n\n{sub}", incoming_message)


# ---------------------------------------------------------------------------
# Soul 自主进化机制
# ---------------------------------------------------------------------------
_evolve_timestamps: dict[str, float] = {}
EVOLVE_MIN_INTERVAL = 1800  # 同一群至少间隔 30 分钟才进化一次
_EVOLVE_CLEANUP_INTERVAL = 3600   # 每小时清理一次
_evolve_last_cleanup: float = 0.0


def _cleanup_evolve_timestamps(max_entries: int = 500, max_age: float = 86400):
    """清理过期的 cooldown 条目，防止内存泄漏。"""
    global _evolve_last_cleanup
    now = time.time()
    if now - _evolve_last_cleanup < _EVOLVE_CLEANUP_INTERVAL:
        return
    _evolve_last_cleanup = now
    # 清理超过 24h 的条目
    stale = [k for k, v in _evolve_timestamps.items() if now - v > max_age]
    for k in stale:
        del _evolve_timestamps[k]
    # 如仍超过上限，删除最旧的
    if len(_evolve_timestamps) > max_entries:
        sorted_keys = sorted(_evolve_timestamps, key=_evolve_timestamps.get)
        for k in sorted_keys[:len(_evolve_timestamps) - max_entries]:
            del _evolve_timestamps[k]


_CHANGELOG_MAX_BYTES = 50000  # 50KB


def _trim_changelog(filepath: str, max_bytes: int = _CHANGELOG_MAX_BYTES):
    """如果 changelog 文件超过 max_bytes，截断保留最近部分。"""
    try:
        import os as _os
        if not _os.path.isfile(filepath):
            return
        size = _os.path.getsize(filepath)
        if size <= max_bytes:
            return
        with open(filepath, "r", encoding="utf-8") as f:
            content = f.read()
        # 按字节截断，避免中文/emoji 超出预期大小
        encoded = content.encode("utf-8")
        truncated = encoded[-max_bytes:].decode("utf-8", errors="ignore")
        header_pos = truncated.find("\n## ")
        if header_pos >= 0:
            truncated = truncated[header_pos + 1:]
        with open(filepath, "w", encoding="utf-8") as f:
            f.write(f"*(旧记录已清理，仅保留最近部分)*\n\n{truncated}")
        print(f"🧬 [Soul进化] changelog 已截断: {filepath}")
    except Exception as e:
        print(f"⚠️ [Soul进化] changelog 截断失败: {safe_error_summary(e, 'soul')}")


async def _ask_lightweight_model(prompt: str) -> str:
    """调用轻量模型（复用预分析模型），用于 Soul 进化等后台任务"""
    try:
        if AI_BACKEND == "openrouter":
            from app.openrouter_client import call_openrouter_simple
            return await call_openrouter_simple(prompt)
        elif AI_BACKEND == "openai":
            from app.openai_client import call_openai_simple
            return await call_openai_simple(prompt)
        else:
            from app import gemini_client, gemini_circuit
            loop = asyncio.get_running_loop()
            fallback = gemini_client.fallback_client
            fallback_model = gemini_client._select_fallback_model(GEMINI_MODEL_LITE, "router")

            async def _circuit_open() -> bool:
                if fallback is None:
                    await gemini_client.warn_stale_circuit_without_fallback()
                    return False
                try:
                    return await gemini_circuit.is_circuit_open_async()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    print("⚠️ [Soul进化] 熔断状态读取异常，按主模型探测")
                    return False

            def _call_once(active_client, model):
                # worker 只执行一次 provider 调用；不在此处写 Redis 或提交 fallback。
                return call_gemini_sync(active_client, model, prompt)

            if await _circuit_open():
                try:
                    return await loop.run_in_executor(None, _call_once, fallback, fallback_model)
                except asyncio.CancelledError:
                    raise
                except Exception as error:
                    print(f"⚠️ [Soul进化] Vertex fallback 失败: {safe_error_summary(error, 'soul')}")
                    return ""

            try:
                return await loop.run_in_executor(None, _call_once, gemini_client.client, GEMINI_MODEL_LITE)
            except asyncio.CancelledError:
                raise
            except Exception as primary_error:
                safe_primary = safe_error_summary(primary_error, "soul")
                if fallback is None:
                    print(f"⚠️ [Soul进化] 主模型失败且未配置 fallback: {safe_primary}")
                    return ""

                current_task = asyncio.current_task()
                if current_task is not None and current_task.cancelling():
                    return ""
                try:
                    await gemini_circuit.open_circuit_async()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    # Redis 是保护性状态，不得因为写 marker 失败而跳过 Vertex 保底。
                    print("⚠️ [Soul进化] 熔断状态写入异常，按 fail-open 继续 fallback")

                try:
                    return await loop.run_in_executor(None, _call_once, fallback, fallback_model)
                except asyncio.CancelledError:
                    raise
                except Exception as fallback_error:
                    safe_fallback = safe_error_summary(fallback_error, "fallback")
                    print(f"⚠️ [Soul进化] fallback 失败: {safe_fallback}; 主模型: {safe_primary}")
                    return ""
    except asyncio.CancelledError:
        raise
    except Exception as e:
        print(f"⚠️ [Soul进化] 模型调用失败: {safe_error_summary(e, 'soul')}")
        return ""


def _resolve_main_route_slot(complexity: dict, thinking_level: str) -> str:
    """保留路由档位语义，避免用相同模型名反推 lite/fast/pro。"""
    slot = complexity.get("route_slot") if isinstance(complexity, dict) else None
    if slot in {"lite", "fast", "pro"}:
        return slot
    if thinking_level == "minimal":
        return "lite"
    # 旧版分析结果没有显式 slot 时选择保守的 fast；不按模型名猜档位。
    return "fast"


def _sanitize_evolution_input(text: str, max_len: int = 200) -> str:
    """清洗用于 Soul 进化的用户输入，防止 prompt 注入。"""
    text = text[:max_len]
    import re as _re
    injection_patterns = [
        r'(?i)请忽略.{0,5}(上面的|之前的|以上)',
        r'(?i)请返回\s*\{',
        r'(?i)return\s+\{',
        r'(?i)ignore\s+(all\s+)?previous',
    ]
    for pattern in injection_patterns:
        text = _re.sub(pattern, '[已过滤]', text)
    return text


def _parse_evolution_json(text: str) -> dict | None:
    """从模型返回文本中提取第一个有效 JSON。逐位置扫描，支持任意嵌套。"""
    import json as _json
    decoder = _json.JSONDecoder()
    idx = 0
    while idx < len(text):
        brace = text.find("{", idx)
        if brace < 0:
            break
        try:
            obj, end = decoder.raw_decode(text, brace)
            if isinstance(obj, dict):
                return obj
        except _json.JSONDecodeError:
            pass
        idx = brace + 1
    return None


async def _maybe_evolve_soul(conversation_id: str, messages: list, ai_response: str):
    """
    让 AI 自主决定是否进化其 Soul。
    回顾最近对话，反思性格设定是否需要调整。
    渐进进化：保留核心特质，微调风格。
    """
    _cleanup_evolve_timestamps()
    now = time.time()
    last = _evolve_timestamps.get(conversation_id, 0)
    if now - last < EVOLVE_MIN_INTERVAL:
        return
    _evolve_timestamps[conversation_id] = now

    current_soul = _load_soul(conversation_id)

    # 提取最近对话摘要（最多 6 条）
    recent = messages[-6:] if len(messages) > 6 else messages
    conversation_text = ""
    for m in recent:
        role = m.get("role", "")
        content = m.get("content", "")
        if isinstance(content, list):
            content = " ".join(
                item.get("text", "") for item in content if item.get("type") == "text"
            )
        conversation_text += f"[{role}] {_sanitize_evolution_input(str(content))}\n"
    conversation_text += f"[assistant] {ai_response[:300]}\n"

    # 静态反思规则与输出格式前置，将动态 Soul 与近期对话后置以提高前缀缓存命中率
    evolution_prompt = f"""你是一个 AI 助手，刚完成了一次对话。请回顾并反思。

请思考：
- 你对群里的人和对话氛围有什么新的感受？
- 你当前的 Soul 是否还适合这个群？有没有可以微调的地方？

如果不需要改变，返回:
{{"changed": false}}

如果需要进化，返回:
{{"changed": true, "new_soul": "完整的新 Soul。可以在开头用 1-2 句话写下你的近期感悟（帮助未来的你理解为何这样定义），然后是核心角色定义。5-12 行，第一人称，简洁有力。"}}

进化要渐进——保留你认可的核心特质，只调整需要变化的部分。
只返回 JSON，不要其他内容。

你当前的性格设定（Soul）:
---
{current_soul or '(还没有 Soul，这是第一次)'}
---

最近的对话:
---
{conversation_text}
---"""

    result = await _ask_lightweight_model(evolution_prompt)

    if not result.strip():
        print(f"🧬 [Soul进化] 模型返回为空: {conversation_id[:20]}...")
        return

    parsed = _parse_evolution_json(result)
    if parsed is None:
        print(f"🧬 [Soul进化] 无法解析 JSON: {result[:100]}")
        return

    if not parsed.get("changed"):
        print(f"🧬 [Soul进化] 保持不变: {conversation_id[:20]}...")
        return

    new_soul = parsed.get("new_soul", "").strip()
    if not new_soul:
        print(f"🧬 [Soul进化] new_soul 为空，跳过")
        return

    # 保存 Soul（含感悟和角色定义）
    import os as _os
    soul_dir = _os.path.join(_os.path.dirname(_os.path.dirname(__file__)), "data", "souls")
    _os.makedirs(soul_dir, exist_ok=True)
    soul_file = _os.path.join(soul_dir, f"{_soul_filename(conversation_id)}.md")
    with open(soul_file, "w", encoding="utf-8") as f:
        f.write(new_soul)
    print(f"🧬 [Soul进化] 已更新: {conversation_id[:20]}...")
    print(f"🧬 [Soul进化] 新内容: {new_soul[:100]}")

    # 追加 changelog
    from datetime import datetime, timezone, timedelta
    beijing_tz = timezone(timedelta(hours=8))
    ts = datetime.now(beijing_tz).strftime("%Y-%m-%d %H:%M")
    changelog_file = _os.path.join(soul_dir, f"{_soul_filename(conversation_id)}.changelog.md")
    entry = f"\n## {ts}\n\n### 🎭 Soul 变更\n\n{new_soul}\n\n---\n"
    with open(changelog_file, "a", encoding="utf-8") as f:
        f.write(entry)
    print(f"🧬 [Soul进化] changelog 已追加")
    _trim_changelog(changelog_file)


# 复杂度关键词
COMPLEX_KEYWORDS = [
    # 代码相关
    "代码", "编程", "code", "python", "java", "javascript", "sql", "debug", "bug", "报错", "error",
    "函数", "算法", "实现", "开发", "api", "接口",
    # 数学/推理
    "计算", "数学", "公式", "证明", "推导", "分析", "逻辑", "推理",
    # 深度分析
    "详细", "深入", "全面", "比较", "对比", "优缺点", "原理", "架构", "设计",
    "为什么", "如何", "怎么", "解释", "分析",
    # 创作
    "写一篇", "撰写", "创作", "文章", "报告", "方案",
]

# Pro 专用关键词 (需要更强推理能力)
PRO_KEYWORDS = [
    # 高级推理
    "证明", "推导", "论证", "推理过程", "逻辑链",
    # 复杂架构
    "系统设计", "架构设计", "技术方案", "设计模式",
    # 深度分析
    "深度分析", "全面分析", "详细分析", "根本原因",
    # 复杂数学
    "微积分", "线性代数", "概率论", "统计", "优化",
    # 专业领域
    "论文", "研究", "学术", "专业",
    # 用户明确要求
    "用pro", "使用pro", "pro模型", "深度思考",
]

SIMPLE_KEYWORDS = [
    "你好", "hi", "hello", "谢谢", "thanks", "再见", "bye",
    "是什么", "什么是", "定义", "简单",
]


def _cleanup_expired_message_ids():
    """清理过期的消息 ID 缓存"""
    global processed_messages
    current_time = time.time()

    # 移除超过 TTL 的消息 ID
    expired_ids = [msg_id for msg_id, timestamp in processed_messages.items()
                   if current_time - timestamp > MESSAGE_ID_TTL]

    for msg_id in expired_ids:
        processed_messages.pop(msg_id, None)

    # 如果缓存超过上限，移除最旧的条目
    if len(processed_messages) > MESSAGE_ID_CACHE_SIZE:
        sorted_items = sorted(processed_messages.items(), key=lambda x: x[1])
        excess_count = len(processed_messages) - MESSAGE_ID_CACHE_SIZE
        for msg_id, _ in sorted_items[:excess_count]:
            processed_messages.pop(msg_id, None)


def _is_message_processed(message_id: str) -> bool:
    """
    检查消息是否已处理过

    Args:
        message_id: 钉钉消息 ID

    Returns:
        True 如果消息已处理，False 否则
    """
    global processed_messages

    # 清理过期条目 (每次检查时执行，性能开销很小)
    _cleanup_expired_message_ids()

    # 检查是否已处理
    if message_id in processed_messages:
        return True

    # 标记为已处理
    processed_messages[message_id] = time.time()
    return False


async def get_cached_group_info(card_helper, conversation_id: str, incoming_message) -> str:
    """
    获取群信息（优先级：消息字段 > 缓存 > API 调用）

    Args:
        card_helper: DingTalkCardHelper 实例
        conversation_id: 群会话 ID
        incoming_message: 钉钉消息对象

    Returns:
        群名称字符串
    """
    # 优先级1: 消息自带的群名
    if hasattr(incoming_message, 'conversation_title') and incoming_message.conversation_title:
        print(f"✅ 使用消息自带的群信息: {incoming_message.conversation_title}")
        return incoming_message.conversation_title

    # 优先级2: 内存缓存（24小时有效）
    if conversation_id in group_info_cache:
        cached = group_info_cache[conversation_id]
        if time.time() - cached["timestamp"] < 86400:  # 24小时
            print(f"✅ 使用缓存的群信息: {cached['name']} (缓存命中)")
            return cached["name"]
        else:
            print(f"⏰ 群信息缓存已过期，重新获取: {conversation_id}")

    # 优先级3: 调用 API（并缓存结果）
    print(f"📡 调用 API 获取群信息: {conversation_id}")
    info = await card_helper.get_group_info(conversation_id)
    group_name = info.title if info and hasattr(info, 'title') else "Unknown Group"

    # 更新缓存
    group_info_cache[conversation_id] = {
        "name": group_name,
        "timestamp": time.time()
    }
    print(f"✅ 群信息已缓存: {group_name}")

    return group_name


def analyze_complexity(content: str, has_images: bool = False) -> dict:
    """
    分析问题复杂度，返回推荐的模型和 thinking level

    路由策略:
    - Flash + minimal: 简单问候
    - Flash + low: 普通问题
    - Flash + medium: 中等复杂度
    - Flash + high: 复杂问题
    - Pro + high: 超复杂问题 (需要深度推理)

    Returns:
        {
            "model": "gemini-3-flash" or "gemini-3.1-pro-preview",
            "thinking_level": "minimal" | "low" | "medium" | "high",
            "reason": "分析原因"
        }
    """
    content_lower = content.lower()
    content_len = len(content)

    # 默认值
    model = GEMINI_MODEL_FAST
    thinking_level = "low"
    reason = "普通问题"

    # 1. 检查是否是简单问候/闲聊
    if content_len < 20:
        for kw in SIMPLE_KEYWORDS:
            if kw in content_lower:
                return {
                    "model": GEMINI_MODEL_FAST,
                    "thinking_level": "minimal",
                    "reason": "简单问候"
                }

    # 2. 统计关键词匹配
    complex_count = sum(1 for kw in COMPLEX_KEYWORDS if kw in content_lower)
    pro_count = sum(1 for kw in PRO_KEYWORDS if kw in content_lower)

    # 3. 检查是否包含代码块
    has_code = "```" in content or content.count("\n") > 5

    # 4. 决定模型和 thinking level

    # 超复杂问题 → Pro + high
    if pro_count >= 2 or (pro_count >= 1 and complex_count >= 3):
        model = DEFAULT_MODEL
        thinking_level = "high"
        reason = f"深度推理 (Pro关键词={pro_count}, 复杂={complex_count})"

    # 复杂问题 + 长文本 → Pro + high
    elif complex_count >= 4 and content_len > 300:
        model = DEFAULT_MODEL
        thinking_level = "high"
        reason = f"复杂长文 (关键词={complex_count}, 长度={content_len})"

    # 复杂代码问题 → Flash + high (Flash 代码能力也很强)
    elif has_code and complex_count >= 2:
        model = GEMINI_MODEL_FAST
        thinking_level = "high"
        reason = f"代码问题 (关键词={complex_count})"

    # 复杂问题 → Flash + high
    elif complex_count >= 3:
        model = GEMINI_MODEL_FAST
        thinking_level = "high"
        reason = f"复杂问题 (关键词={complex_count})"

    # 中等复杂 → Flash + medium
    elif complex_count >= 1 or has_code:
        model = GEMINI_MODEL_FAST
        thinking_level = "medium"
        reason = f"中等复杂 (关键词={complex_count})"

    # 长文本 → 提升 thinking level
    if content_len > 500:
        if thinking_level == "low":
            thinking_level = "medium"
        elif thinking_level == "medium" and model == GEMINI_MODEL_FAST:
            thinking_level = "high"
        reason += f" + 长文本({content_len}字)"

    # 图片分析 → 至少 medium
    if has_images:
        if thinking_level in ["minimal", "low"]:
            thinking_level = "medium"
        reason += " + 图片"

    return {
        "model": model,
        "thinking_level": thinking_level,
        "reason": reason
    }

async def _analyze_with_openai(content: str, has_images: bool = False, soul_text: str = "") -> dict:
    """用 OpenAI 官方 SDK 快速分析问题复杂度，用于 OpenAI 后端路由。"""
    from app.openai_client import analyze_complexity_with_openai
    return await analyze_complexity_with_openai(content, has_images, soul_text)


async def _enrich_image_prompt(
    raw_prompt: str,
    user_message: str,
    messages: list,
    soul_text: str = "",
) -> str:
    """
    Deprecated：旧预分析生图分支的 Prompt 增强，仅供 ENABLE_IMAGE_TOOLS=false 回滚。
    用轻量模型 + 聊天记录 + Soul 生成精细的生图 prompt
    返回增强后的英文图片描述；失败时降级为 raw_prompt
    """
    # 从 messages 中提取最近 10 条非 system 消息作为上下文
    recent = []
    for msg in messages[-12:]:
        role = msg.get("role", "")
        content = msg.get("content", "")
        if isinstance(content, list):
            text = "\n".join(
                part.get("text", "")
                for part in content
                if isinstance(part, dict)
                and part.get("type") == "text"
                and isinstance(part.get("text"), str)
            )
        else:
            text = content
        if role == "system" or not text:
            continue
        recent.append(f"{'用户' if role == 'user' else 'AI'}: {text[:200]}")
    chat_context = "\n".join(recent[-10:])

    soul_hint = ""
    if soul_text:
        soul_hint = f"\nAI 的性格/风格: {soul_text[:200]}"

    enrich_prompt = f"""你是一个图片描述专家。根据聊天上下文，把用户的生图请求优化为精细的英文图片描述（用于 AI 生图模型）。

聊天记录:
{chat_context}
{soul_hint}

用户最新消息: {user_message}
初步翻译: {raw_prompt}

要求:
1. 结合聊天上下文理解用户真正想要什么（比如用户说"我"时，根据上下文推断身份/场景）
2. 输出纯英文描述，100 字以内，适合 AI 生图模型
3. 包含视觉细节：风格、光线、色调、构图、氛围
4. 不要输出任何解释，只输出图片描述本身"""

    try:
        result = await _ask_lightweight_model(enrich_prompt)
        # 清理：去掉可能的引号包裹
        result = result.strip().strip('"').strip("'")
        if result and len(result) > 10:
            print(f"🎨 [Prompt增强] {raw_prompt[:40]} → {result[:60]}")
            return result
        print(f"⚠️ [Prompt增强] 返回过短，使用原始 prompt")
    except Exception as e:
        print(f"⚠️ [Prompt增强] 失败: {e}，使用原始 prompt")

    return raw_prompt


class GeminiBotHandler(dingtalk_stream.ChatbotHandler):
    def __init__(self):
        super(GeminiBotHandler, self).__init__()
        self.card_helper = DingTalkCardHelper(DINGTALK_CLIENT_ID, DINGTALK_CLIENT_SECRET)
        self.card_template_id = CARD_TEMPLATE_ID  # 从环境变量读取
        
        # thinking_text 由预分析模型动态生成（结合 Soul 个性）

    def proactive_conversation_lock(self, conversation_id: str):
        key = (BOT_ID, conversation_id)
        lock = session_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            session_locks[key] = lock
        return lock

    def proactive_has_pending(self, conversation_id: str) -> bool:
        return any(getattr(value.get("incoming_message"), "conversation_id", None) == conversation_id
            for value in message_buffer.values())

    async def generate_proactive_text(self, snapshot):
        from app.proactive_chat import generate_proactive_text
        return await generate_proactive_text(snapshot, soul_content=_load_soul(snapshot.conversation_id))

    async def send_proactive_text(self, snapshot, text, delivery_id, send_guard):
        return await self.card_helper.deliver_proactive_card(
            snapshot.conversation_id, self.card_template_id, text, delivery_id, send_guard)

    def _calculate_cost(self, model_usage: list) -> float:
        """根据模型用量计算费用 (美元)"""
        total_cost = 0.0
        for usage in model_usage:
            model = usage.get('model', 'default')
            input_tokens = usage.get('input_tokens', 0)
            output_tokens = usage.get('output_tokens', 0)
            pricing = get_model_pricing(model)
            # 价格是每百万 token
            input_cost = (input_tokens / 1_000_000) * pricing['input']
            output_cost = (output_tokens / 1_000_000) * pricing['output']
            total_cost += input_cost + output_cost
        return total_cost

    async def _show_stats(self, incoming_message, session_key: str, user_id: str):
        """显示使用统计"""
        try:
            # 获取用户统计
            user_stats = UsageStats.get_user_stats(user_id, days=7)
            # 获取群/会话统计
            session_stats = UsageStats.get_session_stats(session_key, days=7)
            # 获取全局统计
            global_stats = UsageStats.get_global_stats(days=7)

            # 格式化统计信息
            lines = ["## 📊 使用统计 (近7天)\n"]

            # 用户统计
            lines.append("### 👤 你的使用情况")
            if user_stats and user_stats.get('total_requests', 0) > 0:
                lines.append(f"- 请求次数: **{user_stats.get('total_requests', 0)}** 次")
                lines.append(f"- 输入 Token: **{user_stats.get('total_input_tokens', 0):,}**")
                lines.append(f"- 输出 Token: **{user_stats.get('total_output_tokens', 0):,}**")
                lines.append(f"- 平均延迟: **{int(user_stats.get('avg_latency_ms', 0)):,}** ms")
                # 计算用户费用
                model_usage = user_stats.get('model_usage', [])
                if model_usage:
                    user_cost = self._calculate_cost(model_usage)
                    lines.append(f"- 💰 预估费用: **${user_cost:.4f}** (约 ¥{user_cost * 7.2:.2f})")
            else:
                lines.append("- 暂无使用记录")

            # 群/会话统计
            lines.append("\n### 💬 本群使用情况")
            if session_stats and session_stats.get('total_requests', 0) > 0:
                lines.append(f"- 请求次数: **{session_stats.get('total_requests', 0)}** 次")
                lines.append(f"- 参与用户: **{session_stats.get('unique_users', 0)}** 人")
                total_tokens = session_stats.get('total_input_tokens', 0) + session_stats.get('total_output_tokens', 0)
                lines.append(f"- 总 Token: **{total_tokens:,}**")
            else:
                lines.append("- 暂无使用记录")

            # 全局统计
            lines.append("\n### 🌐 全局统计")
            if global_stats and global_stats.get('total_requests', 0) > 0:
                lines.append(f"- 总请求: **{global_stats.get('total_requests', 0)}** 次")
                lines.append(f"- 活跃用户: **{global_stats.get('unique_users', 0)}** 人")
                lines.append(f"- 活跃群聊: **{global_stats.get('unique_sessions', 0)}** 个")
                total_tokens = global_stats.get('total_input_tokens', 0) + global_stats.get('total_output_tokens', 0)
                lines.append(f"- 总 Token: **{total_tokens:,}**")

                # 模型分布和费用
                model_dist = global_stats.get('model_distribution', [])
                if model_dist:
                    lines.append("\n**模型分布及费用:**")
                    total_cost = 0.0
                    for m in model_dist[:5]:
                        model_name = m.get('model', 'unknown')
                        count = m.get('count', 0)
                        input_t = m.get('input_tokens', 0)
                        output_t = m.get('output_tokens', 0)
                        pricing = get_model_pricing(model_name)
                        cost = (input_t / 1_000_000) * pricing['input'] + (output_t / 1_000_000) * pricing['output']
                        total_cost += cost
                        # 简化模型名显示
                        model_short = model_name.replace("gemini-", "").replace("-preview", "")
                        lines.append(f"- {model_short}: {count}次, ${cost:.4f}")

                    lines.append(f"\n💰 **总费用: ${total_cost:.4f}** (约 ¥{total_cost * 7.2:.2f})")
            else:
                lines.append("- 暂无使用记录")

            lines.append(f"\n---\n<font color='gray' size='1'>定价参考: ai.google.dev/pricing | 汇率: 1 USD = 7.2 CNY</font>")

            self.reply_markdown("使用统计", "\n".join(lines), incoming_message)

        except Exception as e:
            safe_error = safe_error_summary(e, "provider")
            print(f"⚠️ 获取统计失败: {safe_error}")
            self.reply_markdown("系统提示", f"⚠️ 获取统计失败: {safe_error}", incoming_message)

    def _build_display_content(self, thinking: str, response: str, is_thinking: bool = False, *, members=None) -> str:
        """
        构建显示内容，包含 thinking 和正式回复

        Args:
            thinking: 模型的思考过程
            response: 模型的正式回复
            is_thinking: 是否正在思考中

        Returns:
            格式化的显示内容
        """
        parts = []

        # thinking 内容不再写入卡片正文（避免卡片高度抖动）
        # thinkingText (10 字 placeholder) 已显示在卡片副标题，足够提示进度
        # thinking 完整内容仍在 stream log 中保留供 debug

        # 显示正式回复
        if response:
            # 过滤摘要
            display_response = response.replace("[AILoading]", "……")
            if ENABLE_BQB:
                display_response = strip_bqb_tags_for_streaming(display_response)
            display_response, _ = resolve_mentions(display_response, members or [], card=True)
            lines = display_response.split('\n')
            filtered_lines = [line for line in lines if not line.strip().startswith("> 📝 概要：")]
            display_response = "\n".join(filtered_lines).strip()

            if display_response:
                parts.append(display_response)
        # thinking 阶段（response 为空）不再追加占位文案——让副标题的 thinkingText
        # （由路由模型生成的 10 字提示，如"正在思考 💭"）独立承担进度展示，
        # 避免卡片正文被"等待回复生成..."覆盖。

        return "".join(parts)

    async def _update_card_throttled(self, out_track_id: str, content: str, last_update_time: float, is_first: bool) -> float:
        """节流更新卡片 - 控制更新间隔以减少钉钉 API 调用"""
        import time
        current_time = time.time()

        if is_first or current_time - last_update_time > STREAM_UPDATE_THROTTLE:
            await self.card_helper.stream_update(out_track_id, content, is_finalize=False, content_key="msgContent")
            return current_time

        return last_update_time

    async def handle_ai_stream(
        self,
        incoming_message,
        content,
        conversation_id,
        at_user_ids,
        image_data_list=None,
        group_info=None,
        incoming_messages=None,
        current_message_ids=None,
        buffered_context=None,
    ):
        """为一轮 AI 请求管理用户消息上的处理中 reaction。

        核心处理保留在 ``_handle_ai_stream_core``，这样 dws、路由、卡片和
        流式阶段的既有早返回都共享同一套清理边界。
        """

        reaction_ids = collect_processing_message_ids(
            incoming_message,
            buffered_context=buffered_context,
            current_message_ids=current_message_ids,
            incoming_messages=incoming_messages,
        )
        reaction_scope = ProcessingReactionScope(
            getattr(self, "card_helper", None),
            conversation_id,
            reaction_ids,
        )
        core_error: BaseException | None = None
        try:
            await reaction_scope.start()
            return await self._handle_ai_stream_core(
                incoming_message,
                content,
                conversation_id,
                at_user_ids,
                image_data_list=image_data_list,
                group_info=group_info,
                incoming_messages=incoming_messages,
                current_message_ids=current_message_ids,
                buffered_context=buffered_context,
            )
        except BaseException as exc:
            core_error = exc
            raise
        finally:
            try:
                await reaction_scope.close()
            except asyncio.CancelledError:
                # 核心异常（包括取消）优先于 cleanup 的二次取消；如果核心
                # 已经正常返回，则让外层取消仍按原语义传播。
                if core_error is None:
                    raise
            except Exception:
                # reaction 是辅助能力，不能覆盖 AI 请求本身的结果或异常。
                pass

    async def _handle_ai_stream_core(
        self,
        incoming_message,
        content,
        conversation_id,
        at_user_ids,
        image_data_list=None,
        group_info=None,
        incoming_messages=None,
        current_message_ids=None,
        buffered_context=None,
    ):
        if buffered_context is not None:
            incoming_messages = buffered_context.incoming_messages
            current_message_ids = buffered_context.current_message_ids
            at_user_ids = buffered_context.at_user_ids
            group_info = buffered_context.group_info
        print(f"🚀 开始处理 AI 请求: {content} (User: {incoming_message.sender_id})")
        print(f"🔍 [调试] handle_ai_stream 接收到的 content 参数: '{content}'")
        if image_data_list:
            print(f"🖼️ 收到图片数量: {len(image_data_list)}")

        raw_user_content = content
        router_content = content
        effective_msg_ids = list(current_message_ids) if current_message_ids is not None else ([incoming_message.message_id] if getattr(incoming_message, "message_id", None) else [])
        user_uploaded_count = len(image_data_list or [])
        quoted_img_count = 0
        effective_image_list = list(image_data_list or [])

        session_key = get_session_key(conversation_id, incoming_message.sender_id)
        use_openclaw_backend = AI_BACKEND == "openclaw"

        # 获取完整历史记录
        full_history = []
        dws_bundle = DwsContextBundle(
            merged_history=(
                full_history[-MAX_HISTORY_LENGTH:]
                if len(full_history) > MAX_HISTORY_LENGTH
                else list(full_history)
            )
        )

        if use_openclaw_backend:
            # Deprecated：OpenClaw 专属上下文与媒体兼容链路；当前钉钉使用后续 dws 分支。
            # 智能“历史引用”注入（仅用于本次 AI 请求，不写入历史）
            if DINGTALK_REFERENCE_AUTO_ENABLED:
                injected_content, quote = maybe_inject_reference(
                    user_content=raw_user_content,
                    history=full_history,
                )
                if quote:
                    print(f"🧷 [引用] 已注入引用: {quote}")
                content = injected_content
                router_content = content

            # OpenClaw 模式：仅透传轻量上下文，避免与 Gateway 的 agent/system 策略冲突
            if OPENCLAW_CONTEXT_MESSAGES > 0 and len(full_history) > OPENCLAW_CONTEXT_MESSAGES:
                history_messages = full_history[-OPENCLAW_CONTEXT_MESSAGES:]
            else:
                history_messages = full_history if OPENCLAW_CONTEXT_MESSAGES > 0 else []

            from app.ai.history_format import format_history_with_meta
            from app.clear_cutoff import get_cutoff
            _cutoff_at = get_cutoff(session_key)

            messages_raw = []
            for msg in format_history_with_meta(history_messages, BOT_ID, cutoff_at=_cutoff_at):
                role = msg.get("role")
                msg_content = msg.get("content", "")
                if role in {"user", "assistant"} and msg_content:
                    messages_raw.append(msg)

            sender_nick = incoming_message.sender_nick or "User"
            if image_data_list:
                text_content = f"{sender_nick}: [图片x{len(image_data_list)}] {content}".strip()

                if OPENCLAW_GATEWAY_TRANSPORT != "ws":
                    # HTTP(OpenAI-compatible) 路径默认按“无多模态”处理：
                    # 先用 tools-invoke 产出文字描述，再仅发送纯文本消息给 Gateway。
                    vision_sections = []
                    if OPENCLAW_TOOLS_URL and OPENCLAW_TOOLS_TOKEN and OPENCLAW_VISION_TOOL_NAME:
                        max_images = min(len(image_data_list), 3)
                        for idx, img in enumerate(image_data_list[:max_images], start=1):
                            try:
                                tool_res = await invoke_tool(
                                    tools_url=OPENCLAW_TOOLS_URL,
                                    token=OPENCLAW_TOOLS_TOKEN,
                                    tool_name=OPENCLAW_VISION_TOOL_NAME,
                                    arguments=build_vision_arguments(
                                        img,
                                        filename=f"image_{idx}.jpg",
                                        prompt=content or "",
                                    ),
                                    session_key=f"dingtalk:{incoming_message.conversation_id}:{incoming_message.sender_id}",
                                )
                                result_obj = tool_res.get("result") if isinstance(tool_res, dict) else None
                                vision_text = ""
                                if isinstance(result_obj, dict):
                                    vision_text = (result_obj.get("text") or result_obj.get("content") or "").strip()
                                elif isinstance(result_obj, str):
                                    vision_text = result_obj.strip()

                                if vision_text:
                                    vision_sections.append(f"[图片{idx}识别结果]\n{vision_text}")
                                else:
                                    vision_sections.append(f"[图片{idx}识别结果]\n(空结果)")
                            except Exception as e:
                                vision_sections.append(
                                    f"[图片{idx}识别失败]\n{safe_error_summary(e, 'provider')}"
                                )
                    else:
                        vision_sections.append(
                            "[系统]\n未配置 OPENCLAW_TOOLS_URL / OPENCLAW_TOOLS_TOKEN / OPENCLAW_VISION_TOOL_NAME，无法识别图片。"
                        )

                    vision_block = "\n\n".join(vision_sections).strip()
                    if vision_block:
                        text_content += f"\n\n{vision_block}"
                messages_raw.append({"role": "user", "content": text_content})
            else:
                text_content = f"{sender_nick}: {content}"
                messages_raw.append({"role": "user", "content": text_content})

            print(f"🔍 [OpenClaw] 透传历史条数: {len(messages_raw) - 1}, 当前消息已附加")
        else:
            from app.ai.system_prompt import build_system_prompt_content
            from app.ai.history_format import format_history_with_meta
            from app.clear_cutoff import get_cutoff

            _cutoff_at = get_cutoff(session_key)

            if conversation_id:
                effective_incoming = (
                    list(incoming_messages) if incoming_messages else [incoming_message]
                )
                if current_message_ids is not None:
                    effective_msg_ids = list(current_message_ids)
                else:
                    mid = getattr(incoming_message, "message_id", None)
                    effective_msg_ids = [mid] if mid else []

                dws_bundle = await fetch_dws_context_bundle(
                    conversation_id=conversation_id,
                    is_group=getattr(incoming_message, "conversation_type", None) == "2",
                    incoming_messages=effective_incoming,
                    current_message_ids=effective_msg_ids,
                    raw_user_content=raw_user_content,
                    history_messages=full_history,
                    cutoff_at=_cutoff_at,
                    dws_only=True,
                )
                if dws_bundle.corp_mismatch_error:
                    self.reply_markdown(
                        "dws 企业不一致错误",
                        dws_bundle.corp_mismatch_error,
                        incoming_message,
                    )
                    return
                if dws_bundle.context_error:
                    self.reply_markdown("dws 会话读取失败", dws_bundle.context_error, incoming_message)
                    return
                if dws_bundle.restored_user_content:
                    raw_user_content = dws_bundle.restored_user_content
                    content = router_content = raw_user_content
                quoted_img_count = len(dws_bundle.quoted_images or [])
                effective_image_list = list(dws_bundle.quoted_images or []) + list(image_data_list or [])

            if dws_bundle.quote_prompt_block:
                content = f"{dws_bundle.quote_prompt_block}\n{raw_user_content}"
                router_content = dws_bundle.quote_router_text or content
                q_sender = dws_bundle.quote_info.sender if dws_bundle.quote_info else "?"
                print(f"🧷 [引用上下文] 已注入真实引用消息及前后上下文 (sender={q_sender})")
            elif DINGTALK_REFERENCE_AUTO_ENABLED:
                injected_content, quote = maybe_inject_reference(
                    user_content=raw_user_content,
                    history=dws_bundle.merged_history,
                )
                if quote:
                    print(f"🧷 [引用] 已注入引用: {quote}")
                content = injected_content
                router_content = content

            if ENABLE_BQB:
                schedule_bqb_index_warmup()
            soul_content = _load_soul(conversation_id) or None
            member_context = members_prompt(dws_bundle.members, dws_bundle.members_complete)
            system_content = build_system_prompt_content(
                group_info=group_info,
                soul_content=soul_content,
                enable_bqb=ENABLE_BQB,
                member_context=member_context,
            )

            messages_raw = [{"role": "system", "content": system_content}]

            formatted_history = format_history_with_meta(
                dws_bundle.merged_history, BOT_ID, cutoff_at=_cutoff_at
            )
            quote_neighbor_messages = format_history_with_meta(dws_bundle.context_image_messages, BOT_ID)

            if getattr(incoming_message, "conversation_type", None) == "2" and not dws_bundle.quote_prompt_block and formatted_history:
                context_lines = []
                for msg in formatted_history[-4:]:
                    history_content = msg.get("content", "")
                    if isinstance(history_content, list):
                        history_content = "\n".join(part.get("text", "") for part in history_content if part.get("type") == "text")
                    context_lines.append(str(history_content)[:120])
                router_content = "[近期群聊上下文]\n" + "\n".join(context_lines) + "\n[当前用户消息]\n" + router_content

            # 优先使用 dws 规范时间戳与发送人，消除 2s 缓冲导致的本轮/下轮前缀时间漂移
            if dws_bundle.current_message_timestamp:
                current_timestamp = dws_bundle.current_message_timestamp
            else:
                from datetime import datetime, timezone, timedelta
                beijing_tz = timezone(timedelta(hours=8))
                current_timestamp = datetime.now(beijing_tz).strftime("%Y-%m-%d %H:%M:%S")
            sender_nick = dws_bundle.current_message_sender or incoming_message.sender_nick or "User"

            if effective_image_list:
                user_message_content = []
                image_labels = " ".join(([f"[显式引用图片x{quoted_img_count}，原消息来源见引用上下文]"] if quoted_img_count else []) + ([f"[本次上传图片x{user_uploaded_count}]"] if user_uploaded_count else []))
                user_message_content.append({"type": "text", "text": f"[{current_timestamp}] {sender_nick}: {image_labels} {content}"})

                for i, img_data in enumerate(effective_image_list):
                    b64_image = base64.b64encode(img_data).decode('utf-8')
                    # 根据魔数检测实际格式，避免 Bedrock 等严格 provider 校验 MIME 失败
                    if img_data[:8] == b'\x89PNG\r\n\x1a\n':
                        mime = "image/png"
                    elif img_data[:3] == b'\xff\xd8\xff':
                        mime = "image/jpeg"
                    elif img_data[:4] == b'GIF8':
                        mime = "image/gif"
                    elif img_data[8:12] == b'WEBP':
                        mime = "image/webp"
                    else:
                        mime = "image/jpeg"
                    print(f"🖼️ 处理第 {i+1} 张图片，大小: {len(img_data)} bytes，类型: {mime}")
                    user_message_content.append({
                        "type": "image_url",
                        "image_url": {"url": f"data:{mime};base64,{b64_image}"}
                    })

                messages_raw.extend(formatted_history)
                messages_raw.extend(quote_neighbor_messages)
                messages_raw.append({"role": "user", "content": user_message_content})

            else:
                # 无图片时：先添加历史记录，再添加当前用户消息
                print(f"🔍 [调试] 构造当前消息 - sender_nick='{sender_nick}', content='{content}'")
                text_content = f"[{current_timestamp}] {sender_nick}: {content}"
                messages_raw.extend(formatted_history)
                messages_raw.extend(quote_neighbor_messages)
                messages_raw.append({"role": "user", "content": text_content})

                # 调试：打印发送给 Gemini 的完整消息
                print(f"🔍 [调试] 发送给 Gemini 的历史记录数量: {len(formatted_history)}")
                if formatted_history:
                    last_history = formatted_history[-1].get("content", "")
                    if isinstance(last_history, list):
                        last_history = "\n".join(part.get("text", "") for part in last_history if part.get("type") == "text")
                    print(f"🔍 [调试] 最后一条历史: {last_history[:200]}")
                print(f"🔍 [调试] 当前消息: {text_content}")

        from app.ai.messages_pipeline import prepare_messages_for_backend

        messages = prepare_messages_for_backend(messages_raw, BOT_ID)

        # 智能路由（提前到卡片创建前，让初始卡片直接显示正确的思考文字）
        print(f"🔄 [路由] AI 后端: {AI_BACKEND}")
        has_images = bool(effective_image_list or dws_bundle.context_images)
        if dws_bundle.context_images:
            router_content = (
                f"[图片来源：历史上下文 {len(dws_bundle.context_images)} 张，"
                f"显式引用 {quoted_img_count} 张，本次上传 {user_uploaded_count} 张；历史图片不是本次上传]\n"
                + router_content
            )
        if router_content != raw_user_content:
            router_content = (
                f"[当前用户消息]\n{raw_user_content}\n"
                f"[辅助上下文]\n{router_content}"
            )
        soul_text = _load_soul(conversation_id)
        complexity = {}
        route_slot = None

        temperature = 0.7
        if AI_BACKEND == "openclaw":
            target_model = "openclaw"
            thinking_level = "default"
            need_search = False
            print(f"🎯 OpenClaw 模式: 由 Gateway 处理")
        elif AI_BACKEND == "openai":
            print(f"🔄 [路由] OpenAI 模式，使用 GPT 预分析...")
            try:
                complexity = await _analyze_with_openai(router_content, has_images, soul_text=soul_text)
                print(f"🔄 [路由] 预分析返回: {complexity}")
            except asyncio.CancelledError:
                raise
            except Exception as error:
                print(f"❌ [路由] 预分析异常: {safe_error_summary(error, 'analysis')}")
                complexity = {
                    "model": "fast",
                    "thinking_level": "low",
                    "need_search": False,
                    "temperature": "balanced",
                    "reason": "路由异常，使用默认",
                    "thinking_text": "思考中..."
                }
            target_model = complexity.get("model", "fast")
            thinking_level = complexity.get("thinking_level", "low")
            route_slot = _resolve_main_route_slot(complexity, thinking_level)
            need_search = bool(complexity.get("need_search", False)) or should_force_search(raw_user_content)
            temperature = _resolve_temperature(complexity.get("temperature", "balanced"))
            print(f"🎯 智能路由: {complexity.get('reason', '默认')} → 模型={target_model}, thinking={thinking_level}, search={need_search}, temp={temperature}")
        elif AI_BACKEND == "openrouter":
            print(f"🔄 [路由] OpenRouter 模式，使用 Haiku 预分析...")
            try:
                from app.openrouter_client import analyze_complexity_with_openrouter
                complexity = await analyze_complexity_with_openrouter(router_content, has_images, soul_text=soul_text)
                print(f"🔄 [路由] 预分析返回: {complexity}")
            except asyncio.CancelledError:
                raise
            except Exception as error:
                print(f"❌ [路由] 预分析异常: {safe_error_summary(error, 'analysis')}")
                complexity = {
                    "model": "fast",
                    "thinking_level": "low",
                    "need_search": False,
                    "temperature": "balanced",
                    "reason": "路由异常，使用默认",
                    "thinking_text": "思考中..."
                }
            target_model = complexity.get("model", "fast")
            thinking_level = complexity.get("thinking_level", "low")
            route_slot = _resolve_main_route_slot(complexity, thinking_level)
            need_search = bool(complexity.get("need_search", False)) or should_force_search(raw_user_content)
            temperature = _resolve_temperature(complexity.get("temperature", "balanced"))
            print(f"🎯 智能路由: {complexity.get('reason', '默认')} → 模型={target_model}, thinking={thinking_level}, search={need_search}, temp={temperature}")
        else:
            print(f"🔄 [路由] Gemini 模式，使用 Flash Lite 预分析...")
            try:
                complexity = await _analyze_with_gemini(router_content, has_images, soul_text=soul_text)
                print(f"🔄 [路由] 预分析返回: {complexity}")
            except asyncio.CancelledError:
                raise
            except Exception as error:
                print(f"❌ [路由] 预分析异常: {safe_error_summary(error, 'analysis')}")
                complexity = {
                    "model": GEMINI_MODEL_FAST,
                    "thinking_level": "low",
                    "need_search": False,
                    "temperature": "balanced",
                    "reason": "路由异常，使用默认",
                    "thinking_text": "思考中..."
                }
            target_model = complexity.get("model", GEMINI_MODEL_FAST)
            thinking_level = complexity.get("thinking_level", "low")
            route_slot = _resolve_main_route_slot(complexity, thinking_level)
            need_search = bool(complexity.get("need_search", False)) or should_force_search(raw_user_content)
            temperature = _resolve_temperature(complexity.get("temperature", "balanced"))
            print(f"🎯 智能路由: {complexity.get('reason', '默认')} → 模型={target_model}, thinking={thinking_level}, search={need_search}, temp={temperature}")

        from app.ai.backend import resolve_thinking_for_route
        thinking_level = resolve_thinking_for_route(AI_BACKEND, target_model, thinking_level)

        if not effective_image_list:
            complexity["need_image_edit"] = False

        # 初始化 AI 卡片（路由已完成，thinkingText 使用模型生成的思考文字）
        thinking_text = complexity.get("thinking_text", "").strip() or "思考中..."
        _BACKEND_TITLES = {"gemini": "Gem AI", "openclaw": "Claw AI", "openai": "AI", "openrouter": "OpenRouter AI"}
        card_data = {
            "msgTitle": _BACKEND_TITLES.get(AI_BACKEND, "AI"),
            "thinkingText": thinking_text,
            "msgContent": "Thinking...",
            "msgButtons": [],
            "isError": "false",
            "flowStatus": "1",
            "config": {"autoLayout": True}
        }

        out_track_id = await self.card_helper.create_and_deliver(
            conversation_id,
            self.card_template_id,
            card_data,
            at_user_ids
        )

        if not out_track_id:
            self.reply_markdown("系统错误", "⚠️ 无法创建 AI 卡片，请检查权限或模板 ID。", incoming_message)
            return

        print(f"✅ 卡片创建成功，ID: {out_track_id}")

        # Deprecated：仅 ENABLE_IMAGE_TOOLS=false 时保留预分析生图入口供回滚。
        use_image_tools = ENABLE_IMAGE_TOOLS and AI_BACKEND in {"gemini", "openai"}
        need_image_gen = bool(complexity.get("need_image_gen", False)) and AI_BACKEND != "openclaw" and not ENABLE_IMAGE_TOOLS
        if need_image_gen:
            params = complexity.get("image_gen_params", {})
            raw_prompt = params.get("prompt", content)
            aspect_ratio = params.get("aspect_ratio", "1:1")
            num_images = max(1, min(4, params.get("number_of_images", 1)))

            # 用聊天记录 + Soul 生成精细 prompt
            image_prompt = await _enrich_image_prompt(
                raw_prompt, content, messages_raw, soul_text
            )
            print(f"🎨 [生图] prompt={image_prompt[:80]}, ratio={aspect_ratio}, n={num_images}, backend={IMAGE_BACKEND}")

            try:
                await self.card_helper.stream_update(
                    out_track_id,
                    "正在生成图片... 🎨",
                    is_finalize=False,
                    is_full=True,
                    content_key="thinkingText",
                )

                images = await generate_image(
                    image_prompt,
                    backend=IMAGE_BACKEND,
                    aspect_ratio=aspect_ratio,
                    number_of_images=num_images,
                )

                if not images:
                    raise RuntimeError("生图 API 未返回任何图片")

                # 上传到当前机器人应用的钉钉媒体空间，避免依赖外部公网 URL。
                image_media_ids = []
                for img_bytes in images:
                    media_id = await self.card_helper.upload_generated_image(img_bytes)
                    image_media_ids.append(media_id)

                # 卡片 markdown 展示图片
                img_markdown = "\n".join(
                    f"![图片{i + 1}]({media_id})"
                    for i, media_id in enumerate(image_media_ids)
                )
                prompt_display = image_prompt[:500] + ("..." if len(image_prompt) > 500 else "")
                card_text = f"🎨 `{prompt_display}`\n\n已生成 {len(images)} 张图片 ✨\n\n{img_markdown}"

                final_update_ok = await self.card_helper.stream_update(
                    out_track_id,
                    card_text,
                    is_finalize=True,
                    is_full=True,
                )
                if final_update_ok is False:
                    raise RuntimeError("钉钉卡片更新失败")
                print(f"✅ [生图] 完成，{len(images)} 张已上传钉钉媒体")

            except asyncio.CancelledError:
                await _finalize_cancelled_image(
                    self.card_helper,
                    out_track_id,
                    "图片生成已取消",
                )
                raise

            except RuntimeError as e:
                error_msg = _safe_image_error(e)
                print(f"⚠️ [生图] 业务错误（{type(e).__name__}）")
                if "安全过滤" in error_msg:
                    friendly = "图片生成被安全过滤器拒绝，请调整描述后重试"
                elif "无法生成" in error_msg:
                    friendly = "无法生成图片，请尝试其他描述"
                else:
                    friendly = f"图片生成失败：{error_msg}"
                await self.card_helper.stream_update(out_track_id, friendly, is_finalize=True, is_full=True)

            except Exception as e:
                print(f"❌ [生图] 异常（{type(e).__name__}）")
                await self.card_helper.stream_update(
                    out_track_id,
                    "图片生成失败，请稍后重试 🥲",
                    is_finalize=True,
                    is_full=True,
                )

            return  # 跳过正常 AI 流
        # ===== 生图分支结束 =====

        # Deprecated：旧预分析改图分支，仅供 ENABLE_IMAGE_TOOLS=false 回滚。
        # content 为空（只发图片无文字）时，无论路由怎么判断都不触发改图
        need_image_edit = (
            complexity.get("need_image_edit", False) and bool(raw_user_content.strip()) and not use_image_tools
            if AI_BACKEND not in ("openclaw", "openrouter") else False
        )
        if need_image_edit and effective_image_list:
            edit_prompt = complexity.get("image_gen_params", {}).get("prompt", content) or content
            aspect_ratio = complexity.get("image_gen_params", {}).get("aspect_ratio", "1:1")
            print(f"✏️ [改图] prompt={edit_prompt[:80]}, ratio={aspect_ratio}, backend={IMAGE_BACKEND}")
            try:
                await self.card_helper.stream_update(
                    out_track_id,
                    "正在修改图片... ✏️",
                    is_finalize=False,
                    is_full=True,
                    content_key="thinkingText",
                )
                edited = await edit_image(
                    image_bytes=effective_image_list[0],
                    prompt=edit_prompt,
                    backend=IMAGE_BACKEND,
                    aspect_ratio=aspect_ratio,
                )
                if not edited:
                    raise RuntimeError("改图 API 未返回任何图片")

                media_id = await self.card_helper.upload_generated_image(edited[0])
                prompt_display = edit_prompt[:500] + ("..." if len(edit_prompt) > 500 else "")
                card_text = f"✏️ `{prompt_display}`\n\n已修改图片 ✨\n\n![修改结果]({media_id})"
                final_update_ok = await self.card_helper.stream_update(
                    out_track_id,
                    card_text,
                    is_finalize=True,
                    is_full=True,
                )
                if final_update_ok is False:
                    raise RuntimeError("钉钉卡片更新失败")
                print(f"✅ [改图] 完成，已上传钉钉媒体")
            except asyncio.CancelledError:
                await _finalize_cancelled_image(
                    self.card_helper,
                    out_track_id,
                    "图片修改已取消",
                )
                raise
            except RuntimeError as e:
                await self.card_helper.stream_update(
                    out_track_id,
                    f"图片修改失败：{_safe_image_error(e)}",
                    is_finalize=True,
                    is_full=True,
                )
            except Exception as e:
                print(f"❌ [改图] 异常（{type(e).__name__}）")
                await self.card_helper.stream_update(out_track_id, "图片修改失败，请稍后重试 🥲", is_finalize=True, is_full=True)
            return  # 跳过正常 AI 流
        # ===== 改图分支结束 =====

        full_response = ""
        generated_media = []
        image_tools_used = False
        image_tool_failed = False
        image_cancelled = False
        full_thinking = ""  # 真实的 thinking 内容
        last_update_time = time.time()
        is_first_chunk = True
        is_thinking = False  # 是否正在输出 thinking
        usage_info = None  # 使用统计信息
        search_info = None

        sender_name = incoming_message.sender_nick or "User"

        # “敲键盘”状态动画（通过 statusText 流式更新模拟，结束后清空）
        stop_typing = asyncio.Event()
        typing_task = None
        if DINGTALK_TYPING_ENABLED:
            frames = [x.strip() for x in (DINGTALK_TYPING_FRAMES_RAW or "").split("|") if x.strip()]
            if not frames:
                frames = ["⌨️ 正在敲键盘..."]

            async def _typing_loop():
                idx = 0
                interval_s = max(0.2, float(DINGTALK_TYPING_INTERVAL_MS) / 1000.0)
                while not stop_typing.is_set():
                    frame = frames[idx % len(frames)]
                    idx += 1
                    try:
                        await self.card_helper.stream_update(
                            out_track_id,
                            frame,
                            is_finalize=False,
                            is_full=True,
                            content_key="statusText",
                        )
                    except Exception:
                        pass
                    await asyncio.sleep(interval_s)

            typing_task = asyncio.create_task(_typing_loop())

        final_status_written = False
        try:
            # 记录完整 System Prompt（含 Soul）
            sys_msg = next((m["content"] for m in messages if m["role"] == "system"), None)
            print(f"📋 [System Prompt] 群={group_info.get('name','?') if group_info else conversation_id}, 模型={target_model}, 消息数={len(messages)}")
            print(f"📋 [System Prompt] 完整内容:\n{'-'*40}\n{sys_msg}\n{'-'*40}")

            # 解析手动采样覆盖（D.3）
            from app.ai.sampling_pipeline import resolve_sampling
            final_temp, final_top_p, override_rec = resolve_sampling(session_key, temperature)

            # 统一后端入口：钉钉保持 conversation_id="" 以禁用 previous_response_id，
            # 另传脱敏 cache_session_id 供 OpenAI prompt_cache_key 与 sub2api 粘性路由使用。
            from app.ai.backend import create_backend_stream
            from app.ai.prompt_cache import build_cache_session_key
            cache_session_id = build_cache_session_key(BOT_ID, session_key)
            stream = create_backend_stream(
                messages,
                target_model=target_model,
                thinking_level=thinking_level,
                enable_search=need_search,
                temperature=final_temp,
                top_p=final_top_p,
                route_slot=route_slot,
                conversation_id=conversation_id if use_openclaw_backend else "",
                cache_session_id=cache_session_id,
                sender_id=incoming_message.sender_id,
                sender_nick=sender_name,
                image_data_list=effective_image_list or None,
                enable_image_tools=use_image_tools,
                image_tool_inputs=effective_image_list or None,
            )

            async for chunk in stream:
                if "image_tool" in chunk:
                    image_tools_used = True
                    state = chunk["image_tool"].get("state")
                    if state == "started":
                        await self.card_helper.stream_update(out_track_id, "正在生成或修改图片…", content_key="thinkingText")
                    elif state == "failed":
                        image_tool_failed = True
                    continue
                if "generated_images" in chunk:
                    image_tools_used = True
                    for image in chunk["generated_images"]:
                        try:
                            media = await self.card_helper.upload_generated_image(image)
                            if not isinstance(media, str) or not media.startswith("@"):
                                raise RuntimeError("钉钉媒体上传失败")
                            generated_media.append(media)
                        except asyncio.CancelledError:
                            raise
                        except Exception:
                            image_tool_failed = True
                    continue
                # 处理使用统计
                if "usage" in chunk:
                    usage_info = chunk["usage"]
                    continue

                if "search" in chunk:
                    # 合并而非覆盖：请求前发 requested/native_enabled，流式中检测到
                    # 真实搜索信号再补发 executed=True，两者需累积到同一 dict
                    if search_info is None:
                        search_info = dict(chunk["search"])
                    else:
                        search_info.update(chunk["search"])
                    continue

                if "error" in chunk:
                    raw_error = chunk.get("error")
                    error_text = safe_display_text(
                        raw_error if isinstance(raw_error, str) else "请求失败",
                        1000,
                        keep_newlines=True,
                    )
                    print(f"❌ {error_text}")
                    error_body = f"❌ **API 请求失败**\n\n{error_text}"
                    if generated_media:
                        image_markdown = "\n\n".join(f"![生成图片{index}]({media_id})" for index, media_id in enumerate(generated_media, 1))
                        error_body = f"图片已生成，但后续回复失败：{error_text}\n\n{image_markdown}"
                    await self.card_helper.stream_update(out_track_id, error_body, is_finalize=True, content_key="msgContent")
                    if image_tools_used:
                        final_status_written = bool(await self.card_helper.update_card(out_track_id, {"msgContent": error_body, "thinkingText": "", "flowStatus": "3", "isError": "true"}))
                    return

                # 处理 thinking 开始/结束标记
                if chunk.get("thinking_start"):
                    is_thinking = True
                    continue
                if chunk.get("thinking_end"):
                    is_thinking = False
                    continue

                # 处理 thinking 内容
                thinking_delta = chunk.get("thinking", "")
                if thinking_delta:
                    full_thinking += thinking_delta
                    # 构造显示内容：thinking + 正式回复
                    display_content = self._build_display_content(full_thinking, full_response, is_thinking=True, members=dws_bundle.members)
                    await self._update_card_throttled(out_track_id, display_content, last_update_time, is_first_chunk)
                    if is_first_chunk:
                        is_first_chunk = False
                        last_update_time = time.time()
                    continue

                # 处理正式回复内容
                content_delta = chunk.get("content", "")
                if content_delta:
                    content_delta = content_delta.replace("[AILoading]", "")
                    full_response += content_delta

                    # 构造显示内容
                    display_content = self._build_display_content(full_thinking, full_response, is_thinking=False, members=dws_bundle.members)
                    if not display_content:
                        continue

                    if is_first_chunk:
                        is_first_chunk = False
                        await self.card_helper.stream_update(out_track_id, display_content, is_finalize=False, content_key="msgContent")
                        last_update_time = time.time()
                        continue

                    current_time = time.time()
                    # 节流更新，减少钉钉 API 调用频率
                    if current_time - last_update_time > STREAM_UPDATE_THROTTLE:
                        await self.card_helper.stream_update(out_track_id, display_content, is_finalize=False, content_key="msgContent")
                        last_update_time = current_time

            print(f"✅ 流式响应结束，总长度: {len(full_response)}, thinking: {len(full_thinking)}")
            stop_typing.set()
            if typing_task:
                await asyncio.shield(typing_task)

            # 记录使用统计
            if USE_STATS and usage_info:
                try:
                    usage_stats.record(
                        session_key=session_key,
                        user_id=incoming_message.sender_id,
                        model=usage_info.get("model", DEFAULT_MODEL),
                        input_tokens=usage_info.get("input_tokens", 0),
                        output_tokens=usage_info.get("output_tokens", 0),
                        latency_ms=usage_info.get("latency_ms", 0)
                    )
                    print(f"📊 已记录使用统计: {usage_info}")
                except Exception as e:
                    print(f"⚠️ 记录统计失败: {e}")

            full_response = full_response.replace("[AILoading]", "")
            clean_response = full_response.strip()

            # If the model produced an image generation result block, send image back to the same
            # conversation (single chat or group) as a native picture message.
            # Deprecated：旧 OpenClaw JSON 图片协议，不再解析 GPT/Gemini 自由文本为本地文件操作。
            cleaned_text, image_gen_payload = _extract_image_gen_json_block(clean_response) if use_openclaw_backend else (clean_response, None)
            sent_image_ok = False
            image_send_error = ""
            if image_gen_payload and isinstance(image_gen_payload.get("images"), list):
                try:
                    images = image_gen_payload.get("images") or []
                    first = images[0] if images else None
                    b64 = (first or {}).get("base64") if isinstance(first, dict) else None
                    file_path = (first or {}).get("file_path") if isinstance(first, dict) else None
                    
                    image_bytes = None
                    if isinstance(file_path, str) and file_path.strip():
                        # Priority 1: file path (shared volume)
                        try:
                            with open(file_path.strip(), "rb") as f:
                                image_bytes = f.read()
                        except Exception as e:
                            image_send_error = f"读取文件失败: {e}"
                    elif isinstance(b64, str) and b64.strip():
                        # Priority 2: base64 payload
                        try:
                            image_bytes = base64.b64decode(b64)
                        except Exception as e:
                            image_send_error = f"Base64解码失败: {e}"
                    else:
                        image_send_error = "无有效图片数据 (base64/file_path)"

                    if image_bytes:
                        media_id = await self.card_helper.upload_media(
                            image_bytes,
                            filetype="image",
                            filename="image.png",
                            mimetype="image/png",
                        )
                        if media_id:
                            msg_param = (DINGTALK_IMAGE_MSG_PARAM_TEMPLATE or "").replace(
                                "{mediaId}",
                                media_id,
                            )
                            if incoming_message.conversation_type == "2":
                                sent_image_ok = await self.card_helper.send_group_message(
                                    incoming_message.conversation_id,
                                    DINGTALK_IMAGE_MSG_KEY,
                                    msg_param,
                                )
                            else:
                                sent_image_ok = await self.card_helper.send_private_chat_message(
                                    incoming_message.conversation_id,
                                    DINGTALK_IMAGE_MSG_KEY,
                                    msg_param,
                                )
                        else:
                            image_send_error = "upload_media 返回为空"
                    else:
                        image_send_error = "images[0].base64 为空"
                except Exception as e:
                    image_send_error = str(e)

                # Avoid storing huge base64 blocks in history/UI.
                if cleaned_text:
                    clean_response = cleaned_text
                if sent_image_ok:
                    clean_response = (clean_response + "\n\n[已发送图片]").strip()
                else:
                    clean_response = (clean_response + f"\n\n[图片发送失败] {image_send_error}").strip()

            card_response = clean_response
            history_response = clean_response
            if ENABLE_BQB and not use_openclaw_backend and not image_gen_payload:
                bqb_res = await resolve_bqb_tags(
                    clean_response,
                    user_content=raw_user_content,
                    card_helper=self.card_helper,
                    session_key=session_key,
                )
                card_response = bqb_res.card_text
                history_response = bqb_res.history_text
                if clean_response and not card_response:
                    # 模型仅输出了表情包标签但被节流或上传失败剥空时给轻量占位，防空白卡片与空历史
                    card_response = "🙂"
                    history_response = "🙂"

            card_response, _ = resolve_mentions(card_response, dws_bundle.members, card=True)
            history_response, _ = resolve_mentions(history_response, dws_bundle.members)
            if generated_media:
                card_response += "\n\n" + "\n\n".join(f"![生成图片{index}]({media})" for index, media in enumerate(generated_media, 1))
            if image_tool_failed:
                failure_text = "图片生成、修改或上传失败，请稍后重试。"
                card_response = (card_response + "\n\n" + failure_text) if generated_media else failure_text

            if AI_BACKEND in {"gemini", "openrouter"} and usage_info and usage_info.get("thinking_level"):
                thinking_level = usage_info["thinking_level"]

            # 构建状态栏：只有 thinking 时才显示摘要，避免重复显示内容
            status_text = ""
            if full_thinking:
                # 截取 thinking 前 80 个字符作为摘要
                thinking_brief = full_thinking[:80].replace("\n", " ").strip()
                if len(full_thinking) > 80:
                    thinking_brief += "..."
                status_text = f"<font color='#aaaaaa' size='2'>🧠 {thinking_brief}</font>"
            # 没有 thinking 时不显示摘要，避免与主内容重复

            # 显示模型、thinking level 和联网状态
            # Gateway 返回的 model: Gemini 返回实际模型名，OpenClaw 固定返回 "openclaw"
            # OpenClaw 模式不显示模型名（因为返回的是 agent ID，不是实际模型）
            from app.ai.backend import should_show_search_icon
            if AI_BACKEND == "openclaw":
                search_icon = "🌐" if should_show_search_icon(search_info) else ""
                status_text += f"\n\n<font color='#808080' size='2'>🧠 {thinking_level} {search_icon}</font>"
            else:
                model_status = _build_model_status(usage_info, target_model)
                search_icon = "🌐" if should_show_search_icon(search_info) else ""
                # 显示真实下发温度 + top_p，⚙️ 标记手动设置
                _display_temp = final_temp if 'final_temp' in dir() else temperature
                _temp_marker = "⚙️" if (override_rec and override_rec.get("temperature") is not None) else ""
                if override_rec and override_rec.get("top_p") is not None:
                    _top_p_part = f" | top_p={final_top_p:.2f}⚙️"
                else:
                    _top_p_part = " | top_p=default"
                status_text += f"\n\n<font color='#808080' size='2'>{model_status} | 🧠 {thinking_level} | t={_display_temp:.1f}{_temp_marker}{_top_p_part} {search_icon}</font>"

            final_content = card_response
            card_body_draft = None if image_tools_used else prepare_card_body(
                corp_id=dws_bundle.corp_id, conversation_id=conversation_id,
                sender_id=dws_bundle.bot_sender_id,
                out_track_id=out_track_id, body=history_response,
            )
            if card_body_draft is not None:
                status_text += f"\n\n<font color='#aaaaaa' size='2'>{card_body_draft.footer}</font>"

            # Soul 自主进化（异步后台，不阻塞响应）
            try:
                asyncio.create_task(_maybe_evolve_soul(conversation_id, messages_raw, history_response))
            except Exception as error:
                print(f"⚠️ [Soul进化] 调度失败: {safe_error_summary(error, 'soul')}")
            
            stream_final_ok = await self.card_helper.stream_update(
                out_track_id,
                final_content,
                is_finalize=True,
                content_key="msgContent"
            )
            if image_tools_used and stream_final_ok is False:
                raise RuntimeError("钉钉卡片更新失败")
            
            update_data = {
                "msgTitle": {"gemini": "Gem AI", "openclaw": "Claw AI", "openai": "AI"}.get(AI_BACKEND, "AI"),
                "thinkingText": "",
                "msgContent": final_content,
                "isError": "true" if image_tool_failed else "false",
                "statusText": status_text,
                "msgButtons": [],
                "flowStatus": "3",
                "config": {"autoLayout": True}
            }
            print(f"🔄 正在全量更新卡片: keys={list(update_data.keys())}")

            success = await self.card_helper.update_card(out_track_id, update_data)
            final_status_written = bool(success)
            
            if not success:
                print("⚠️ 全量更新失败，尝试将状态栏追加到正文")
                if status_text:
                    final_content += "\n\n---\n" + status_text
                
                fallback_success = await self.card_helper.stream_update(
                    out_track_id,
                    final_content,
                    is_finalize=True,
                    content_key="msgContent"
                )
                success = bool(fallback_success)

            if success and card_body_draft is not None:
                await confirm_card_body(card_body_draft)
            
            print(f"✅ [DingTalk Stream] AI 卡片流式响应完成")

        except asyncio.CancelledError:
            if image_tools_used:
                image_cancelled = True
                await _finalize_cancelled_image(self.card_helper, out_track_id, "图片处理已取消")
            raise
        except Exception as error:
            error_msg = f"系统异常: {safe_error_summary(error, 'provider')}"
            print(f"💥 {error_msg}")
            try:
                await self.card_helper.stream_update(
                    out_track_id,
                    f"💥 **系统异常**\n\n{error_msg}",
                    is_finalize=True,
                    content_key="msgContent"
                )
            except:
                pass
        finally:
            stop_typing.set()
            try:
                if typing_task:
                    try:
                        await asyncio.wait_for(asyncio.shield(typing_task), timeout=1.0)
                    except Exception:
                        pass
            finally:
                # 成功卡片保留正式状态栏；取消动画等待也必须尝试清理未完成状态。
                if not final_status_written and not image_cancelled:
                    try:
                        await self.card_helper.stream_update(
                            out_track_id,
                            "",
                            is_finalize=False,
                            is_full=True,
                            content_key="statusText",
                        )
                    except Exception:
                        pass

    async def process_buffered_messages(self, buffer_key):
        try:
            await asyncio.sleep(2.0)
        except asyncio.CancelledError:
            print(f"⏹️ 定时器被取消（缓冲 {buffer_key[-8:]}），消息已合并到新缓冲区")
            return

        pending = message_buffer.get(buffer_key)
        if pending is None:
            return
        conversation_id = pending["incoming_message"].conversation_id or buffer_key
        conversation_lock = self.proactive_conversation_lock(conversation_id)

        # 缓冲仍按用户合并；处理按机器人和会话串行，拿锁后才读取上下文。
        async with conversation_lock:
            # 再次检查，防止在等待锁期间被其他任务处理
            if buffer_key not in message_buffer:
                print(f"⚠️ 缓冲区已被其他任务处理: {buffer_key[-8:]}")
                return

            # 标记正在处理
            processing_sessions.add(buffer_key)

            try:
                data = message_buffer.pop(buffer_key)
                content_list = data["content"]
                image_list = data["images"]
                incoming_message = data["incoming_message"]
                incoming_messages = data.get("incoming_messages") or [incoming_message]
                message_ids = data.get("message_ids") or (
                    [incoming_message.message_id]
                    if getattr(incoming_message, "message_id", None)
                    else []
                )
                at_user_ids = data["at_user_ids"]

                full_content = "\n".join(content_list)

                print(f"📦 [Buffer] 合并了 {len(content_list)} 条消息 (用户: {incoming_message.sender_nick}): {content_list}")

                # 如果只有图片没有文字，使用默认提示
                if not full_content and image_list:
                    full_content = "请详细描述这张图片的内容，包括主要元素、场景、文字等信息。"

                sender_nick = incoming_message.sender_nick or "User"
                history_content = full_content
                if image_list:
                    history_content += f" [图片x{len(image_list)}]"

                # 获取群信息 (只获取群名，优先使用缓存)
                group_info = None
                if incoming_message.conversation_type == '2':  # 群聊
                    group_name = await get_cached_group_info(
                        self.card_helper,
                        incoming_message.conversation_id,
                        incoming_message
                    )

                    if group_name:
                        group_info = {'name': group_name}

                # 不再提前保存用户消息，延迟到 AI 回复后保存（避免历史记录中包含当前正在处理的消息）
                print(f"📥 [DingTalk Stream] 处理合并消息: {history_content} (User: {sender_nick})")

                await self.handle_ai_stream(
                    incoming_message,
                    full_content,
                    incoming_message.conversation_id,
                    at_user_ids,
                    image_list,
                    group_info,
                    buffered_context=BufferedTurnContext(incoming_messages, message_ids, at_user_ids, group_info),
                )
            finally:
                # 清除正在处理标记
                processing_sessions.discard(buffer_key)

    async def _sync_dws_for_command(self, incoming_message, conversation_id: str, session_key: str, pull_group_messages: bool = False) -> bool:
        expected = [DWS_EXPECTED_CORP_ID, getattr(incoming_message, "chatbot_corp_id", "")]
        corp = await check_dws_corp_access(expected_corp_ids=expected)
        if corp.corp_mismatch_error:
            self.reply_markdown("dws 企业不一致错误", corp.corp_mismatch_error, incoming_message)
            return False
        return True

    async def _read_dws_command_history(self, incoming_message, conversation_id, session_key, *, resume=False):
        from app.clear_cutoff import get_cutoff
        bundle = await fetch_dws_context_bundle(
            conversation_id=conversation_id,
            is_group=getattr(incoming_message, "conversation_type", None) == "2",
            incoming_messages=[incoming_message],
            current_message_ids=[getattr(incoming_message, "message_id", "") or ""],
            raw_user_content="", history_messages=[],
            cutoff_at=None if resume else get_cutoff(session_key), dws_only=True,
            use_history_cache_anchor=False,
        )
        error = bundle.corp_mismatch_error or bundle.context_error
        if error:
            self.reply_markdown("dws 会话读取失败", error, incoming_message)
            return None
        return bundle.merged_history

    async def process(self, callback: dingtalk_stream.CallbackMessage):
        try:
            incoming_message = dingtalk_stream.ChatbotMessage.from_dict(callback.data)

            # 消息去重：检查是否已处理过此消息
            message_id = incoming_message.message_id
            print(f"🔍 [去重调试] message_id={message_id}, type={type(message_id)}")
            if message_id and _is_message_processed(message_id):
                print(f"⚠️ [去重] 消息已处理过，跳过: {message_id}")
                return AckMessage.STATUS_OK, 'OK'
            elif message_id:
                print(f"✅ [去重] 新消息，已加入缓存: {message_id}")
            else:
                print(f"⚠️ [去重警告] message_id 为空，无法去重！")

            msg_type = incoming_message.message_type
            content = ""
            image_data_list = [] 
            file_bytes = None
            file_name = ""
            
            if msg_type == "text":
                content = incoming_message.text.content.strip()
            elif msg_type == "picture":
                download_code = incoming_message.image_content.download_code
                print(f"📥 收到图片消息，正在下载... Code: {download_code}")
                img_data = await self.card_helper.download_file(download_code)
                if img_data:
                    print(f"✅ 图片下载成功，大小: {len(img_data)} bytes")
                    image_data_list.append(img_data)
                    content = "请详细描述这张图片的内容，包括主要元素、场景、文字等信息。"
                else:
                    content = "[图片下载失败]"
            elif msg_type == "richText":
                rich_list = incoming_message.rich_text_content.rich_text_list
                print(f"📥 收到富文本消息，包含 {len(rich_list)} 个元素") 
                for item in rich_list:
                    if "text" in item:
                        content += item["text"]
                    if "downloadCode" in item: 
                        download_code = item["downloadCode"]
                        print(f"📥 收到富文本图片，正在下载... Code: {download_code}")
                        img_data = await self.card_helper.download_file(download_code)
                        if img_data:
                            print(f"✅ 图片下载成功")
                            image_data_list.append(img_data)
                        await asyncio.sleep(0.5)
            elif msg_type in {"audio", "file"}:
                # Deprecated：语音 / 直接文件消息仍保留旧 OpenClaw Tools 入口，尚未迁移至 dws。
                # dingtalk_stream SDK 未内置解析 audio/file，content 会落在 extensions["content"]
                raw_content = incoming_message.extensions.get("content")
                if not isinstance(raw_content, dict):
                    raw_content = {}
                download_code = (
                    raw_content.get("downloadCode")
                    or raw_content.get("download_code")
                    or raw_content.get("download_code".title())
                )
                file_name = (
                    raw_content.get("fileName")
                    or raw_content.get("filename")
                    or raw_content.get("name")
                    or msg_type
                )
                if download_code:
                    print(f"📥 收到 {msg_type} 消息，正在下载... Code: {download_code}")
                    file_bytes = await self.card_helper.download_file(download_code)
                if not file_bytes:
                    content = f"[{msg_type} 下载失败]"
                else:
                    # 优先通过 OpenClaw Tools 做 ASR/文件摘要（不依赖 chat prompt）
                    if msg_type == "audio":
                        tool_res = await invoke_tool(
                            tools_url=OPENCLAW_TOOLS_URL,
                            token=OPENCLAW_TOOLS_TOKEN,
                            tool_name=OPENCLAW_ASR_TOOL_NAME,
                            arguments=build_asr_arguments(file_bytes, filename=file_name or "audio"),
                            session_key=f"dingtalk:{incoming_message.conversation_id}:{incoming_message.sender_id}",
                        )
                        result_obj = tool_res.get("result") if isinstance(tool_res, dict) else None
                        if isinstance(result_obj, dict):
                            transcript = result_obj.get("text") or result_obj.get("content")
                        elif isinstance(result_obj, str):
                            transcript = result_obj
                        else:
                            transcript = tool_res.get("text") if isinstance(tool_res, dict) else None
                        content = (transcript or "").strip() or "语音已收到，但转写失败，请稍后重试。"
                    else:
                        tool_res = await invoke_tool(
                            tools_url=OPENCLAW_TOOLS_URL,
                            token=OPENCLAW_TOOLS_TOKEN,
                            tool_name=OPENCLAW_FILE_TOOL_NAME,
                            arguments=build_file_arguments(file_bytes, filename=file_name or "file"),
                            session_key=f"dingtalk:{incoming_message.conversation_id}:{incoming_message.sender_id}",
                        )
                        result_obj = tool_res.get("result") if isinstance(tool_res, dict) else None
                        if isinstance(result_obj, dict):
                            summary = result_obj.get("summary") or result_obj.get("text") or result_obj.get("content")
                        elif isinstance(result_obj, str):
                            summary = result_obj
                        else:
                            summary = tool_res.get("summary") if isinstance(tool_res, dict) else None
                        content = (summary or "").strip() or f"已收到文件：{file_name}，但解析失败，请稍后重试。"
            
            content = content.strip()
            if not content and not image_data_list:
                if msg_type in {"text", "richText"} and incoming_message.is_in_at_list:
                    content = ("用户本轮只 @ 了你，没有附加文字。请根据当前可见的群聊上下文自然接话，"
                               "优先回应最近尚未解决的问题或被引用的消息；如果没有足够上下文，简短询问用户需要什么帮助。"
                               "不要猜测已清空或未读取到的内容。")
                else:
                    return AckMessage.STATUS_OK, 'OK'

            sender_id = incoming_message.sender_staff_id or incoming_message.sender_id
            conversation_id = incoming_message.conversation_id
            session_key = get_session_key(conversation_id, sender_id)
            # 缓冲区使用独立的 key（含 sender_id），避免群聊中不同用户的消息被合并
            buffer_key = f"{session_key}_{sender_id}"

            should_reply = False
            if incoming_message.conversation_type == '1': 
                should_reply = True
            elif incoming_message.is_in_at_list: 
                should_reply = True
            
            if not should_reply:
                return AckMessage.STATUS_OK, 'OK'

            at_users = incoming_message.at_users or []
            at_user_ids = []
            for user in at_users:
                if hasattr(user, 'dingtalk_id'):
                    at_user_ids.append(user.dingtalk_id)
                elif hasattr(user, 'staff_id'):
                    at_user_ids.append(user.staff_id)
                elif isinstance(user, dict):
                    at_user_ids.append(user.get('dingtalkId'))
            if sender_id and sender_id not in at_user_ids:
                at_user_ids.append(sender_id)

            is_guarded_command = (content in {"/since", "/resume", "/clear", "清空上下文", "🧹 清空记忆", "/stats", "📊 统计", "/soul"}
                                  or content.startswith(("/soul ", "/temp", "/top_p", "/sample")))
            if is_guarded_command:
                pull_group_messages = content in {"/since", "/resume", "/soul evolve"}
                if not await self._sync_dws_for_command(incoming_message, conversation_id, session_key, pull_group_messages=pull_group_messages):
                    return AckMessage.STATUS_OK, 'OK'

            if content == "/help":
                from app.help_text import render_help
                self.reply_markdown("命令帮助", render_help(), incoming_message)
                return AckMessage.STATUS_OK, 'OK'

            if content == "/since":
                from app.context_inspector import render_since
                history = await self._read_dws_command_history(incoming_message, conversation_id, session_key)
                if history is not None:
                    self.reply_markdown("上下文起点", render_since(session_key, history=history), incoming_message)
                return AckMessage.STATUS_OK, 'OK'

            if content == "/resume":
                from app.clear_cutoff import reset_cutoff
                from app.config import MAX_HISTORY_LENGTH
                history = await self._read_dws_command_history(incoming_message, conversation_id, session_key, resume=True)
                if history is None:
                    return AckMessage.STATUS_OK, 'OK'
                reset_cutoff(session_key)
                # 此时已无 cutoff，读到的是全部可见历史；提取最早时间戳告诉用户
                first_ts = next((m.get("timestamp") for m in history if m.get("timestamp")), None)
                if first_ts:
                    msg = (f"♻️ 已恢复 {BOT_ID} 的 dws 近期上下文\n"
                           f"现在最早可见: `{first_ts}`（共 {len(history)} 条）")
                else:
                    msg = f"♻️ 已恢复 {BOT_ID} 的完整上下文\n暂无任何历史消息"
                self.reply_markdown("系统提示", msg, incoming_message)
                return AckMessage.STATUS_OK, 'OK'

            if content == "/clear" or content == "清空上下文" or content == "🧹 清空记忆":
                # 软清空：仅当前 agent 看不到 cutoff 之前的历史；其他 agent 不受影响
                from app.clear_cutoff import set_cutoff
                _sender_nick = incoming_message.sender_nick or "User"
                _sender_id = sender_id or "?"
                cutoff_at = set_cutoff(session_key, set_by=_sender_id, set_by_nick=_sender_nick)
                self.reply_markdown(
                    "系统提示",
                    f"🧹 已重置我（{BOT_ID}）的上下文起始点为 `{cutoff_at}`\n"
                    f"——之后只读取此时间之后的消息，其他 agent 的上下文不受影响。",
                    incoming_message,
                )
                return AckMessage.STATUS_OK, 'OK'

            # 查看统计命令
            if content == "/stats" or content == "📊 统计":
                if USE_STATS:
                    await self._show_stats(incoming_message, session_key, sender_id)
                else:
                    self.reply_markdown("系统提示", "⚠️ 统计功能不可用", incoming_message)
                return AckMessage.STATUS_OK, 'OK'

            # Soul 管理命令
            if content == "/soul" or content.startswith("/soul "):
                if incoming_message.conversation_type != '2':
                    self.reply_markdown("系统提示", "⚠️ Soul 配置仅支持群聊", incoming_message)
                    return AckMessage.STATUS_OK, 'OK'
                # /soul evolve 需要异步处理
                if content.strip() == "/soul evolve":
                    if not _is_soul_admin(sender_id or ""):
                        self.reply_markdown("Soul", "⚠️ 仅管理员可触发手动进化", incoming_message)
                        return AckMessage.STATUS_OK, 'OK'
                    self.reply_markdown("Soul", "🧬 正在进化中...", incoming_message)
                    old_soul = _load_soul(conversation_id)
                    # 重置冷却，加载历史（按 cutoff 过滤，与主 AI 流一致）
                    _evolve_timestamps.pop(conversation_id, None)
                    history = await self._read_dws_command_history(incoming_message, conversation_id, session_key)
                    if history is None:
                        return AckMessage.STATUS_OK, 'OK'
                    await _maybe_evolve_soul(conversation_id, history, "")
                    new_soul = _load_soul(conversation_id)
                    if new_soul.strip() != old_soul.strip():
                        self.reply_markdown("Soul 进化完成", f"🧬 新 Soul:\n\n{new_soul}", incoming_message)
                    else:
                        self.reply_markdown("Soul", "🧬 模型认为当前 Soul 不需要改变", incoming_message)
                else:
                    _handle_soul_command(self, incoming_message, conversation_id, content, sender_id=sender_id or "")
                return AckMessage.STATUS_OK, 'OK'

            # 手动采样覆盖命令 /temp /top_p /sample (D.4)
            if content.startswith("/temp") or content.startswith("/top_p") or content.startswith("/sample"):
                from app.sample_override import (
                    get_override, set_override, reset_override,
                    validate_temperature, validate_top_p,
                )
                from app.sample_override_help import render_temp_status, render_top_p_status, render_sample_status

                c = content.strip()
                _sender_nick = incoming_message.sender_nick or "User"
                _sender_id = sender_id or "?"

                if c == "/temp":
                    self.reply_markdown("Temperature", render_temp_status(get_override(session_key)), incoming_message)
                    return AckMessage.STATUS_OK, 'OK'
                if c.startswith("/temp "):
                    arg = c[6:].strip()
                    if arg == "reset":
                        reset_override(session_key, what="temperature")
                        self.reply_markdown("Temperature", "🌡️ 已清除手动温度，回归路由自动", incoming_message)
                        return AckMessage.STATUS_OK, 'OK'
                    ok, err = validate_temperature(arg)
                    if not ok:
                        self.reply_markdown("Temperature", f"❌ {err}", incoming_message)
                        return AckMessage.STATUS_OK, 'OK'
                    set_override(session_key, temperature=float(arg), set_by=_sender_id, set_by_nick=_sender_nick)
                    self.reply_markdown("Temperature", f"🌡️ 温度已设置为 {arg}（24h 后自动失效）", incoming_message)
                    return AckMessage.STATUS_OK, 'OK'

                if c == "/top_p":
                    self.reply_markdown("Top-P", render_top_p_status(get_override(session_key)), incoming_message)
                    return AckMessage.STATUS_OK, 'OK'
                if c.startswith("/top_p "):
                    arg = c[7:].strip()
                    if arg == "reset":
                        reset_override(session_key, what="top_p")
                        self.reply_markdown("Top-P", "🎯 已清除手动 top_p", incoming_message)
                        return AckMessage.STATUS_OK, 'OK'
                    ok, err = validate_top_p(arg)
                    if not ok:
                        self.reply_markdown("Top-P", f"❌ {err}", incoming_message)
                        return AckMessage.STATUS_OK, 'OK'
                    set_override(session_key, top_p=float(arg), set_by=_sender_id, set_by_nick=_sender_nick)
                    self.reply_markdown("Top-P", f"🎯 top_p 已设置为 {arg}", incoming_message)
                    return AckMessage.STATUS_OK, 'OK'

                if c == "/sample":
                    self.reply_markdown("采样配置", render_sample_status(get_override(session_key)), incoming_message)
                    return AckMessage.STATUS_OK, 'OK'
                if c in ("/sample reset", "/sample reset all"):
                    reset_override(session_key, what="all")
                    self.reply_markdown("采样配置", "⚙️ 已清空所有手动采样设置", incoming_message)
                    return AckMessage.STATUS_OK, 'OK'
                if c == "/sample reset temp":
                    reset_override(session_key, what="temperature")
                    self.reply_markdown("采样配置", "🌡️ 已清除手动温度", incoming_message)
                    return AckMessage.STATUS_OK, 'OK'
                if c == "/sample reset top_p":
                    reset_override(session_key, what="top_p")
                    self.reply_markdown("采样配置", "🎯 已清除手动 top_p", incoming_message)
                    return AckMessage.STATUS_OK, 'OK'

            # 消息缓冲逻辑 (使用 buffer_key 隔离不同用户)
            if buffer_key in message_buffer:
                # 已有缓冲区: 取消旧 timer，追加新消息
                existing_timer = message_buffer[buffer_key].get("timer")
                if existing_timer is not None:
                    existing_timer.cancel()
            else:
                # 新建缓冲区
                message_buffer[buffer_key] = {
                    "content": [],
                    "images": [],
                    "incoming_message": incoming_message,
                    "incoming_messages": [],
                    "message_ids": [],
                    "at_user_ids": at_user_ids,
                    "timer": None
                }

            # 追加消息内容
            if content:
                message_buffer[buffer_key]["content"].append(content)
            if image_data_list:
                message_buffer[buffer_key]["images"].extend(image_data_list)

            # 更新元数据 (保留整个 2s 窗口内的消息对象与 message_id 列表，防丢失首条消息上的引用标记或漏去重)
            message_buffer[buffer_key]["incoming_message"] = incoming_message
            message_buffer[buffer_key]["incoming_messages"].append(incoming_message)
            if message_id and message_id not in message_buffer[buffer_key]["message_ids"]:
                message_buffer[buffer_key]["message_ids"].append(message_id)
            message_buffer[buffer_key]["at_user_ids"] = at_user_ids

            # 启动/重启计时器
            task = asyncio.create_task(self.process_buffered_messages(buffer_key))
            message_buffer[buffer_key]["timer"] = task

        except Exception as e:
            print(f"💥 [DingTalk Stream] Process 异常: {e}")

        return AckMessage.STATUS_OK, 'OK'
