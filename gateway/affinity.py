"""会话亲和（R2.72）：同一会话固定走同一 **(账号, 模型)** 组合，保住上游 prompt cache。

背景：WorkBuddy 上游的 prompt cache 命中要求三件事同时成立——
① 会话前缀逐字一致；② ``prompt_cache_key = gateway:{账号 uid}`` 相同；
③ **模型权重相同**（KV 张量由模型权重算出，换模型必然失效）。
R2.65 只锁了账号、模型每轮重新排序（免费档打平后靠轮转决定），同一会话会
"没失败也在换模型"，缓存反复作废。R2.72 按用户拍板升级为锁完整组合。

设计（用户 2026-11-29 拍板）：
- 默认开启；路由 tab 一个开关控制（写 routes.json 顶层 `session_affinity`）。
- 会话键**优先取客户端显式给的会话 id**（header / body），没有才退回 API key 的哈希；
  完全没有身份信息（如匿名请求）就不做亲和，保持原有轮转公平。
- 映射表是进程内短 TTL（30 分钟）字典，重启即失效——缓存本来也是短命的，
  用 SQLite 持久化反而拖慢每个请求。
- 亲和是**排序 tie-break，不是独占**：只在置顶/禁用/免费档等硬规则之后，把绑定的
  (账号, 模型) 组合提到最前；组合不可用（冷却/额度用完/余额不足/停用/被禁）时
  它本就不在候选池里，自然回退，不阻塞、不重试旧组合。
- 成功后重新绑定为本次实际用的组合，所以一次失败换号/换模型后会话会跟到新组合。
- **R2.76：亲和键带模式维度**（``scoped_key(base, mode)``）——同一会话的 low/high
  是两把独立的锁。否则在 high 锁了付费模型后，同一会话切 low 仍被拽回付费组合，
  用户想省钱却仍在扣费；而缓存绑定模型权重，跨模式复用本就不成立。两个 API 入口
  在 ``use_key`` 前拼模式，``current_key`` 被 R2.74 的会话头复用，故上游头也按模式隔离。
- **无"成本翻转"例外**：真免费模型（hy4flash-free，官方标 pricing=free）恒免费、
  不会翻转；付费模型通常是用户手动置顶（显式同意计费，优先级高于亲和，亲和不会锁
  它）。所以只在失败/不可用时切换即可，不需要因"本次变贵"主动换模型。
"""
from __future__ import annotations

import contextvars
import hashlib
import time
from typing import Any, Mapping

TTL_SECONDS = 30 * 60          # 短 TTL：30 分钟，用户拍板值
_MAX_ENTRIES = 2000            # 上限，防止恶意会话键撑爆内存

# session_key -> ((account_label, model_name), last_used_ts)
# R2.72：从只锁账号升级为锁 (账号, 模型) 组合——换模型会让 KV cache 全部作废。
_MAP: dict[str, tuple[tuple[str, str], float]] = {}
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


def scoped_key(base: str, mode: str | None) -> str:
    """把模式维度拼进亲和键（R2.76）：同一会话的 low / high 各自独立锁定。

    背景：会话键原本只取客户端 id，不区分模式。用户在 high 里手动置顶并锁定
    付费模型后，同一会话切到 low，亲和仍把请求拽回这个付费组合——「想省钱却仍在
    扣费」。而 prompt cache 同时绑定账号+模型权重，切模式本来就该换组合，硬保旧
    组合没有收益。

    所以亲和键改为 ``base + "|" + mode``：low/high 两把独立锁，各自保各自的缓存，
    互不污染。空 base（匿名请求）仍返回空串，保持「不做亲和」语义。
    """
    if not base:
        return ""
    return str(base) + "|" + str(mode or "low")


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


def affinity_pair(key: str | None = None) -> tuple[str, str] | None:
    """查会话当前亲和的 (账号, 模型) 组合；过期返回 None 并清掉。

    R2.72：调度器用它把整个组合置顶。返回 ``(account_label, model_name)``。
    """
    k = current_key() if key is None else key
    if not k:
        return None
    entry = _MAP.get(k)
    if not entry:
        return None
    pair, ts = entry
    now = time.time()
    if now - ts > TTL_SECONDS:
        _MAP.pop(k, None)
        return None
    return pair


def affinity_account(key: str | None = None) -> str | None:
    """仅取亲和账号（兼容旧调用方）；R2.72 调度请用 affinity_pair()。"""
    pair = affinity_pair(key)
    return pair[0] if pair else None


def bind(key: str | None, account: str | None, model: str | None = None) -> None:
    """把会话绑到 (账号, 模型)（成功请求后调用）。缺任一项直接忽略。

    R2.72：`model` 必填才写映射——只锁账号会让模型每轮被轮转重新挑走，
    缓存前缀反复作废。`model=None` 的旧调用保持向后兼容（不写新映射）。
    """
    k = current_key() if key is None else key
    if not k or not account or not model:
        return
    _MAP[k] = ((str(account), str(model)), time.time())
    if len(_MAP) > _MAX_ENTRIES:
        now = time.time()
        for old_key, (_pair, ts) in list(_MAP.items()):
            if now - ts > TTL_SECONDS:
                _MAP.pop(old_key, None)


def clear() -> None:
    """仅用于测试：清空映射。"""
    _MAP.clear()
