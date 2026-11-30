"""扣费解析（P30）。

上游（WorkBuddy / copilot.tencent.com）在响应里带 `usage.credit` 表示这次真实扣了多少积分。
这是唯一可信的「花了多少钱」来源（P10 定的红线：拿不到就记 NULL，不许用 token 估算冒充）。

两种形态都要能取：
- 非流式：整只响应体 `{"usage": {"credit": 0.02, ...}}`
- 流式：最后一帧 `data: {"choices":[...], "usage": {"credit": 0.02, ...}}`

原来这段逻辑只在 `workbuddy_upstream` 里，且流式路径压根没接，导致 Chatbox / Codex /
手机 App（全是 stream=true）100% 记不到金额。抽出来给两个入口共用。
"""
from __future__ import annotations

import json
from typing import Any


def credit_from_usage(usage: Any) -> float | None:
    """从 usage 里取 credit；没有/不是数字就返回 None（未知，不猜）。"""
    if not isinstance(usage, dict):
        return None
    value = usage.get("credit")
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def credit_from_sse_chunk(chunk: str) -> float | None:
    """从一帧 SSE 文本里取 `usage.credit`。

    先按字面量粗筛再解析：一场对话几十上百帧，逐帧 json.loads 没必要；
    但粗筛必须落在 `"usage"` 这个键上，避免正文里出现 "usage" 字样时误判。
    """
    text = chunk.strip()
    if not text.startswith("data:") or '"usage"' not in text:
        return None
    body = text[5:].strip()
    if not body or body == "[DONE]":
        return None
    try:
        obj = json.loads(body)
    except Exception:  # noqa: BLE001  半帧/坏帧一律当没有
        return None
    if not isinstance(obj, dict):
        return None
    return credit_from_usage(obj.get("usage"))


def prompt_tokens_from_usage(usage: Any) -> int | None:
    """从 usage 里取**真实**输入 token 数。

    P41：这个值是价格曲线的数据源——上游按输入 token 计费，只有真实
    prompt_tokens 才能把 (tokens, credit) 对上号。用估算值会把估算误差
    固化进曲线，越用越偏。
    """
    if not isinstance(usage, dict):
        return None
    for key in ("prompt_tokens", "input_tokens"):
        value = usage.get(key)
        if value is None:
            continue
        try:
            return int(value)
        except (TypeError, ValueError):
            continue
    return None


def prompt_tokens_from_sse_chunk(chunk: str) -> int | None:
    """从一帧 SSE 文本里取真实输入 token 数。"""
    text = chunk.strip()
    if not text.startswith("data:") or '"usage"' not in text:
        return None
    body = text[5:].strip()
    if not body or body == "[DONE]":
        return None
    try:
        obj = json.loads(body)
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(obj, dict):
        return None
    return prompt_tokens_from_usage(obj.get("usage"))


def cached_tokens_from_usage(usage: Any) -> int | None:
    """从 usage 取本次命中 prompt cache 的输入 token 数（R2.75）。

    上游 WorkBuddy 在 `usage.prompt_tokens_details.cached_tokens` 给出命中数，
    也在 `usage.prompt_cache_hit_tokens` 平铺给同一值。取不到返回 None（未知，
    不猜 0）——0 是真实观测「没命中」，None 是「上游没给这个字段」，语义不同。

    用途：让后台日志能看到缓存是否命中（亲和 + 固定会话头的收益证据）。
    注意：当前主流模型 hy4flash-free credit 恒 0，缓存命中省的是上游算力/延迟，
    不是积分——展示层 tooltip 必须说清，别误导成「命中=省钱」。
    """
    if not isinstance(usage, dict):
        return None
    details = usage.get("prompt_tokens_details")
    if isinstance(details, dict):
        value = details.get("cached_tokens")
        if value is not None:
            try:
                return int(value)
            except (TypeError, ValueError):
                pass
    for key in ("prompt_cache_hit_tokens", "cache_read_input_tokens", "cached_tokens"):
        value = usage.get(key)
        if value is not None:
            try:
                return int(value)
            except (TypeError, ValueError):
                continue
    return None


def cached_tokens_from_sse_chunk(chunk: str) -> int | None:
    """从一帧 SSE 文本里取 cached_tokens（流式路径用）。"""
    text = chunk.strip()
    if not text.startswith("data:") or '"usage"' not in text:
        return None
    body = text[5:].strip()
    if not body or body == "[DONE]":
        return None
    try:
        obj = json.loads(body)
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(obj, dict):
        return None
    return cached_tokens_from_usage(obj.get("usage"))


def chunk_has_finish_reason(chunk: str) -> bool:
    """这一帧是否带非空的 `finish_reason`（上游标记「内容已完整吐出」）。

    R2.40 断流误报修复：上游在内容全部发完后、收尾帧 [DONE] 之前偶尔
    TCP reset。此时内容其实完整，但网关只认异常就报错，客户端既显示完整
    回答又弹「自定义模型出现错误」。finish_reason 是 OpenAI 规范里内容
    结束的明确信号（stop / tool_calls / length），收到它就说明内容吐完了。

    finish_reason=null 或没有这个字段 = 内容还没结束（或泛化模型不发），
    不能据此判定完整——断流时仍要报错，避免把半截回答当成功。
    """
    text = chunk.strip()
    if not text.startswith("data:") or '"finish_reason"' not in text:
        return False
    body = text[5:].strip()
    if not body or body == "[DONE]":
        return False
    try:
        obj = json.loads(body)
    except Exception:  # noqa: BLE001  半帧/坏帧一律当没结束
        return False
    if not isinstance(obj, dict):
        return False
    choices = obj.get("choices")
    if not isinstance(choices, list):
        return False
    for choice in choices:
        if not isinstance(choice, dict):
            continue
        reason = choice.get("finish_reason")
        # 非 None、非空字符串即视为内容结束（stop / tool_calls / length 等）。
        if reason:
            return True
    return False


def chunk_diag_label(chunk: str) -> str:
    """把一帧压成短标签，供断流诊断日志用（R2.48，只观测不改判据）。

    目的：断流时搞清楚上游到底断在哪一环——正文帧 / finish_reason / usage /
    [DONE] / 心跳 / 坏帧。仅用于日志，绝不参与成功/失败判定。
    """
    text = chunk.strip()
    if not text:
        return "empty"
    if text.startswith(":"):
        return "heartbeat"
    if "[DONE]" in text:
        return "done"
    if not text.startswith("data:"):
        return "other"
    body = text[5:].strip()
    if not body:
        return "no-body"
    try:
        obj = json.loads(body)
    except Exception:  # noqa: BLE001
        return "bad-json"
    if not isinstance(obj, dict):
        return "not-dict"
    parts: list[str] = []
    if "usage" in obj:
        parts.append("usage")
    choices = obj.get("choices")
    reasons: list[str] = []
    has_content = False
    has_tool = False
    has_reasoning = False
    if isinstance(choices, list):
        for choice in choices:
            if not isinstance(choice, dict):
                continue
            reason = choice.get("finish_reason")
            if reason:
                reasons.append(str(reason))
            delta = choice.get("delta") or choice.get("message") or {}
            if isinstance(delta, dict):
                if delta.get("content"):
                    has_content = True
                if delta.get("tool_calls"):
                    has_tool = True
                if delta.get("reasoning_content"):
                    has_reasoning = True
    if has_content:
        parts.append("content")
    if has_reasoning:
        parts.append("reason")
    if has_tool:
        parts.append("tool")
    if reasons:
        parts.append("finish=" + ",".join(reasons))
    elif '"finish_reason"' in body:
        parts.append("finish=empty")
    return "+".join(parts) if parts else "frame"


def chunk_content_len(chunk: str) -> int:
    """这一帧真正的 `delta.content` 字符数（R2.51 诊断，只观测）。

    刻意不计 reasoning_content：上游在正文吐完后会发大量 `content:""` 但
    `reasoning_content` 有值的空壳帧，诊断要区分「正文是否已吐完」不能算它们。
    仅用于日志定位断点，绝不参与成功/失败判定。
    """
    text = chunk.strip()
    if not text.startswith("data:") or "[DONE]" in text:
        return 0
    body = text[5:].strip()
    try:
        obj = json.loads(body)
    except Exception:  # noqa: BLE001
        return 0
    if not isinstance(obj, dict):
        return 0
    choices = obj.get("choices")
    if not isinstance(choices, list):
        return 0
    total = 0
    for choice in choices:
        if not isinstance(choice, dict):
            continue
        delta = choice.get("delta") or choice.get("message") or {}
        if isinstance(delta, dict):
            content = delta.get("content")
            if isinstance(content, str):
                total += len(content)
    return total


def chunk_reasoning_len(chunk: str) -> int:
    """这一帧 `delta.reasoning_content` 字符数（R2.55 诊断，只观测）。

    hy4flash-free 等带思考模型会先吐几百帧 reasoning_content 再吐正文；此前
    诊断不识别它，全被压成 `usage+finish=empty`，导致 `total=731 content_chars=0`
    分不清是「思考吐一半断」还是「空转断」。仅用于日志定位断点，绝不参与判定。
    """
    text = chunk.strip()
    if not text.startswith("data:") or "[DONE]" in text:
        return 0
    body = text[5:].strip()
    try:
        obj = json.loads(body)
    except Exception:  # noqa: BLE001
        return 0
    if not isinstance(obj, dict):
        return 0
    choices = obj.get("choices")
    if not isinstance(choices, list):
        return 0
    total = 0
    for choice in choices:
        if not isinstance(choice, dict):
            continue
        delta = choice.get("delta") or choice.get("message") or {}
        if isinstance(delta, dict):
            reason = delta.get("reasoning_content")
            if isinstance(reason, str):
                total += len(reason)
    return total


def chunk_has_content(chunk: str) -> bool:
    """这一帧是否含**实质产出**（content / reasoning_content / tool_calls）。

    R2.77：换号重试的 `produced` 判据专用。此前 app.py 无条件把任何帧都算
    "已产出"，而 `:heartbeat` 心跳帧（R2.17 透传）也是一帧——上游在预热阶段
    发个心跳就 reset 时，心跳把 produced 置成 True，导致换号重试被跳过直接
    报错（48h 102 条断流里 79 条首帧就是心跳）。

    判据口径：只有正文 / 思考链 / 工具调用算"已吐给客户端，收不回来"；
    心跳、纯 usage、finish-only、[DONE] 都不算——这些帧出现后再断流，
    客户端还没看到任何实质内容，可以安全换号重试。

    保持红线：**真吐了内容（含思考链）再断流仍不算可换号**——半截内容收不回来，
    换号只会拼出两段不相干的回答。
    """
    text = chunk.strip()
    if not text.startswith("data:") or "[DONE]" in text:
        return False
    body = text[5:].strip()
    try:
        obj = json.loads(body)
    except Exception:  # noqa: BLE001
        return False
    if not isinstance(obj, dict):
        return False
    choices = obj.get("choices")
    if not isinstance(choices, list):
        return False
    for choice in choices:
        if not isinstance(choice, dict):
            continue
        delta = choice.get("delta") or choice.get("message") or {}
        if not isinstance(delta, dict):
            continue
        content = delta.get("content")
        if isinstance(content, str) and content:
            return True
        reason = delta.get("reasoning_content")
        if isinstance(reason, str) and reason:
            return True
        if delta.get("tool_calls"):
            return True
    return False
