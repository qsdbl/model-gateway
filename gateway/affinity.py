"""账号亲和（R2.65）：同一会话的请求固定走同一账号，保住上游 prompt cache。

背景：WorkBuddy 上游的 prompt_cache_key = ``gateway:{账号 uid}``，换账号 = 换 cache key，
上一轮的上下文缓存全部作废。失败请求本来就发生在同一账号同一时刻，亲和救不了失败率，
但它能让**连续成功的同一会话**始终命中同一账号的缓存，省 token、也省时间。

设计（用户 2026-11-29 拍板）：
- 默认开启；路由 tab 一个开关控制（写 routes.json 顶层 `session_affinity`）。
- 会话键**优先取客户端显式给的会话 id**（header / body），没有才退回 API key 的哈希；
  完全没有身份信息（如匿名请求）就不做亲和，保持原有轮转公平。
- 映射表是进程内短 TTL（30 分钟）字典，重启即失效——缓存本来也是短命的，
  用 SQLite 持久化反而拖慢每个请求。
- 亲和是**排序 tie-break，不是独占**：只在成本/档位等主排序键相同（通常就是同一模型
  的不同账号）时，把亲和账号的候选排到前面。亲和账号不可用（冷却/余额不足/停用）
  时它本就不在候选池里，自然回退其他账号，不阻塞、不重试旧账号。
- 成功后重新绑定，所以一次换号成功后会话会跟到新账号，不会每次都先撞坏账号。
"""
from __future__ import annotations

import contextvars
import hashlib
import time
from typing import Any, Mapping

TTL_SECONDS = 30 * 60          # 短 TTL：30 分钟，用户拍板值
_MAX_ENTRIES = 2000            # 上限，防止恶意会话键撑爆内存

# session_key -> (account_label, last_used_ts)
_MAP: dict[str, tuple[str, float]] = {}
_KEY: contextvars.ContextVar[str] = contextvars.ContextVar(
    "gateway_affinity_key", default=""
)

# 客户端显式会话 id 的 header（小写）与 body 字段，按优先级排列。
_SESSION_HEADERS = (
    "x-session-id", "x-conversation-id", "x-session", "x-conversation",
)
_SESSION_BODY_KEYS = (
    "session_id", "conversation_id", "sessionId", "conversationId", "session",
)


def use_key(key: str) -> Any:
    """设置本次请求的会话键，返回 token 供 reset。"""
    return _KEY.set(str(key or ""))


def reset_key(token: Any) -> None:
    _KEY.reset(token)


def current_key() -> str:
    return _KEY.get()


def extract_session_key(headers: Mapping[str, str], body: Mapping[str, Any] | None) -> str:
    """从请求里提会话键：客户端显式 id 优先，其次 API key 哈希，都没有就返回空串。

    `headers` 用 Starlette 的 Headers（大小写不敏感）；普通 dict 也兼容。
    """
    get = headers.get if hasattr(headers, "get") else (lambda _k: None)
    for name in _SESSION_HEADERS:
        raw = get(name)
        if raw and str(raw).strip():
            return "s:" + str(raw).strip()[:200]
    for key in _SESSION_BODY_KEYS:
        raw = (body or {}).get(key)
        if raw and str(raw).strip():
            return "s:" + str(raw).strip()[:200]
    auth = get("authorization")
    if auth and str(auth).lower().startswith("bearer "):
        token = str(auth).split(None, 1)[1].strip()
        if token:
            # 只留哈希前 32 位，绝不把凭据本体写进映射表。
            return "k:" + hashlib.sha256(token.encode("utf-8")).hexdigest()[:32]
    return ""


def affinity_account(key: str | None = None) -> str | None:
    """查会话当前亲和的账号；过期返回 None 并清掉。"""
    k = current_key() if key is None else key
    if not k:
        return None
    entry = _MAP.get(k)
    if not entry:
        return None
    account, ts = entry
    now = time.time()
    if now - ts > TTL_SECONDS:
        _MAP.pop(k, None)
        return None
    return account


def bind(key: str | None, account: str | None) -> None:
    """把会话绑到账号（成功请求后调用）。空键/空账号直接忽略。"""
    k = current_key() if key is None else key
    if not k or not account:
        return
    _MAP[k] = (str(account), time.time())
    if len(_MAP) > _MAX_ENTRIES:
        now = time.time()
        for old_key, (_acc, ts) in list(_MAP.items()):
            if now - ts > TTL_SECONDS:
                _MAP.pop(old_key, None)


def clear() -> None:
    """仅用于测试：清空映射。"""
    _MAP.clear()
