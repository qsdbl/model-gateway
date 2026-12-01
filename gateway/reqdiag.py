"""R2.82：非流式慢请求诊断的 contextvar 通道。

R2.80 的 ttfb_ms/max_gap_ms 只埋在流式 event_stream() 里。线上实测近 3h
340 条 stream=0 成功请求（272 条慢 >=20s）全部 ttfb=NULL —— 埋点覆盖率
几乎为零，无法回答「慢在首帧还是内容停滞」。

非流式链路有一处特殊约束：WorkBuddy 的 aggregate_nonstream 是同步函数，
被 asyncio.to_thread 挪到线程里跑（R2.79 治本修管理页转圈）。主协程无法
直接读线程局部变量，但 asyncio.to_thread 会 copy_context —— contextvar 里
存**可变 dict 引用**，复制的只是「变量→对象」映射，dict 是同一个对象。
于是：主协程 begin() 建 dict → 线程内 note_frame() 写 dict → await 完成后
主协程读同一 dict，观测值可见。

判据复用 credit.chunk_has_content（心跳/usage/finish/[DONE] 不算内容帧），
与流式路径严格同口径。默认不 begin() 时 current() 返回 None，所有调用
零副作用——mock / admin / responses / Qoder 旧调用方不受影响。
"""
from __future__ import annotations

import contextvars
import time
from typing import Any

Diag = dict[str, Any]

_CURRENT: contextvars.ContextVar[Diag | None] = contextvars.ContextVar(
    "gateway_nonstream_diag", default=None
)


def begin() -> Diag:
    """开始一次非流式上游观测，返回共享 dict（主协程持有引用）。

    每次候选尝试前调用 = 自动重置上一候选的观测，最终落库的是最后一次
    成功候选的值（与流式路径 attempt 重置口径一致）。
    """
    diag: Diag = {
        "started": time.monotonic(),
        "ttfb_ms": None,
        "max_gap_ms": None,
        "last_content_at": None,
    }
    _CURRENT.set(diag)
    return diag


def current() -> Diag | None:
    """读取当前观测 dict；未 begin() 返回 None。"""
    return _CURRENT.get()


def clear() -> None:
    """清理当前 context 的观测引用，防止跨请求/task 残留。

    生产里每个请求是独立 task，begin() 只在 task 内调用、task 结束 context
    自动丢弃，本非必需；显式 clear 让测试与长生命周期 worker 也能隔离。
    """
    _CURRENT.set(None)


def note_frame(diag: Diag | None, has_content: bool) -> None:
    """记录一帧。has_content 由 credit.chunk_has_content 判定。

    只有实质内容帧参与：首帧记 ttfb_ms（从 begin 起算），后续帧记相邻
    内容帧间隔并取最大值。心跳/usage/finish 不推进 last_content_at，
    否则测到的是心跳间隔而非内容停滞。
    """
    if diag is None or not has_content:
        return
    now = time.monotonic()
    last = diag.get("last_content_at")
    if last is None:
        diag["ttfb_ms"] = int((now - diag["started"]) * 1000)
    else:
        gap = int((now - last) * 1000)
        prev = diag.get("max_gap_ms")
        if prev is None or gap > prev:
            diag["max_gap_ms"] = gap
    diag["last_content_at"] = now
