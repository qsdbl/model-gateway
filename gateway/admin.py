"""管理后台 API（P6）：四页数据只读接口。

- 账号页：平台/可用积分/查询时间/授权状态/是否参与路由
- 模型页：实时目录/当前倍率/优惠截止/工具·图片能力/上下文限制
- 路由页：对外模型名/手工排序/免费优先/收费开关/账号范围
- 请求记录页：实际平台·模型·账号/选择原因/耗时/错误/Token 与可取得实际扣费

安全：凭据路径只暴露文件名、不暴露完整路径或内容；Token估算/目录倍率/实际扣费分列。
"""
from __future__ import annotations

import asyncio
import datetime
import os
import time
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse

from .admin_auth import require_admin_token
from .app import UPSTREAM, get_candidates, router  # noqa: F401
from .config import settings
from . import router as router_mod  # R2.63：模块本体，取 daily_cap_effective 等纯函数
from .store import store

admin = APIRouter(prefix="/admin/api")

# 平台标签：库里存 id，页面上给人看的名字。「前置标签」就是它（P16）。
PLATFORM_LABELS = {"workbuddy": "WorkBuddy", "qoder": "Qoder", "mock": "本地模拟"}

# 客户端的 Codex 配置里 model_instructions_file 要写成用户本机的绝对路径，
# 服务器不知道本机在哪，用环境变量覆盖，默认给当前这台机器。
CLIENT_PROJECT_DIR = Path(
    os.environ.get(
        "GATEWAY_CLIENT_PROJECT_DIR", ""
    )
)


def platform_label(pid: str | None) -> str:
    return PLATFORM_LABELS.get((pid or "").lower(), pid or "未知")


def _display_name(label: str) -> str:
    """展示名统一走 daily_report._mask_phone（昵称 → 手机号掩码）。"""
    from . import daily_report
    return daily_report._mask_phone(label)


def public_base(request: Request) -> str:
    """对外根地址：优先环境变量，其次从反向代理头推断（含子路径前缀）。"""
    env = (settings.public_base or "").rstrip("/")
    if env:
        return env
    prefix = (request.headers.get("x-forwarded-prefix") or "").rstrip("/")
    host = request.headers.get("host") or str(request.base_url).split("//")[-1].strip("/")
    proto = request.headers.get("x-forwarded-proto") or request.url.scheme
    return f"{proto}://{host}{prefix}"

# 真实模式下账号/模型页的兜底数据源（P14）。
# 设计：DB 表有数据就用 DB（可审计历史快照）；DB 为空时按真实候选/目录实时查，
# 避免「部署后打开后台全是暂无数据」。实时查询带 60s 缓存，不随刷新打上游。
_live_models_cache: dict = {"at": 0.0, "rows": None}


def _live_accounts() -> list[dict]:
    """用真实候选构造账号行（余额复用 app 层 60s 缓存）。"""
    try:
        cands = get_candidates({})
    except Exception:
        return []
    out, seen = [], set()
    for c in cands:
        if c.account_label in seen:
            continue
        seen.add(c.account_label)
        out.append({
            "label": c.account_label,
            "platform": c.platform,
            "platform_label": platform_label(c.platform),
            "auth_status": c.auth_status,
            "balance": c.balance,
            "balance_unit": c.balance_unit,
            "balance_checked_at": c.price_fetched_at,
            "enabled": c.auth_status == "ok",
            "credential": "服务器本地凭据",
            "active": c.auth_status == "ok",
        })
    return out


# R2.79：预览结果短 TTL 缓存。一次 admin 请求里 _active_preview 被调用 3~4 次
# （blocked / preview / active_model），每次都同步拉 9 个账号余额（8.3s）。
# 缓存 2s 让同请求与并发请求共享一次计算；async 路由开头用 to_thread 预热，
# 把首次同步拉取挪出事件循环。
_PREVIEW_CACHE: dict[str, tuple[float, Any]] = {}
_PREVIEW_TTL = 2.0


def _active_preview(mode: str = "low"):
    """当前调度会选的候选对象（含账号/实测价格），拿不到就返回 None。

    R1.3：**统一入口**。以前「挂实测价格」的代码只写在 api_models 的 DB 分支里，
    而线上 models 表是空的（目录不落库，实时从上游取），所以实际走的是
    `_live_models()` 那条提前 return 的分支 —— 挂价格的代码永远执行不到，
    active 卡片只能看目录倍率（hunyuan-chat 目录未标价）→ 显示「未标价」，
    用户以为它在偷偷扣费。

    R2.51：加 mode 参数，high tab 要看 high 档当前会选谁（默认 low 兼容旧调用）。
    R2.79：加 2s TTL 缓存，避免同一次请求重复同步拉余额。
    """
    now = time.monotonic()
    hit = _PREVIEW_CACHE.get(mode)
    if hit and now - hit[0] <= _PREVIEW_TTL:
        return hit[1]
    try:
        from . import scheduler as _SCHED
        result = _SCHED.preview_candidate(est_tokens=200, mode=mode)
    except Exception:
        result = None
    _PREVIEW_CACHE[mode] = (now, result)
    return result


def _preview_call(fn, mode: str):
    """按 mode 调 preview 函数；兼容把 fn mock 成无参 lambda 的老测试。"""
    try:
        return fn(mode)
    except TypeError:
        return fn()


def _active_model_for(mode: str, preview) -> str | None:
    """当前档位实际会用的上游模型。

    low 沿用 `_active_upstream_model()`（P48/P49 全站唯一口径，老测试 mock 这一层）；
    high 用本档 preview 的候选模型。
    """
    if mode == "high":
        return getattr(preview, "model_name", None) if preview is not None else None
    return _active_upstream_model()


def _active_model_from_recent(recent: dict | None) -> str | None:
    """R2.55：模型页对勾口径统一到「最近一次真实调用的模型」。

    用户诉求：日志里显示实际用了什么模型，模型 tab 每 5 秒刷新就应该勾那个模型。
    recent_schedule 来自 requests 表（按 public_model 分档过滤后），每条带 last_at；
    取最后一条真实请求的上游模型名，与日志「Token 调用记录」同一口径。
    窗口内没有请求时返回 None，调用方回退 preview 预测（避免勾选凭空消失）。
    """
    items = (recent or {}).get("items") or []
    if not items:
        return None
    last = max(items, key=lambda it: float(it.get("last_at") or 0))
    return last.get("model_name") or None


def _active_model_resolved(recent: dict | None, fallback: str | None,
                           item_names) -> str | None:
    """R2.55：把「最近真实调用」落到当前档位清单上，落不上就回退 preview。

    用户诉求是"实际调了什么就勾什么"，但 recent_schedule 是历史窗口，
    可能出现清单里已经没有的历史模型（下架/切档/测试 DB 残留）。
    这种情况若直接采用会导致整档没有勾选项，所以只在模型名确实出现在
    当前候选清单（大小写不敏感）时才采用 recent，否则退回调度器预测。
    """
    recent_name = _active_model_from_recent(recent)
    if recent_name:
        rl = str(recent_name).lower()
        for n in item_names:
            if str(n or "").lower() == rl:
                return recent_name
    return fallback


def _active_account_for(mode: str, preview) -> dict | None:
    """当前档位的账号（P49 唯一口径 + R2.51 分档）。

    low 继续走 `_active_upstream_account()`（读 `_active_upstream`，与顶栏同源，
    老测试也 mock 这一层）；high 用本档 preview 的候选账号。
    """
    if mode == "high":
        if preview is not None and getattr(preview, "account_label", None):
            return {"label": preview.account_label,
                    "platform": getattr(preview, "platform", None)}
        return None
    return _active_upstream_account()


def _preview_blocked(mode: str = "low") -> str | None:
    """R2.44：没有可用候选时，返回调度器的真实原因；有候选返回 None。

    用户报告的 bug：账号 176 锁死且积分用完、免费模型 429 冷却，模型页却依然
    显示「当前使用 Hy4 flash（免费）」。原因是 preview 拿不到候选时，
    `_active_upstream()` 静默回退成 `effective_model()`（默认免费模型），
    页面就把「默认值」当成「正在用」。这里把「为什么没有候选」交给前端显式展示。
    """
    if settings.upstream != "workbuddy":
        return None
    # 先看 preview 有没有候选（多數情况就是有，不用再算一遍计划）。
    # 用 _active_preview() 而不是重新算 plan：测试与调用方都把 preview 当唯一口径。
    if _preview_call(_active_preview, mode) is not None:
        return None
    try:
        from . import scheduler as _SCHED
        plan = _SCHED.preview_plan(est_tokens=200, mode=mode)
    except Exception:
        return None
    if plan.candidates:
        return None
    return plan.reason or "没有可用候选"


def _attach_preview_price(items: list[dict], preview=None) -> list[dict]:
    """把预览候选的实测价格（est_cost / free_upto）挂到对应模型项上。

    目录倍率是「上游标的价」，实测价格才是「这次这个长度的请求实际花多少」。
    两者不一致时以实测为准（用户关心的是后者）。
    """
    if preview is None:
        return items
    from .freepool import is_official_free
    for it in items:
        if it.get("model_name") == preview.model_name:
            it["est_cost"] = preview.est_cost
            it["free_upto"] = preview.free_upto or 0
            it["always_free"] = bool(getattr(preview, "measured_free", False))
            # R2.39：前端「免费」标签只认官方免费池身份，不用 est_cost==0 推断。
            # 付费模型短请求免扣（est_cost=0）≠ 免费池成员，这是两个概念。
            it["is_free_pool"] = bool(is_official_free(preview.model_name))
            break
    return items


def _live_models() -> list[dict]:
    """真实模型目录（带真实倍率/能力/上下文 + 是否当前使用中）。"""
    if settings.upstream != "workbuddy":
        return []
    import time
    from .workbuddy_upstream import catalog
    now = time.time()
    rows = catalog()
    if not rows:
        return _live_models_cache["rows"] or []
    # P48：和接入页 _active_upstream_model() 同口径（调度器预览），不再用
    # effective_model()（P15 手动锁/默认值）——否则模型 tab 显示 Hy4 flash、
    # 接入 tab 显示 space-bunny，同一个"当前模型"两页打架。
    active = _active_upstream_model()
    items = [{
        "platform": "workbuddy",
        "model_name": m["model_name"],
        "display_name": m.get("display_name") or m["model_name"],
        "public_name": settings.public_model,
        "is_free": m.get("is_free"),
        "price_factor": m.get("credits_factor"),
        "pricing": m.get("pricing", "unknown"),   # free|fixed|dynamic|unknown
        "promotion_until": None,
        "promotion_status": "—",
        "tools": m.get("tools"),
        "image": m.get("image"),
        "context_window": m.get("context_window"),
        "description": m.get("description"),
        "badge": m.get("badge"),
        "kind": m.get("kind", "chat"),
        "recommended": bool(m.get("recommended")),
        "is_default": bool(m.get("is_default")),
        "fetched_at": now,
        "active": m["model_name"] == active,
    } for m in rows]
    # R1.3：live 分支也要挂实测价格——线上 models 表为空，页面走的就是这条分支。
    _attach_preview_price(items, _active_preview())
    _live_models_cache["rows"] = items
    _live_models_cache["at"] = now
    return items


def _model_display_names() -> dict[str, str]:
    """R2.67：model_name → display_name 的唯一口径（人类可读名）。

    模型分布/用量统计里的真实 id（hy4std）和模型页展示名（Hy4）是同一个模型，
    用户要求全站只显示一个名字。这个映射供 usage/day、usage/model-breakdown
    在后端直接补 display_name 字段——不能靠前端 M.items：那个只在 models tab
    加载，账号 tab 的用量汇总打开时 M.items 是空的，hy4std 又会露出来。

    数据源优先级：DB models 表 → 上游实时目录（带 60s 缓存，不打网络）→ 兜底原 id。
    全部只读，不改变任何调度/统计口径。
    """
    out: dict[str, str] = {}

    def _put(mid: str | None, disp: str | None) -> None:
        if mid and disp:
            out.setdefault(str(mid).strip().lower(), str(disp).strip())

    # ① 上游目录（两个 catalog 都自带 60s 缓存，正常不会额外打网络）
    for mod in ("workbuddy_upstream", "qoder_upstream"):
        try:
            from importlib import import_module
            for m in import_module("." + mod, "gateway").catalog():
                _put(m.get("model_name"), m.get("display_name"))
        except Exception:
            pass
    # ② models 表 raw JSON 兜底（目录暂时拉不到时历史快照仍可取）
    try:
        import json as _json
        for r in store.list_models():
            raw = r.get("raw")
            disp = None
            if raw:
                try:
                    obj = _json.loads(raw) if isinstance(raw, str) else raw
                    disp = obj.get("display_name") or obj.get("name")
                except Exception:
                    pass
            _put(r.get("model_name"), disp)
    except Exception:
        pass
    # ③ 后台已加载过的 live 缓存兜底
    for m in (_live_models_cache.get("rows") or []):
        _put(m.get("model_name"), m.get("display_name"))
    return out


def _high_model_items() -> list[dict]:
    """high 档模型清单——high 能调用的**所有**模型都列出，点哪个切哪个。

    R2.56：R2.54 曾错误地把 `profiles.high.model_order`（勾选启用清单）当成
    high tab 的显示白名单，只剩 2 个模型。其实 scheduler 里 model_order 只是
    **排序键**（不在清单里的 rank=10000，仍作为兜底候选参与调度），不是独占
    白名单。用户要的是「所有支持的模型都放出来，点哪个切哪个」——所以这里
    列出双平台全部 chat 模型。

    R2.61：取消「官方免费池是 low 专属所以 high 不列」的旧假设。用户明确：
    免费池身份和 high 显示是**两回事、不互斥**——路由页 high 启用列表里勾了
    hy4flash-free，high 页就必须列出它（可点选切换）。显示与否只看「是不是
    chat 模型」，不再因 is_free_pool 排除。启用清单仍作为排序键：命中项标
    high #N 排在最前，其余排在后面。
    """
    cfg = router.load_config()
    profiles = cfg.get("profiles") or {}
    high_prof = profiles.get("high") or {}
    order = [str(x) for x in (high_prof.get("model_order") or [])]
    order_lc = {m.lower(): i for i, m in enumerate(order)}
    raw_hp = [str(x).lower() for x in (high_prof.get("enabled_platforms") or [])]
    hp_set = set(raw_hp) if raw_hp else {"workbuddy", "qoder"}

    # 从 schedule 同源数据取双平台目录，字段是 model/platform/factor/...
    source = _model_view(est_tokens=200, include_qoder=True)
    # 按小写名合并同名（WB glm-5.3-flash 与 Qoder GLM-5.3-Flash 是一行）
    merged: dict[str, dict] = {}
    for m in source:
        # R2.61：只按「是不是 chat 模型」过滤。官方免费池（hy4flash-free 等）
        # 不再排除——路由 high 启用列表勾了它，high 页就该显示、可点选切换。
        if (m.get("kind") or "chat") != "chat":
            continue
        key = str(m.get("model") or "").lower()
        if not key:
            continue
        g = merged.setdefault(key, {"variants": [], "platforms": []})
        g["variants"].append(m)
        if m.get("platform") not in g["platforms"]:
            g["platforms"].append(m.get("platform"))

    out: list[dict] = []
    for key, g in merged.items():
        variants = g["variants"]
        # 代表 variant：优先取启用平台里命中 high 清单的；否则取启用平台的；
        # 都没有就取第一个（行仍展示，只是代表 id 用首个）。
        def _rep_priority(v):
            plat_ok = str(v.get("platform") or "workbuddy").lower() in hp_set
            in_order = str(v.get("model") or "").lower() in order_lc
            return (0 if (plat_ok and in_order) else 1 if plat_ok else 2,
                    order_lc.get(str(v.get("model") or "").lower(), 10_000))
        rep = sorted(variants, key=_rep_priority)[0]
        mid = rep.get("model") or ""
        factor = rep.get("factor")
        is_free = bool(rep.get("is_free_pool"))
        pricing = "free" if is_free else ("unknown" if factor is None else "fixed")
        # 启用态：任一 variant 命中 high.model_order（大小写不敏感）
        hit = [v for v in variants if str(v.get("model") or "").lower() in order_lc]
        rank = min((order_lc[str(v["model"]).lower()] for v in hit), default=10_000)
        out.append({
            "platform": rep.get("platform") or "workbuddy",
            "model_name": mid,
            "display_name": rep.get("display_name") or mid,
            "public_name": settings.high_model,
            "is_free": is_free,
            "is_free_pool": is_free,
            "price_factor": factor,
            "pricing": pricing,
            "est_cost": rep.get("est_cost"),
            "free_upto": rep.get("free_upto") or 0,
            "always_free": bool(rep.get("always_free")),
            "promotion_until": None,
            "promotion_status": "—",
            "tools": rep.get("tools"),
            "image": rep.get("image"),
            "context_window": rep.get("context_window"),
            "description": None,
            "badge": rep.get("badge"),
            "kind": rep.get("kind", "chat"),
            "recommended": True,
            "is_default": False,
            "fetched_at": None,
            "active": False,
            "_rank": rank,
        })
    # 启用的排前（按配置序），其余按名字
    out.sort(key=lambda x: (x["_rank"], x["model_name"].lower()))
    for it in out:
        it.pop("_rank", None)
    return out


def _enabled_model_items(mode: str) -> list[dict]:
    """路由页该档 `model_order` 勾启用、按顺序的模型清单（供模型页展示）。

    R2.61：用户要的是「启用列表里勾了什么，模型页就显示什么」。这里严格按
    `profiles.<mode>.model_order` 的原始顺序返回，每项带 platform / 展示名 /
    倍率 / 免费池身份（从同源 model_view 里查，查不到就用 id 兜底）。
    与本档全量列表是**两回事、不互斥**：全量仍列所有 chat 模型，这个区块
    单独展示「路由页已启用」的那一组，点任一模型同样可切换。
    """
    cfg = router.load_config()
    profiles = cfg.get("profiles") or {}
    prof = profiles.get(mode) or {}
    order = [str(x) for x in (prof.get("model_order") or [])]
    if not order:
        return []
    # 同源目录：按小写名建索引，取展示信息（含 Qoder）
    try:
        view = _model_view(est_tokens=200, include_qoder=True)
    except Exception:
        view = []
    by_name: dict[str, dict] = {}
    for m in view:
        by_name.setdefault(str(m.get("model") or "").lower(), m)
    out: list[dict] = []
    for i, mid in enumerate(order):
        m = by_name.get(mid.lower()) or {}
        out.append({
            "rank": i + 1,
            "model_name": mid,
            "display_name": m.get("display_name") or mid,
            "platform": m.get("platform") or "workbuddy",
            "is_free_pool": bool(m.get("is_free_pool")),
            "price_factor": m.get("factor"),
            "pricing": ("free" if m.get("is_free_pool")
                        else ("unknown" if m.get("factor") is None else "fixed")),
        })
    return out


def _mask_path(p: str | None) -> str:
    """凭据路径只显示文件名，不暴露目录结构。"""
    if not p:
        return "—"
    return Path(p).name


def _platforms(items: list[dict]) -> list[dict]:
    """账号页的「平台前置标签」：按平台聚合。

    P44：这里原来只有 `active`（=「当前选中的账号」），页面上却写成
    「未参与调度」——WorkBuddy 碰巧对（当前账号一定在调度里），
    Qoder 就错了：它没被选成当前账号，但**授权过的账号照样参与调度**。
    所以拆成两个字段：
      routing —— 这个平台有几个账号**能参与路由**（Qoder 看授权状态）
      active  —— 里面有没有「当前选中的账号」（右上角那个 ✓）
    """
    out: dict[str, dict] = {}
    for it in items:
        pid = it.get("platform") or "unknown"
        row = out.setdefault(pid, {
            "platform": pid,
            "label": platform_label(pid),
            "count": 0,
            "routing": 0,
            "active": False,
        })
        row["count"] += 1
        row["active"] = row["active"] or bool(it.get("active"))
        if _in_routing(it):
            row["routing"] += 1
    return sorted(out.values(), key=lambda x: (not x["routing"], x["label"]))


def _in_routing(it: dict) -> bool:
    """这个账号当前是否参与调度——与 scheduler._candidate_pool 口径一致。

    2026-11-21 更正：账号页「5 个 vs 免费池 4 个」的根因不是账号页多算，而是
    scheduler 曾在**账号级**把余额≤0 的账号整体剔除，连官方免费模型(hy4flash-free)
    也误伤。服务器实调证明：余额 0 的账号照样能用免费模型（credit=0、余额不变）。
    正确修法是 scheduler 只剔除余额 0 的**付费模型**、保留免费模型（见 scheduler.py:116-126），
    免费池因此回到 5 个，与账号页天然统一。

    所以这里「参与调度」不再看余额：只要没停用、能推理（Qoder 看授权）就算参与——
    余额 0 的账号仍可用免费模型。
    """
    if it.get("inference") is False:
        return False
    if it.get("enabled") is False:
        return False
    return True


@admin.get("/accounts")
async def api_accounts(request: Request) -> dict:
    """账号页数据（P16 平台标签 + P18 积分/消耗 + P19 多账号）。

    余额与「已用/总量」都取平台账单口径（一次查询全带回来），
    「近 7 天」只能是网关自己的记录——官方客户端里的消耗我们看不到，
    所以两个口径分开写清楚，不混成一个数。
    """
    require_admin_token(request)
    items = _accounts_rich()
    return {"items": items, "platforms": _platforms(items)}


@admin.get("/accounts/activity-credits")
async def api_accounts_activity_credits(request: Request) -> dict:
    """活动/签到积分明细（R2.107）：真实余额 + 推算的逐笔领取/到期。

    上游不返回逐笔过期日期，这里基于签到历史按「领取日+30 天」推算，
    所有过期字段都是估算，前端必须标注。余额取账单 benefit 组（真实）。
    """
    require_admin_token(request)
    from .activity_credit import summarize_all
    items = _accounts_rich()
    return {
        "items": summarize_all(items),
        "ttl_days": 30,
        "source": "signin_report_state.json + billing.CreditGroups(benefit)",
    }


def _billing_error(label: str) -> str | None:
    """该 WorkBuddy 账号上次读账单失败的原因（人类可读），成功则 None。R2.44。"""
    try:
        from .app import account_billing_error
        err = account_billing_error(label)
    except Exception:
        return None
    if not err:
        return None
    if "HTTP 401" in err or "HTTP 403" in err:
        return "凭据已失效（上游 401）：上游不再接受这个登录态，需要重新扫码授权"
    return f"账单读取失败（{err}）：暂时读不到，稍后会自动重试"


def _billing_error_is_auth(label: str) -> bool:
    """读账单的失败是不是「凭据被作废」（401/403）。"""
    try:
        from .app import billing_error_is_auth
        return bool(billing_error_is_auth(label))
    except Exception:
        return False


def _accounts_rich() -> list[dict]:
    """真实账号列表：凭据文件为准，DB 补充启用状态，账单补充余额与消耗。"""
    from . import modelstate
    from .app import _account_snapshot
    from .workbuddy_upstream import known_accounts

    usage = store.usage_by_account(30)
    db = {r["label"]: r for r in store.list_accounts()}
    # R2.39：凭据续期失败状态（renew_state）合并进账号行。
    # production 写 platform="WorkBuddy"/"Qoder"，测试写小写——按 lower 归一建索引。
    renew = {}
    try:
        for st in store.renew_states():
            key = (str(st.get("account_label") or "").lower(),
                   str(st.get("platform") or "").lower())
            renew[key] = {
                "fail_streak": int(st.get("fail_streak") or 0),
                "last_fail_at": st.get("last_fail_at"),
            }
    except Exception:
        pass
    accounts = known_accounts()
    active = modelstate.active_account()
    rows: list[dict] = []
    for label in accounts:
        billing, meta = _account_snapshot(label)
        row = db.get(label) or {}
        u = usage.get(label) or _empty_usage()
        # P27：账单只给「已用总量」，所以每次读到就存一条快照；
        # 今日消耗 = 最新快照 − 今天基线，这个数才和平台 App 里看到的一致。
        if billing and billing.get("used") is not None:
            try:
                store.record_usage_snapshot(label, billing.get("used"))
            except Exception:
                pass
            today = store.usage_today(label)
            u = {**u, "bill_today": today}
        else:
            u = {**u, "bill_today": {"delta": None, "note": "账单没读到"}}
        credits = {}
        if billing:
            credits = {
                "total": billing.get("total"),
                "capacity": billing.get("capacity"),
                "used": billing.get("used"),
                "ratio": billing.get("ratio"),
                "groups": billing.get("groups") or [],
                "plan": billing.get("plan"),
                "is_paid": billing.get("is_paid"),
            }
        rows.append({
            "label": label,
            "platform": "workbuddy",
            "platform_label": platform_label("workbuddy"),
            # R2.44：账单 401 = 上游已作废这个 token（实测连聊天接口也 401），
            # 这才叫「凭据失效」。以前沿用 DB 里那条陈旧的 ok，页面显示「授权正常」，
            # 用户只能从 503 文案里猜。
            "auth_status": ("ok" if billing
                            else ("expired" if _billing_error_is_auth(label)
                                  else (row.get("auth_status") or "unknown"))),
            "balance": (billing or {}).get("total"),
            "balance_unit": "credits_workbuddy",
            "balance_checked_at": (billing or {}).get("checked_at"),
            "enabled": bool(row.get("enabled", True)),
            "credential": {
                "file": (meta or {}).get("file") or f"{label}.info",
                "updated_at": (meta or {}).get("updated_at"),
                "expires_at": (meta or {}).get("expires_at"),
                "refresh_expires_at": (meta or {}).get("refresh_expires_at"),
                "nickname": (meta or {}).get("nickname") or "",
            },
            "credits": credits,
            "usage": u,
            # R2.44：前端锁定卡/✓/「锁定此账号」按钮读的是 `active`，后端以前
            # 只写了 `selected`（恒 False 的 active 从来不为真）——
            # 于是「已锁定到 X + 恢复自动调度」整块 UI 永不出现，用户锁完无路可退。
            # 两个字段都保留：`selected` 是历史字段（老前端/测试在用），`active` 补上同值。
            "active": bool(active and active == label),
            "selected": bool(active and active == label),
            # 读账单失败的真实原因（401=凭据失效，其余=暂时读不到）
            "auth_error": _billing_error(label),
            # P33：同步来源与时间（账号是从哪个签到系统复制过来的）
            "source": row.get("source"),
            "last_sync_at": row.get("last_sync_at"),
            "quota": row.get("quota"),
            "note": row.get("note"),
            "inference": True,
        })
    # ---- Qoder 账号（P44）----
    #
    # Qoder 的「能不能推理」和 WorkBuddy 不一样：不是凭据文件在不在，
    # 而是**官方 CLI 的本地登录态**在不在（`<config-dir>/.auth/user`，
    # WASM 加密，我们只判断文件在不在，不读内容）。
    # 所以 Qoder 行多一个 `qoder` 字段，带授权状态和用户名，
    # 前端据此显示「授权 / 检查授权」按钮。
    try:
        from . import qoder_upstream as qu
        from .qoder_auth import status as auth_status_of
        q_files = qu.known_accounts()
    except Exception:
        q_files = {}
    for label, _path in q_files.items():
        row = db.get(label) or {}
        try:
            st = qu.auth_state(label)
        except Exception:
            st = {"authorized": False, "reason": "检查失败"}
        try:
            sess = auth_status_of(label)
        except Exception:
            sess = {"state": "idle"}
        balance = row.get("balance")
        authorized = bool(st.get("authorized"))
        rows.append({
            "label": label,
            "platform": "qoder",
            "platform_label": platform_label("qoder"),
            "auth_status": "ok" if authorized else "needs_auth",
            "balance": balance,
            "balance_unit": "credits_qoder",
            "balance_checked_at": row.get("balance_checked_at"),
            "enabled": bool(row.get("enabled", True)),
            "credential": {
                "file": Path(row.get("credential_path") or "").name or f"{label}.qoder.json",
                "updated_at": (qu.account_meta(label) or {}).get("updated_at"),
                "expires_at": (qu.account_meta(label) or {}).get("expires_at"),
                "refresh_expires_at": (qu.account_meta(label) or {}).get("refresh_expires_at"),
            },
            "credits": {},
            "usage": usage.get(label) or _empty_usage(),
            "active": False,
            "selected": False,
            "source": row.get("source"),
            "last_sync_at": row.get("last_sync_at"),
            "quota": row.get("quota"),
            "note": row.get("note"),
            # Qoder 只有授权成功的账号才参与推理路由
            "inference": authorized,
            "qoder": {
                "authorized": authorized,
                # username 展示口径与账号行标题一致（昵称 → 手机号掩码），
                # CLI 的原始 username 仍是底层标识，不改动。
                "username": _display_name(st.get("username") or ""),
                "uid": st.get("uid"),
                "reason": st.get("reason") or "",
                "checked_at": st.get("checked_at"),
                "auth_state": sess.get("state"),
                "auth_message": sess.get("message"),
            },
        })

    # DB 里有、凭据目录里没有的账号（老部署/测试插的/master 记录的）也要列出来，
    # 但明确标成「凭据不在服务器」，避免看起来像能用。
    # P33：Qoder 这类「只有签到凭据、没有推理凭据」的账号凭据文件是在的，
    # 所以不能一律标成缺失——要按 platform 和文件实际存在与否分开说。
    # P44：Qoder 账号已经在上面单独处理过了，这里跳过。
    known = set(accounts) | set(q_files)
    for label, row in db.items():
        if label in known:
            continue
        if (row.get("platform") or "") == "qoder":
            continue
        cred_path = row.get("credential_path") or ""
        has_file = bool(cred_path) and Path(cred_path).is_file()
        platform = row.get("platform") or "workbuddy"
        rows.append({
            "label": label,
            "platform": platform,
            "platform_label": platform_label(platform),
            "auth_status": (row.get("auth_status") or "unknown") if has_file else "missing",
            "balance": row.get("balance"),
            "balance_unit": row.get("balance_unit") or "credits_workbuddy",
            "balance_checked_at": row.get("balance_checked_at"),
            "enabled": bool(row.get("enabled")),
            "credential": {
                "file": _mask_path(cred_path),
                "missing": not has_file,
                "updated_at": row.get("updated_at"),
                "expires_at": row.get("expires_at"),
            },
            "credits": {},
            "usage": usage.get(label) or _empty_usage(),
            "active": False,
            "selected": False,
            "source": row.get("source"),
            "last_sync_at": row.get("last_sync_at"),
            "quota": row.get("quota"),
            "note": row.get("note"),
            "inference": platform == "workbuddy",
        })
    if not rows:
        # 既没有凭据文件、DB 也空（本地 mock/首次部署）：用实时候选兜底，
        # 避免手机打开后台是「暂无账号」。
        items = _live_accounts()
        for it in items:
            it.setdefault("active", True)
            it["platform_label"] = platform_label(it.get("platform"))
            it["credits"] = {}
            it["usage"] = usage.get(it["label"]) or _empty_usage()
            it["credential"] = {}
        return items

    # 当前账号：**只认手动锁**。
    #
    # R2.44 删掉了「没锁就标余额最多的那个为 active」的兜底：前端把这个字段当
    # 「已锁定到 X」用（锁定卡 + ✓ + 隐藏「锁定此账号」按钮），而它以前在没有
    # 任何锁的时候也会亮一个（余额最高的那个号）。用户点「恢复自动调度」后
    # 页面立刻冒出「已锁定到 134…」——那只是当时余额最高的号，
    # 纯属兜底兜出来的幽灵锁定。没有锁就一个都不亮。
    if active:
        for r in rows:
            r["active"] = r["label"] == active
    rows.sort(key=lambda r: r["balance"] if r["balance"] is not None else -1, reverse=True)
    # R1.9：每个账号挂一个 in_routing，前端据此标注「余额为 0 · 不参与调度」，
    # 与平台汇总的 routing 计数、真实候选池三处口径一致。
    # R2.39：凭据续期失败 / 已过期 → 账号行显示红色「重新授权」按钮。
    from . import signin as _signin
    for r in rows:
        r["in_routing"] = _in_routing(r)
        st = renew.get((str(r["label"]).lower(), str(r["platform"]).lower()), {})
        streak = int(st.get("fail_streak") or 0)
        # credential.expires_at 是秒时间戳；days_left 与后台展开区口径一致
        exp = (r.get("credential") or {}).get("expires_at")
        days = _signin._days_left(exp) if exp else None
        r["renew"] = {
            "fail_streak": streak,
            "last_fail_at": st.get("last_fail_at"),
            "days_left": days,
            # 阈值 2 与 background.RENEW_FAIL_ALERT_STREAK 一致；
            # days_left<=0 表示凭据文件里的时间戳已过期。
            "needs_reauth": streak >= 2 or (days is not None and days <= 0),
        }
    return rows


def _empty_usage() -> dict:
    return {"today": 0.0, "d7": 0.0, "d30": 0.0, "total": 0.0,
            "requests": 0, "last_at": None, "daily": [],
            # R2.60：账号行收起态展示今日 token / 请求数
            "today_requests": 0, "today_tokens": 0}


@admin.get("/usage/day")
async def api_usage_day(request: Request) -> dict:
    """某账号某天的 24 小时用量（P27）。

    用户要求：「点击后应该支持展开今天 24 小时的一个消耗情况，能体现什么时间段
    用的什么模型」。平台账单不给按小时明细，所以这里用网关自己的请求记录分桶——
    每条都带 model_name，能直接回答「几点、用哪个模型、多少次、多慢」。
    """
    require_admin_token(request)
    label = (request.query_params.get("label") or "").strip()
    if not label:
        raise HTTPException(status_code=400, detail="label required")
    day = (request.query_params.get("date") or "").strip() or None
    if day and len(day) != 10:
        raise HTTPException(status_code=400, detail="date must be YYYY-MM-DD")
    model = (request.query_params.get("model") or "").strip() or None
    # R1.1：__all__ = 全账号汇总；档位过滤口径见 store._usage_model_filter。
    acct = None if label == "__all__" else label
    data = store.usage_day(acct, day, model)
    # R2.67：给模型分布补 display_name（Hy4），让账号 tab 也能显示唯一名字。
    # 不能靠前端 M.items——那个只在 models tab 加载，账号 tab 打开时是空的。
    names = _model_display_names()
    for m in data.get("models", []):
        m["display_name"] = names.get(str(m.get("name", "")).lower(), m.get("name"))
    for h in data.get("hours", []):
        for m in h.get("models", []):
            m["display_name"] = names.get(str(m.get("name", "")).lower(), m.get("name"))
    return {"ok": True, "label": label, "model": model or "all", **data}


@admin.get("/usage/hour")
async def api_usage_hour(request: Request) -> dict:
    """某一小时的请求明细（点 24 小时柱子展开）。"""
    require_admin_token(request)
    label = (request.query_params.get("label") or "").strip()
    day = (request.query_params.get("date") or "").strip()
    hour = (request.query_params.get("hour") or "").strip()
    if not label or not day or hour == "":
        raise HTTPException(status_code=400, detail="label/date/hour required")
    if len(hour) == 1:
        hour = "0" + hour
    model = (request.query_params.get("model") or "").strip() or None
    acct = None if label == "__all__" else label
    rows = store.usage_hour_detail(acct, day, hour, model=model)
    return {
        "ok": True, "label": label, "date": day, "hour": hour,
        "items": [
            {
                "at": r["created_at"],
                "model": r["model_name"],
                "status": r["status"],
                "latency_ms": r["latency_ms"],
                "tokens": r["token_estimate"],
                "credit": r["actual_credit"],
                "stream": bool(r["stream"]),
                "public_model": r["public_model"],
                "platform": r["platform"],
                "account": r["account_label"],
                "reason": r["choose_reason"],   # R2.73：小时明细行的亲和角标
                "cached_tokens": r.get("cached_tokens"),  # R2.75：缓存命中 token
            }
            for r in rows
        ],
    }


@admin.get("/usage/model-breakdown")
async def api_usage_model_breakdown(request: Request) -> dict:
    """某模型某天按账号/按小时的消耗分布（R2.65：点模型分布行弹窗用）。

    model 参数是真实 model_name（如 hy4std），不是对外档位名 public_model。
    label="__all__" = 全账号汇总。
    """
    require_admin_token(request)
    model = (request.query_params.get("model") or "").strip()
    if not model:
        raise HTTPException(status_code=400, detail="model required")
    label = (request.query_params.get("label") or "").strip()
    day = (request.query_params.get("date") or "").strip() or None
    if day and len(day) != 10:
        raise HTTPException(status_code=400, detail="date must be YYYY-MM-DD")
    acct = None if label in ("", "__all__") else label
    data = store.usage_model_breakdown(model, day, acct)
    # R2.67：弹窗标题也用唯一显示名，避免一处 Hy4 一处 hy4std
    data["display_name"] = _model_display_names().get(str(model).lower(), model)
    return {"ok": True, **data}


# ---------- 扫码添加账号（P27） ----------
# 平台没有开放的「扫码换 token」接口，唯一入口是 CLI 的登录流程（pty 里给一个
# copilot.tencent.com/login?state=… 链接，登录完把凭据写到 local_storage）。
# 这里把它包成 start/status/cancel 三步：前端把链接画成二维码，扫完把凭据
# POST 回 accounts/import，复用同一套校验与 0600 落盘。
#
# 注意：这三个接口必须用普通 def（不是 async def）。start() 要等 CLI 吐出链接
# （最长 20 秒），写成 async 会把事件循环堵死，整个网关的转发都会卡住。
@admin.post("/accounts/qr/start")
def api_qr_start(request: Request) -> dict:
    require_admin_token(request)
    from . import qrlogin
    return {"ok": True, **qrlogin.start()}


@admin.get("/accounts/qr/status")
def api_qr_status(request: Request) -> dict:
    require_admin_token(request)
    from . import qrlogin
    return {"ok": True, **qrlogin.status()}


@admin.post("/accounts/qr/cancel")
def api_qr_cancel(request: Request) -> dict:
    require_admin_token(request)
    from . import qrlogin
    return {"ok": True, **qrlogin.cancel()}


# ---------------------------------------------------------------- Qoder 授权
#
# P44：Qoder 的推理靠官方 CLI 的本地登录态（`<config-dir>/.auth/user`，
# WASM 加密），环境变量塞 token 会被完全忽略。所以「让这个账号能推理」
# 只能走设备码授权 —— 每个账号点一次，之后 CLI 自己续期。
#
# 这三个接口和上面的 WorkBuddy 扫码是同构的（start / status / cancel），
# 前端可以复用同一套弹窗。


@admin.post("/qoder/authorize")
def api_qoder_authorize(request: Request) -> dict:
    """发起 Qoder 设备码授权。

    - `?label=qoder:xxx`：**已有账号补 dt 授权**（账号行的「授权」按钮）；
    - `?mode=enroll`（不带 label）：**新增账号** —— 扫码一次即完整可用，
      不需要再去账号 tab 点第二次「授权」。返回里的 `key` 是会话标识，
      后续 status/cancel 用它。

    这三个接口都用 **query 参数**而不是 body：它们必须写成同步 `def`，
    FastAPI 会把它们丢到线程池执行——`qoderclicn status` 要等子进程退出
    （最长 40 秒），写成 async 会把整个网关的事件循环堵死。
    """
    require_admin_token(request)
    from . import qoder_auth
    label = request.query_params.get("label") or ""
    mode = (request.query_params.get("mode") or "").strip().lower()
    if mode == "enroll" or not label.strip():
        return qoder_auth.start("", mode="enroll")
    return qoder_auth.start(label, mode="reauth")


@admin.get("/qoder/authorize/status")
def api_qoder_authorize_status(request: Request) -> dict:
    """轮询授权进度（?key=...，兼容 ?label=...）。URL 过期会自动换新的。"""
    require_admin_token(request)
    from . import qoder_auth
    key = request.query_params.get("key") or request.query_params.get("label") or ""
    return qoder_auth.status(key)


@admin.post("/qoder/authorize/cancel")
def api_qoder_authorize_cancel(request: Request) -> dict:
    require_admin_token(request)
    from . import qoder_auth
    key = request.query_params.get("key") or request.query_params.get("label") or ""
    return qoder_auth.cancel(key)


@admin.post("/qoder/probe")
def api_qoder_probe(request: Request) -> dict:
    """检查授权状态 + 续期签到凭据 + 刷新余额（?label=...）。"""
    require_admin_token(request)
    label = (request.query_params.get("label") or "").strip()
    if not label:
        raise HTTPException(status_code=400, detail="label 必填")
    from . import qoder_upstream as qu
    from .store import store

    renewed = None
    try:
        renewed = qu.renew_credential(label)
    except Exception as e:
        renewed = {"ok": False, "reason": f"{type(e).__name__}"}

    probe = qu.probe_account(label)
    balance = probe.get("balance")
    if balance is not None:
        try:
            store.update_balance(label, float(balance), "credits_qoder", time.time())
        except Exception:
            pass
    # 授权状态变了就更新库里的 auth_status（页面刷新能直接看到）
    try:
        store.upsert_account(
            label=label, platform="qoder",
            credential_path=str(qu._credential_path(label)),
            auth_status="ok" if probe.get("authorized") else "needs_auth",
            enabled=True,
        )
    except Exception:
        pass
    return {"ok": True, "probe": probe, "renewed": renewed}


@admin.post("/account")
async def api_select_account(request: Request) -> dict:
    """手动切换「当前账号」（body: {"account": "<label>"} 或 {"account": null} 恢复自动）。"""
    require_admin_token(request)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="invalid json")
    account = (body or {}).get("account")
    from . import modelstate
    from .workbuddy_upstream import known_accounts
    if account is None:
        modelstate.set_active_account(None)
        return {"ok": True, **modelstate.state_snapshot()}
    if not isinstance(account, str) or not account.strip():
        raise HTTPException(status_code=400, detail="account must be a non-empty string")
    account = account.strip()
    if settings.upstream == "workbuddy" and account not in known_accounts():
        raise HTTPException(status_code=400, detail=f"unknown account: {account}")
    # R2.43：锁定前实测这个账号能不能用（账单接口可读 = 最小可用信号）。
    # 否则锁一个账单 401/失效的账号，调度池里根本没有它，锁定会被静默忽略、
    # 请求照旧走别的号——用户看着「已锁定」，实际没生效，还以为系统有 bug。
    if settings.upstream == "workbuddy":
        from .app import _account_snapshot
        # 先清缓存，避免拿 60s 前的旧结论误判刚重新授权的账号。
        from .app import _wb_balance_cache
        _wb_balance_cache.pop(account, None)
        # C4-A / 判例C：_account_snapshot 读账单是同步上游 IO（冷缓存 8.3s），
        # 在 async 路由里直调会停摆事件循环——静态页/登录/纯 DB API 一起转圈。
        billing, _meta = await asyncio.to_thread(_account_snapshot, account)
        if not billing:
            raise HTTPException(
                status_code=400,
                detail=f"账号 {account} 当前读不到账单（凭据可能失效或未授权），"
                       "不能锁定。请先在账号行点「重新授权」恢复，再锁定。",
            )
    modelstate.set_active_account(account)
    return {"ok": True, **modelstate.state_snapshot()}


@admin.post("/accounts/import")
async def api_import_account(request: Request) -> dict:
    """导入一个账号的凭据（P19）：校验 → 0600 落盘 → 登记 → 立即可用，无需重启。"""
    require_admin_token(request)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="invalid json")
    content = (body or {}).get("content") or ""
    label = (body or {}).get("label") or None
    filename = (body or {}).get("filename") or None
    if not isinstance(content, str) or len(content) > 200_000:
        raise HTTPException(status_code=400, detail="content 必填且不能超过 200KB")
    from .credentials import ImportError_, import_credential
    try:
        # import_credential 内部已用只读账单接口实测 token（_verify），
        # 通不过会抛 ImportError_ 被上面的 400 挡掉。能走到这里就是验证通过的。
        result = import_credential(content, label=label, filename=filename)
    except ImportError_ as e:
        raise HTTPException(status_code=400, detail=str(e))

    # R2.41：让紧随其后的账号列表读到刚导入的新凭据，而不是 60s 旧缓存。
    # 旧缓存可能来自「被覆盖前的旧 token」，不清会出现「导入成功但仍显示旧余额」。
    try:
        from .app import _wb_balance_cache

        _wb_balance_cache.pop(result["label"], None)
    except Exception:
        pass
    store.upsert_account(
        label=result["label"], platform="workbuddy",
        credential_path=str(Path(settings.credential_dir) / result["file"]),
        auth_status="ok", enabled=True,
    )
    if result.get("balance") is not None:
        store.update_balance(
            result["label"], result["balance"], "credits_workbuddy", time.time()
        )
    # 重新扫码 = 人工恢复登录态，且 import 已验证通过 → 清掉续期失败告警。
    store.clear_renew_state(result["label"], "workbuddy")
    return {"ok": True, "account": result, "verified": True}


@admin.post("/accounts/remove")
async def api_remove_account(request: Request) -> dict:
    """把一个账号从网关彻底剔除：删凭据文件 + DB 登记 + 告警状态。

    凭据文件的存在本身就是「账号在池里」的依据（known_accounts 从文件枚举），
    所以只删 DB 行没用，下次刷新还会读回来。这里连文件一起删。
    该操作不可撤销，前端必须二次确认。
    """
    require_admin_token(request)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="invalid json")
    label = (body or {}).get("label") or ""
    platform = str((body or {}).get("platform") or "workbuddy").lower()
    if not isinstance(label, str) or not label.strip():
        raise HTTPException(status_code=400, detail="label 必填")
    label = label.strip()

    removed_files: list[str] = []
    cred_dir = Path(settings.credential_dir).expanduser()
    if not cred_dir.is_absolute():
        cred_dir = Path(__file__).resolve().parent.parent / cred_dir
    candidates = [cred_dir / f"{label}.info"]
    if platform == "qoder":
        # qoder:<掩码> → 凭据文件用裸标签 <掩码>.qoder.json
        bare = label.split(":", 1)[1] if ":" in label else label
        candidates.append(cred_dir / f"{bare}.qoder.json")
    for path in candidates:
        try:
            if path.is_file():
                path.unlink()
                removed_files.append(path.name)
        except Exception:
            pass

    store.delete_account(label)
    if not label.startswith("qoder:"):
        store.delete_account(f"qoder:{label}")
    try:
        store.clear_renew_state(label, "WorkBuddy")
        store.clear_renew_state(label, "Qoder")
    except Exception:
        pass
    # 清掉账单缓存，别让已删账号的旧余额继续显示。
    try:
        from .app import _wb_balance_cache

        _wb_balance_cache.pop(label, None)
    except Exception:
        pass
    return {"ok": True, "label": label, "removed_files": removed_files}


def _recent_schedule_view(recent: dict) -> dict:
    """给 recent_schedule 的聚合项补免费池身份 + 倍率。

    R2.39b：用户要求「免费就免费，不免费写清楚倍率」。倍率优先用请求落库时
    记录的 price_factor 快照；老请求没记快照时回退到模型目录当前倍率。
    免费池判定始终只认 freepool.is_official_free。
    """
    from .freepool import is_official_free
    # 倍率索引：(platform, model) → price_factor
    catalog: dict[tuple[str, str], float | None] = {}

    def _put(plat: str, mid: str | None, factor) -> None:
        if mid:
            catalog[(plat or "workbuddy", mid)] = factor

    # ① DB 模型表（探针标定后的本地目录）
    try:
        for r in store.list_models():
            _put(r["platform"] or "workbuddy", r["model_name"], r["price_factor"])
    except Exception:
        pass
    # ② 上游实时目录（线上 models 表可能是空的，上游目录才是真源）
    try:
        from . import workbuddy_upstream as _wb
        for r in _wb.catalog():
            _put("workbuddy", r.get("model_name"), r.get("credits_factor"))
    except Exception:
        pass
    try:
        from . import qoder_upstream as _qd
        for r in _qd.catalog():
            _put("qoder", r.get("model_name"), r.get("credits_factor"))
    except Exception:
        pass
    # R2.49：当前冷却中的 (账号, 模型) → 到期时刻 + 原因。前端据此给
    # 「最近 N 分钟实际调度」里不可用账号的 chip 标红并写明原因，
    # 与仍可用的账号一眼区分（用户诉求：191 触发 429 后要标红）。
    cooldowns: dict[tuple[str | None, str | None], dict] = {}
    try:
        import time as _time
        for cd in store.list_cooldowns(now=_time.time()):
            cooldowns[(cd.get("account_label"), cd.get("model_name"))] = cd
    except Exception:
        pass
    for it in recent.get("items") or []:
        mid = it.get("model_name")
        it["is_free_pool"] = bool(is_official_free(mid))
        if it.get("price_factor") is None:
            it["price_factor"] = catalog.get(
                (it.get("platform") or "workbuddy", mid))
        cd = cooldowns.get((it.get("account_label"), mid))
        it["cooldown_until"] = float(cd["until_at"]) if cd and cd.get("until_at") else None
        it["unavailable_reason"] = (cd.get("reason") or "")[:120] if cd else ""
    return recent


@admin.get("/model-names")
async def api_model_names(request: Request) -> dict:
    """R2.66：真实模型 id → 显示名（唯一映射，供前端所有展示点统一用）。

    `hunyuan-chat` 这类 id 是底层唯一键（DB/API/调度全靠它，绝不改写），
    目录里的 `name`（如 Hunyuan-Turbos）才是给人看的显示名。前端一次性取这张表，
    所有展示位置走同一个 modelDisp()，不再出现「同一模型两种名字」。
    取不到目录时返回空表——前端原样显示 id，不会报错。
    """
    require_admin_token(request)
    names: dict[str, str] = {}
    # R2.68：统一走 display_model()——它会给重名模型（hy4flash-free / hy4flash
    # 都叫「Hy4 flash」）加消歧后缀，前后端同一口径，不再各算各的。
    from .display import display_model
    mid_set: set[str] = set()
    for mod in ("workbuddy_upstream", "qoder_upstream"):
        try:
            from importlib import import_module
            for m in import_module("." + mod, "gateway").catalog():
                mid = m.get("model_name")
                if mid and str(mid) not in mid_set:
                    mid_set.add(str(mid))
                    names[str(mid)] = display_model(str(mid))
        except Exception:
            pass
    return {"ok": True, "names": names}


@admin.get("/models")
async def api_models(request: Request) -> dict:
    require_admin_token(request)
    # R2.51：模型页有 low/high 两个 tab，各自看本档位的真实调度。默认 low 兼容旧调用。
    mode = (request.query_params.get("mode") or "low").lower()
    if mode not in ("low", "high"):
        mode = "low"
    public_model = settings.high_model if mode == "high" else settings.low_model
    # R2.79：首次预览含同步拉 9 账号余额，先在线程里算好填进 2s 缓存，
    # 后面 _preview_call(_active_preview/blocked) 全命中缓存、不再堵事件循环。
    # 走 _preview_call 以兼容老测试把 _active_preview mock 成无参 lambda。
    await asyncio.to_thread(_preview_call, _active_preview, mode)
    rows = store.list_models()
    if not rows:
        # R1.3：live 分支（线上实际走这条）已在 _live_models 里挂了实测价格，
        # 这里再兜一次底，保证「当前模型」卡片永远显示本次免费/扣费而非「未标价」。
        try:
            recent = _recent_schedule_view(
                store.recent_schedule(window_minutes=5, public_model=public_model))
        except Exception:
            recent = {"window_minutes": 5, "total": 0, "items": [], "segments": []}
        blocked = _preview_call(_preview_blocked, mode)
        # R2.54：high 档只显示路由页 high 强模型清单「已启用」的模型（含 Qoder），
        # 不再把 low 的全部 WorkBuddy 目录（连 hy4flash-free）搬过来。
        # _live_models() 返回的缓存 list 改元素会污染缓存 → low 先拷贝。
        if mode == "high":
            items = _high_model_items()
        else:
            items = [dict(it) for it in _live_models()]
        # R2.55：对勾口径统一到「最近一次真实调用的模型」（与日志同一口径）。
        # 仅当该模型确实在当前档位清单里才采用，否则回退 preview（避免空勾选）。
        preview = _preview_call(_active_preview, mode)
        fallback = _active_model_for(mode, preview)
        active_name = _active_model_resolved(
            recent, fallback, [it.get("model_name") for it in items])
        # R2.54：大小写不敏感匹配（high 清单 Qoder id 与 preview 可能仅大小写不同）。
        active_lc = str(active_name).lower() if active_name else ""
        for it in items:
            it["active"] = (not blocked and bool(active_lc)
                            and str(it.get("model_name") or "").lower() == active_lc)
        items = _attach_preview_price(items, preview)
        active_acc = _active_account_for(mode, preview)
        return {"items": items,
                "active_account": active_acc,
                "blocked": blocked,
                "recent_schedule": recent,
                "mode": mode,
                "enabled_models": _enabled_model_items(mode),
                "manual_model": _current_manual_model(mode),
                "account_pin": _account_pin_view(mode)}
    import time
    # P48：这里原来用 effective_model()（P15 手动锁/默认值），和接入页的
    # _active_upstream_model()（问调度器实际会选谁）口径不同 —— 同一个"当前模型"
    # 在模型 tab 显示 Hy4 flash、接入 tab 显示 space-bunny，用户以为出 bug。
    # 统一改成调度器口径；_active_upstream_model 定义在下方，运行时已解析，可前向调用。
    now = time.time()
    # R2.55：先取本档最近真实调度（对勾口径），窗口内无请求再回退 preview 预测。
    try:
        recent = _recent_schedule_view(
            store.recent_schedule(window_minutes=5, public_model=public_model))
    except Exception:
        recent = {"window_minutes": 5, "total": 0, "items": [], "segments": []}
    active_preview = _preview_call(_active_preview, mode)
    # R2.55：recent 模型必须落在本档实际清单里才采用，否则回退 preview。
    _fallback_active = _active_model_for(mode, active_preview)
    if mode == "high":
        _candidate_names = [it.get("model_name") for it in _high_model_items()]
    else:
        _candidate_names = [r["model_name"] for r in rows]
    active = _active_model_resolved(recent, _fallback_active, _candidate_names)
    blocked = _preview_call(_preview_blocked, mode)
    if blocked:
        active = None
    # R2.54：high 档同 live 分支——只显示路由页配置的强模型清单，不用 DB 全量目录。
    if mode == "high":
        items = _high_model_items()
        # R2.54：与 live 分支一致标 active（否则 DB 分支对勾永不显示）。
        # 大小写不敏感匹配：清单里的 id 与 preview.model_name 可能仅大小写不同
        # （WB glm-5.3-flash / Qoder GLM-5.3-Flash）。
        active_lc = str(active or "").lower()
        for it in items:
            it["active"] = (not blocked and bool(active_lc)
                            and str(it.get("model_name") or "").lower() == active_lc)
        items = _attach_preview_price(items, active_preview)
        active_acc = _active_account_for(mode, active_preview)
        return {"items": items, "active_account": active_acc,
                "blocked": blocked, "recent_schedule": recent,
                "mode": mode, "enabled_models": _enabled_model_items(mode),
                "manual_model": _current_manual_model(mode),
                "account_pin": _account_pin_view(mode)}
    items = []
    # R2.69：DB 分支（mock / 目录暂时拉不到时）原先 display_name 硬填 model_name，
    # 把 models 表 raw 里已存的真实显示名盖掉——模型 tab 就露出 hunyuan-chat 而不是
    # Hunyuan-Turbos。统一走 display_name 唯一口径映射表（与账号 tab/modelDisp 同源）。
    name_map = _model_display_names()
    for r in rows:
        promo = r["promotion_until"]
        promo_status = "—"
        if promo is not None:
            promo_status = "生效中" if promo > now else "已过期"
        mid = r["model_name"]
        items.append({
            "platform": r["platform"],
            "model_name": mid,
            "display_name": name_map.get(str(mid).lower(), mid),
            "public_name": r["public_name"],
            "is_free": (None if r["is_free"] is None else bool(r["is_free"])),
            "price_factor": r["price_factor"],        # 目录倍率（非扣费）
            "pricing": "unknown" if r["price_factor"] is None
                       else ("free" if r["price_factor"] == 0 else "fixed"),
            "promotion_until": promo,
            "promotion_status": promo_status,
            "tools": None if r["tools"] is None else bool(r["tools"]),
            "image": None if r["image"] is None else bool(r["image"]),
            "context_window": r["context_window"],
            "description": None,
            "badge": None,
            "kind": "chat",
            "recommended": True,
            "is_default": False,
            "fetched_at": r["fetched_at"],
            # R2.55：大小写不敏感（recent 里的模型名与目录 id 仅大小写不同时也要勾上）
            "active": bool(active) and str(r["model_name"]).lower() == str(active).lower(),
        })
    # 把预览候选的实测价格挂到 active 项上（只挂 active，避免影响列表排序）
    _attach_preview_price(items, active_preview)
    active_acc = _active_account_for(mode, active_preview)
    return {"items": items, "active_account": active_acc,
            "blocked": blocked,
            "recent_schedule": recent,
            "mode": mode,
            "enabled_models": _enabled_model_items(mode),
            "manual_model": _current_manual_model(mode),
            "account_pin": _account_pin_view(mode)}


def _temp_disabled_models() -> list[dict]:
    """R2.60：当前「临时禁用」的模型（来自 cooldowns 里带临时禁用标记的行）。

    按 model 聚合：一个模型可能在多个账号上被禁用，前端只关心「这个模型能不能用」，
    所以给出最早解禁的时间 + 影响到的账号数。
    """
    import time as _t

    from . import scheduler as SCHED
    from .store import store

    now = _t.time()
    agg: dict[str, dict] = {}
    try:
        rows = store.list_cooldowns(now)
    except Exception:
        return []
    for r in rows:
        if not SCHED._is_temp_disabled(r.get("reason")):
            continue
        mid = str(r.get("model_name") or "")
        if not mid:
            continue
        it = agg.setdefault(mid, {"model": mid, "until_at": float(r["until_at"]),
                                  "accounts": 0})
        it["until_at"] = min(it["until_at"], float(r["until_at"]))
        it["accounts"] += 1
    return sorted(agg.values(), key=lambda x: x["model"])


def _model_dispatch_state() -> dict[str, str]:
    """{小写 model id: 'temp'|'perm'|'dead'}，给模型列表/实际调度区打「已禁用」徽标用。"""
    state: dict[str, str] = {}
    try:
        cfg = router.load_config()
        for mid in (cfg.get("disabled_models") or []):
            state[str(mid).lower()] = "perm"
        # R2.104：上游已下架（自动拉黑）。用 dead 与用户手动 perm 区分开，
        # 否则用户在界面上看到「已停用」会以为自己关过它。
        for it in (cfg.get("dead_models") or []):
            if isinstance(it, dict) and it.get("model"):
                state.setdefault(str(it["model"]).lower(), "dead")
    except Exception:
        pass
    for it in _temp_disabled_models():
        state.setdefault(str(it["model"]).lower(), "temp")
    return state


def _dead_models() -> list[dict]:
    """R2.104：上游已下架被自动拉黑的模型清单（给后台展示/手动恢复）。"""
    try:
        items = router.load_config().get("dead_models") or []
    except Exception:
        return []
    return [it for it in items if isinstance(it, dict)]


def _model_dispatch_info() -> dict:
    """R2.60：模型页要的两块数据——临时禁用清单 + 各模型禁用状态。

    R2.104 追加 dead_models：上游声明模型不存在、被自动拉黑的 (平台, 模型)。
    """
    return {
        "temp_disabled": _temp_disabled_models(),
        "dead_models": _dead_models(),
        "dispatch_state": _model_dispatch_state(),
    }


@admin.post("/models/dispatch")
async def api_model_dispatch(request: Request) -> dict:
    """R2.60：禁用 / 恢复某个模型参与调度。

    body: {model, action: "temp"|"perm"|"restore", hours?: 24}

    - temp    → 写 cooldowns（不是 disabled_models），到点自动恢复；不跳页面刷新；
    - perm    → 写 disabled_models，路由页那一行同步显示「已停用」；
    - restore → 两处一起清掉（临时禁用可能同时存在多个账号，全部清）。

    R2.60 同时修了「路由页点启用/停用整页跳动」：这个接口只返回新状态，
    前端就地改按钮与徽标，不再 load("routes") 重绘整个页面。
    """
    require_admin_token(request)
    import time as _t

    from . import scheduler as SCHED
    from .store import store

    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="invalid json")
    body = body or {}
    model = str(body.get("model") or "").strip()
    action = str(body.get("action") or "").strip().lower()
    if not model:
        raise HTTPException(status_code=400, detail="model required")
    if action not in ("temp", "perm", "restore"):
        raise HTTPException(status_code=400, detail="action must be temp|perm|restore")

    cfg = router.load_config()
    disabled = [str(x) for x in (cfg.get("disabled_models") or [])]
    same = lambda a, b: str(a).lower() == str(b).lower()  # noqa: E731

    if action == "restore":
        disabled = [x for x in disabled if not same(x, model)]
        cfg["disabled_models"] = disabled
        # R2.104：顺手清掉「上游已下架」自动拉黑（用户点了恢复就是想再试一次）。
        # 不清的话模型页上点了恢复、调度池里仍然没它，看着像按钮失灵。
        dead = [it for it in (cfg.get("dead_models") or []) if isinstance(it, dict)]
        cfg["dead_models"] = [it for it in dead if not same(it.get("model") or "", model)]
        router.save_config(cfg)
        removed = 0
        try:
            for label in [r.get("account_label") for r in store.list_cooldowns()
                          if same(r.get("model_name") or "", model)
                          and SCHED._is_temp_disabled(r.get("reason"))]:
                if label:
                    store.clear_cooldown(str(label), model)
                    removed += 1
        except Exception:
            pass
        return {"ok": True, "action": action, "model": model,
                "labels": [r.get("account_label") for r in store.list_cooldowns()
                           if same(r.get("model_name") or "", model)],
                "cleared_accounts": removed,
                **_model_dispatch_info()}

    if action == "perm":
        if not any(same(x, model) for x in disabled):
            disabled.append(model)
        cfg["disabled_models"] = disabled
        # R2.104：手动永久禁用时，把自动拉黑记录一起清掉，避免同一模型
        # 在清单里出现两条（用户看到的「已停用」来源应该只有一处）。
        dead = [it for it in (cfg.get("dead_models") or []) if isinstance(it, dict)]
        cfg["dead_models"] = [it for it in dead if not same(it.get("model") or "", model)]
        router.save_config(cfg)
        # 永久禁用时把残留的临时禁用一起清掉，免得「恢复了临时、永久还拦着」的困惑。
        try:
            for r in store.list_cooldowns():
                if same(r.get("model_name") or "", model) and \
                        SCHED._is_temp_disabled(r.get("reason")):
                    store.clear_cooldown(str(r.get("account_label") or ""), model)
        except Exception:
            pass
        return {"ok": True, "action": action, "model": model, **_model_dispatch_info()}

    # temp：写冷却表，默认 24 小时
    try:
        hours = float(body.get("hours") or SCHED.TEMP_DISABLE_HOURS_DEFAULT)
    except (TypeError, ValueError):
        hours = SCHED.TEMP_DISABLE_HOURS_DEFAULT
    hours = max(0.5, min(24 * SCHED.TEMP_DISABLE_MAX_DAYS, hours))
    until = _t.time() + hours * 3600
    reason = f"{SCHED.TEMP_DISABLE_PREFIX}（{hours:g} 小时）"
    # 只对「当前真能参与调度」的账号写冷却：给读不到账单的账号写没意义，
    # 反过来还会在账号页显示一串莫名的冷却行。
    # 口径与 scheduler._candidate_pool 一致：WB / Qoder 的 known_accounts()
    # 都是 {label: path}，取 keys() 才是冷却表里的 account_label。
    labels: list[str] = []
    try:
        from .workbuddy_upstream import known_accounts
        from . import qoder_upstream as qu

        for lb in list(known_accounts().keys()) + list(qu.known_accounts().keys()):
            if lb not in labels:
                labels.append(lb)
    except Exception:
        labels = []
    if not labels:
        # 兜底：凭据目录读不到时用库里已登记的账号，宁可少写也别一个都不写。
        labels = [r["label"] for r in store.list_accounts() if r.get("label")]
    for label in labels:
        try:
            store.set_cooldown(str(label), model, until, reason)
        except Exception:
            pass
    store.log_schedule("dispatch", f"{model} 临时禁用 {hours:g} 小时（{len(labels)} 个账号）",
                       "info")
    return {"ok": True, "action": action, "model": model, "until_at": until,
            "hours": hours, **_model_dispatch_info()}


@admin.get("/models/dispatch")
async def api_model_dispatch_list(request: Request) -> dict:
    """R2.60：临时禁用的模型清单（模型页顶部「恢复默认」按钮据此显示）。"""
    require_admin_token(request)
    return {"ok": True, **_model_dispatch_info()}


# ---------- R2.105：切换前探活 ----------

# 一个账号上探不通，换账号再试几次。为什么不是「换模型」：
# 失败原因可能是这个账号额度用完/凭据失效，而不是模型坏了——
# 那种情况下换账号就好了，换模型是误伤。所以先穷尽账号，再判定模型不可用。
SWITCH_CHECK_MAX_ACCOUNTS = 2

# 探活结果对用户的说法（前端也能自己拼，但后端给一份保证口径统一）
_KIND_TEXT = {
    "dead_model": "上游已下架该模型",
    "quota": "额度或频率已用完",
    "auth": "账号凭据失效",
    "other": "探活失败",
}


def _switch_candidates(mode: str) -> list[dict]:
    """切换列表：本档位当前可切、按倍率从低到高。

    与模型页列表同一口径（前端模型列表就是按 price_factor 升序的），
    这样「探不通换下一个」换到的，正是用户在界面上看到的下一行。
    """
    cfg = router.load_config()
    disabled = {str(x) for x in (cfg.get("disabled_models") or [])}
    dead = {(str(it.get("platform") or "").lower(), str(it.get("model") or ""))
            for it in (cfg.get("dead_models") or []) if isinstance(it, dict)}
    try:
        view = _model_view(est_tokens=200, include_qoder=(mode == "high"))
    except Exception:
        return []
    out: list[dict] = []
    for m in view:
        mid = str(m.get("model") or "")
        plat = str(m.get("platform") or "workbuddy").lower()
        if not mid or mid in disabled:
            continue
        if (plat, mid) in dead or ("", mid) in dead:
            continue
        out.append(m)
    # _model_view 已经按 (置顶, 免费档, cost, 名字) 排好；这里再按倍率升序稳定排一次，
    # 让「下一个」严格等于「倍率更低的那个」。倍率缺失的排最后（与前端 999 口径一致）。
    out.sort(key=lambda m: (m.get("factor") if m.get("factor") is not None else 999.0,
                            str(m.get("model"))))
    return out


def _accounts_for_switch(plat: str, mode: str) -> list[str]:
    """探活该用哪些账号：优先该模型所在平台、状态为 ok 的账号。

    只看 auth_status=ok —— 401 的账号探什么都会失败，拿它探活等于把所有模型
    都判成坏的（R2.102 口径：凭据失效优先级最高）。
    """
    try:
        accts = store.list_accounts()
    except Exception:
        accts = []
    ok: list[str] = []
    for a in accts:
        label = str(a.get("label") or "")
        if not label:
            continue
        # 只排除明确的失效/停用；unknown 仍可试（冷启动时新账号就是 unknown，
        # 一刀切排除会导致「刚加的账号永远探不到」）。
        if str(a.get("auth_status") or "").lower() in ("expired", "disabled"):
            continue
        if a.get("enabled") in (0, False):
            continue
        if str(a.get("platform") or "workbuddy").lower() != plat:
            continue
        ok.append(label)
    return ok


def _probe_one_model(model_name: str, platform: str) -> dict:
    """在一个平台上探活某模型：逐个账号试，任一成功即算可用。

    返回 {model, platform, ok, kind, error, account}。
    """
    from . import probe as PROBE

    labels = _accounts_for_switch(platform, "low")
    if not labels:
        return {"model": model_name, "platform": platform, "ok": False,
                "kind": "auth", "error": f"{platform} 没有状态正常的账号",
                "account": None}
    last: dict = {}
    for label in labels[:SWITCH_CHECK_MAX_ACCOUNTS]:
        r = PROBE.run_liveness(label, model_name)
        if r.get("ok"):
            return {"model": model_name, "platform": platform, "ok": True,
                    "kind": "ok", "error": None, "account": label}
        last = r
        last["account"] = label
    return {"model": model_name, "platform": platform, "ok": False,
            "kind": last.get("kind") or "other",
            "error": last.get("error"), "account": last.get("account")}


@admin.post("/models/switchcheck")
async def api_model_switch_check(request: Request) -> dict:
    """R2.105：切模型之前先探一发，探不通就按倍率换下一个。

    body: {model, mode?: "low"|"high", max_try?: int}

    用户诉求（2026-12-06）：「以后在切模型之前是不是应该测试一下是否可用呢？」
    拍板口径：探测用最小化请求只验连通；探不通就按切换列表（倍率升序）换下一个。

    返回：
      target      最终建议切过去的模型（探通的第一个）；全都不通时 None
      target_meta 该模型在切换列表里的元信息（platform / factor / display_name）
      tried       探过的模型列表，每项带 ok/kind/error/account —— 前端据此说明
      skipped     因为不可用被跳过的（带原因）
      all_ok      是否目标模型一次就通（前端可据此决定要不要提示「已自动切换」）

    注意：本接口**只探测、不写配置**。写置顶由前端拿到 target 后再调
    POST /schedule，这样「探测」与「改配置」两件事分开，重试/取消都不会留脏状态。
    """
    require_admin_token(request)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="invalid json")
    body = body or {}
    want = str(body.get("model") or "").strip()
    mode = str(body.get("mode") or "low").lower()
    if mode not in ("low", "high"):
        mode = "low"
    if not want:
        raise HTTPException(status_code=400, detail="model required")
    try:
        max_try = int(body.get("max_try") or 4)
    except (TypeError, ValueError):
        max_try = 4
    max_try = max(1, min(10, max_try))

    cands = _switch_candidates(mode)
    by_name = {str(m.get("model") or "").lower(): m for m in cands}

    # 从用户点的那个模型开始，按切换列表顺序往下走（倍率升序）。
    start = next((i for i, m in enumerate(cands)
                  if str(m.get("model") or "").lower() == want.lower()), None)
    if start is None:
        # 用户点的模型不在可切列表里（被禁用/已下架/目录里没有）→ 说明白，不瞎探。
        return {
            "ok": True, "mode": mode, "wanted": want,
            "target": None, "target_meta": None, "tried": [], "skipped": [],
            "all_ok": False,
            "reason": "该模型当前不可切换（可能已禁用、已下架或不在目录里）",
        }

    queue = [cands[start]] + [m for m in cands if m is not cands[start]]
    tried: list[dict] = []
    skipped: list[dict] = []
    target: dict | None = None

    for m in queue[:max_try]:
        mid = str(m.get("model") or "")
        plat = str(m.get("platform") or "workbuddy").lower()
        # 探活要真打上游，同步网络调用 → 必须 to_thread（本项目 C4-A 判例）
        r = await asyncio.to_thread(_probe_one_model, mid, plat)
        r["display_name"] = m.get("display_name") or mid
        r["factor"] = m.get("factor")
        tried.append(r)
        if r.get("ok"):
            target = r
            break
        skipped.append({
            "model": mid,
            "display_name": r["display_name"],
            "platform": plat,
            "kind": r.get("kind"),
            "reason": _KIND_TEXT.get(str(r.get("kind")), "探活失败"),
        })
        # 模型不存在 → 顺手拉黑，别让它下次再被挑出来（R2.104 同一套口径）
        if r.get("kind") == "dead_model":
            try:
                from .scheduler import mark_dead_model
                # Candidate 从 router 模块取（模块级），不从 .router 直接 import：
                # 后者在 app→admin 的挂载链上会撞循环导入。
                from . import router as router_mod

                mark_dead_model(router_mod.Candidate(
                    account_label=str(r.get("account") or ""),
                    platform=plat, model_name=mid, public_name=None,
                    balance=None, balance_unit=None, auth_status="ok",
                    is_free=None, price_factor=m.get("factor"),
                    promotion_until=None, tools=True, image=False,
                    context_window=None, price_fetched_at=None,
                ), str(r.get("error") or ""))
            except Exception:
                pass

    return {
        "ok": True,
        "mode": mode,
        "wanted": want,
        "target": target["model"] if target else None,
        "target_meta": ({"model": target["model"], "platform": target["platform"],
                         "display_name": target["display_name"],
                         "factor": target["factor"]} if target else None),
        "tried": tried,
        "skipped": skipped,
        # 选中的正好是用户点的那个 → 不需要提示「已自动切换」
        "all_ok": bool(target and str(target["model"]).lower() == want.lower()),
        "reason": None if target else "候选模型全部探活失败",
    }


def _current_manual_model(mode: str = "low") -> str | None:
    """R2.51：某档位当前置顶的模型，前端据此显示恢复按钮。

    与 app._manual_model_for 同一口径：新键 manual_model_<mode> 优先，
    回退旧 manual_model（老配置兼容）。
    """
    try:
        from .app import _manual_model_for
        return _manual_model_for(router.load_config(), mode)
    except Exception:
        return None


def _account_pin_view(mode: str = "high") -> dict | None:
    """R2.106：某档位当前「模型→账号」固定。只 high 有值，low 恒 None。

    与 app.build_plan 同口径读 account_pin_high。结构 {"model","account"}，
    非法/老配置一律返回 None，前端据此渲染「自动调度（默认）」。
    """
    if mode != "high":
        return None
    pin = router.load_config().get("account_pin_high")
    if isinstance(pin, dict) and pin.get("model") and pin.get("account"):
        return {"model": str(pin["model"]), "account": str(pin["account"])}
    return None


@admin.get("/free-forecast")
async def api_free_forecast(request: Request) -> dict:
    """免费池健康度 + 耗尽预测（R1.1）。估算值，样本不足时如实说明。"""
    require_admin_token(request)
    from . import forecast
    return {"ok": True, **forecast.forecast()}


@admin.get("/state")
async def api_state(request: Request) -> dict:
    """当前生效模型（后台手动切换的结果）+ 默认值，供前端显示。"""
    require_admin_token(request)
    from . import modelstate
    from .workbuddy_upstream import DEFAULT_MODEL
    snap = modelstate.state_snapshot()
    # 顶栏要能一眼看出「当前是哪个平台、哪个账号」，不用点进账号页（P16/P19）
    account = None
    # R2.79：调度预览含同步上游调用，整段挪到线程，一次拿到候选 + 当前选择。
    cands, act, active_model, blocked = await asyncio.to_thread(
        lambda: (get_candidates({}), _active_upstream(), _active_upstream_model(),
                 _preview_blocked()))
    try:
        # R2.44：**删掉「余额最多」兜底**。调度器没有选中任何账号（锁定账号
        # 不可用、全部账号被剔除）时，旧代码会挑一个余额最多的候选当作
        # 「当前账号」显示——那既不是调度结果，也永远不会被真正使用，
        # 用户看到「已锁定到 134」正是这类幽灵账号（余额 None 全为 -1，
        # max() 直接返回列表第一个）。没有选中就显示没有。
        if act.get("account"):
            account = {
                "label": act.get("account"),
                "platform": act.get("platform"),
                "platform_label": act.get("platform_label"),
                "selected": bool(snap.get("active_account")),
                "count": len(cands),
            }
        elif snap.get("active_account"):
            # 手动锁定了账号、但调度预览算不出候选（目录/账单异常）：
            # 锁定这件事本身是真的，如实显示这个账号，不要显示别的号。
            lb = str(snap.get("active_account"))
            hit = next((c for c in cands if c.account_label == lb), None)
            account = {
                "label": lb,
                "platform": (hit.platform if hit else "workbuddy"),
                "platform_label": platform_label(hit.platform if hit else "workbuddy"),
                "selected": True,
                "count": len(cands),
            }
    except Exception:
        account = None
    return {
        # P49：顶栏 chipModel 必须和接入页 / 模型页 / 路由页同一个口径。
        # 统一走 _active_upstream_model()（问调度器实际会选谁），不再用
        # effective_model()（P15 手动锁 / 默认值）——之前顶栏显示 Hy4 flash，
        # 接入页显示 space-bunny，用户以为两个模型对不上。
        "active_model": active_model,
        "default_model": DEFAULT_MODEL,
        "manual": snap.get("active_model") is not None,
        "updated_at": snap.get("updated_at"),
        "public_model": settings.public_model,
        "account": account,
        # R2.44：没有可用候选时的真实原因（顶栏据此显示「不可用」，而不是
        # 拿默认模型名假装正在服务）
        "blocked": blocked,
        # P49：后台线程状态一并透出。签到 / 凭据续期全靠这个线程，
        # 它要是没起来，页面却什么都不显示，用户只会以为「今天没邮件」。
        "background": _background_status(),
    }


def _background_status() -> dict[str, Any]:
    """后台维护线程的状态（跑没跑、下次签到时间、启动错误）。"""
    try:
        from . import background
        return background.status()
    except Exception as exc:  # noqa: BLE001
        return {"running": False, "error": "%s: %s" % (type(exc).__name__, exc)}


@admin.post("/model")
async def api_select_model(request: Request) -> dict:
    """手动切换上游模型（P15）。

    body: {"model": "<模型 id>"} 切换；{"model": null} 清除手动选择回默认。
    只允许切换到目录里真实存在的模型，避免写进不存在的 id 让上游 404。
    """
    require_admin_token(request)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="invalid json")
    model = (body or {}).get("model")
    from . import modelstate
    if model is None:
        modelstate.clear_active_model()
        return {"ok": True, **modelstate.state_snapshot()}
    if not isinstance(model, str) or not model.strip():
        raise HTTPException(status_code=400, detail="model must be a non-empty string")
    model = model.strip()
    # 只有真实模式才做目录校验（mock 本地开发无真实目录，允许任意 id）
    if settings.upstream == "workbuddy":
        from .workbuddy_upstream import catalog
        ids = {r["model_name"] for r in catalog()}
        if ids and model not in ids:
            raise HTTPException(status_code=400, detail=f"unknown model: {model}")
    modelstate.set_active_model(model)
    return {"ok": True, **modelstate.state_snapshot()}


@admin.get("/routes")
async def api_routes(request: Request) -> dict:
    require_admin_token(request)
    cfg = router.load_config()
    # R2.79：一次线程切换拿模型+账号，避免两次同步调度预览各拉一遍余额。
    active_model, active_account = await active_model_account_async()
    return {
        "public_model": settings.public_model,
        # P49：和顶栏 / 接入页 / 模型页统一口径，不再用 effective_model()。
        "active_model": active_model,
        **cfg,
        # P49：后台任务状态（自动签到 / 凭据续期）。放在 **cfg 之后，
        # 免得被 cfg 里的同名键覆盖。
        "background": _background_status(),
        # P49：当前上游账号，与顶栏/模型页/接入页同一口径。
        "active_account": active_account,
    }


# ---------- P33/P34/P35/P37/P41：调度、探针、账号同步 ----------
def _model_view(est_tokens: int = 200, *, include_qoder: bool = False) -> list[dict]:
    """模型视图：目录 + 价格曲线 + 禁用状态 + 生效顺序。

    排序规则和调度器一致（auto：本次预计扣费升序；ordered：按后台拖拽的顺序），
    页面上看到的顺序就是实际调用的顺序，不用猜。

    P41：`cost` 不再是「这个模型免费吗」，而是「**跑这个长度的请求**要花多少」。
    免费只是一段长度区间（实测各模型 110~460 token 不等），所以必须带长度。

    R2.37：`include_qoder=True` 时合并 Qoder 目录（high 清单按平台勾选要用）。
    默认 False，避免探针/定价页多出没标定价格的 Qoder 模型。
    """
    from . import costmodel
    from .freepool import is_official_free
    from .store import store
    from .workbuddy_upstream import catalog

    cfg = router.load_config()
    disabled = set(cfg.get("disabled_models") or [])
    order = [str(x) for x in (cfg.get("model_order") or [])]
    order_idx = {m: i for i, m in enumerate(order)}
    strategy = (cfg.get("strategy") or "auto").lower()
    manual_model = cfg.get("manual_model") or None

    curves = costmodel.all_curves()
    # 「本次免费」的判定也按长度来：free_upto 是这个模型已知的免费长度上限。
    free_models = {mid for mid, c in curves.items() if c.free_upto >= est_tokens}

    # R2.37：合并两平台目录，供 high 清单按平台勾选。Qoder 模型此前不进
    # _model_view，导致 high 配了 Qoder 独有模型（如 DeepSeek-V4-Pro）却看不见。
    # 两个目录的模型名实测不重名（Qoder 14 个全独有），不会覆盖。
    all_models = [dict(m, platform="workbuddy") for m in catalog()]
    if include_qoder:
        from . import qoder_upstream as qu
        try:
            all_models += [dict(m, platform="qoder") for m in qu.catalog()]
        except Exception:
            pass

    items: list[dict] = []
    for m in all_models:
        if (m.get("kind") or "chat") != "chat":
            continue
        mid = m.get("model_name") or ""
        curve = curves.get(mid)
        factor = m.get("credits_factor")
        est_cost = curve.cost_at(est_tokens) if curve else None
        if est_cost is None:
            cost = factor if factor is not None else 9.99
        else:
            cost = est_cost
        items.append({
            "model": mid,
            "platform": m.get("platform") or "workbuddy",
            "display_name": m.get("display_name") or mid,
            "factor": factor,
            "measured_credit": curve.measured_min_credit if curve else None,
            "measured_at": None,
            "free": mid in free_models,
            # R2.39：官方免费池身份（只认 freepool 真源），与「本次免扣」分开。
            "is_free_pool": is_official_free(mid),
            "free_upto": curve.free_upto if curve else 0,
            "always_free": bool(curve and curve.always_free),
            "flat_credit": curve.flat_credit if curve else None,
            "points": len(curve.points) if curve else 0,
            "measured": bool(curve and curve.points),
            "disabled": mid in disabled,
            "manual": mid == manual_model,
            "tools": bool(m.get("tools", True)),
            "image": bool(m.get("image", False)),
            "est_cost": est_cost,
            "cost": round(float(cost), 4),
            "badge": m.get("badge"),
        })

    def key(it: dict) -> tuple:
        if it.get("manual"):
            rank = -1                       # 置顶的手动指定永远排第一
        elif strategy == "ordered" and it["model"] in order_idx:
            rank = order_idx[it["model"]]
        else:
            rank = 10_000
        return (rank, 0 if it["free"] else 1, it["cost"], it["model"])

    items.sort(key=key)
    for i, it in enumerate(items):
        it["rank"] = i + 1
    return items


@admin.get("/schedule")
async def api_schedule(request: Request) -> dict:
    """调度面板（P37）：策略、模型顺序、探针结果、冷却表、账号池、调度日志。"""
    require_admin_token(request)
    from . import costmodel
    from .store import store

    cfg = router.load_config()
    from . import modelstate
    # P41：预览用的请求长度。免费是一段长度区间，所以「谁最便宜」跟长度有关，
    # 页面上要给用户一个切换长度的入口。
    est_tokens = _preview_tokens(request)
    curves = costmodel.all_curves()
    # R1：两个模式的 profile 一起给前端，路由页要分区展示（low 策略 / high 强模型清单）。
    profiles = cfg.get("profiles") or {}
    low_prof = dict(profiles.get("low") or {})
    high_prof = dict(profiles.get("high") or {})
    # R2.79：调度预览含同步上游调用，挪到线程。
    sched_active_model, sched_active_account = await active_model_account_async()
    return {
        "strategy": cfg.get("strategy", "auto"),
        # R2.65：账号亲和开关（默认开启）。
        "session_affinity": bool(cfg.get("session_affinity", True)),
        "model_order": list(cfg.get("model_order") or []),
        # R2.6：low 列表显示顺序（纯 UI，不参与调度）。非空=用户拖过并锁定。
        "ui_low_order": list(cfg.get("ui_low_order") or []),
        # R1：low / high 两套配置。顶层键仍是 low 的镜像（兼容旧前端与 mock 路径）。
        "profiles": {
            "low": {
                "allow_paid": bool(low_prof.get("allow_paid", True)),
                "strategy": low_prof.get("strategy", "auto"),
                "model_order": list(low_prof.get("model_order") or []),
            },
            "high": {
                "allow_paid": bool(high_prof.get("allow_paid", True)),
                "strategy": high_prof.get("strategy", "ordered"),
                # high 的强模型清单 = model_order（Q3 拍板：勾选 DeepSeek 4.1Flash / 4Pro）
                "model_order": list(high_prof.get("model_order") or []),
            },
        },
        # R1：隐藏的上游笼统别名（auto/default/快速…），前端不再展示这些。
        "hidden_models": list(cfg.get("hidden_models") or []),
        # R1：high 积分预警阈值（百分比，不写死数字）
        "low_balance_alert": dict(cfg.get("low_balance_alert") or {}),
        "disabled_models": list(cfg.get("disabled_models") or []),
        # P40：手动指定模型（置顶，不是独占）
        "manual_model": cfg.get("manual_model") or None,
        # R2.51：low / high 各自独立的置顶（模型页两个 tab 读写这两个）
        "manual_model_low": cfg.get("manual_model_low") or None,
        "manual_model_high": cfg.get("manual_model_high") or None,
        # P15 遗留的「完全手动锁」还在不在？在的话要提示用户清掉——
        # 它会让整个自动调度失效（免费优先/轮转/付费兜底全都不生效）。
        "legacy_lock": modelstate.active_model(),
        "free_first": bool(cfg.get("free_first", True)),
        "allow_paid": bool(cfg.get("allow_paid", True)),
        "fact_preamble": bool(cfg.get("fact_preamble", True)),
        "est_tokens": est_tokens,
        # R2.35：轮转公平窗口（分钟）；0=退回历史累计口径。
        "rotation_window_minutes": int(cfg.get("rotation_window_minutes", 30)),
        "probe": {
            "enabled": bool(cfg.get("probe_enabled", True)),
            "mode": str(cfg.get("probe_mode", "coldstart")),  # R2.36
            "ttl": int(cfg.get("probe_ttl", 3600)),
            "budget_per_hour": int(cfg.get("probe_budget_per_hour", 12)),
            "top_k": int(cfg.get("probe_top_k", 6)),
        },
        "models": _model_view(est_tokens, include_qoder=True),
        # R2.37：high 平台过滤——只勾 Qoder 时 high 严格只用 Qoder（不可用就报错）。
        # 空数组 = 未配置 = 保持旧行为（不过滤）。
        "high_enabled_platforms": [
            str(x) for x in (high_prof.get("enabled_platforms") or [])
        ],
        # R2.5：近 7 天各模型实际调用次数（分 low/high），前端据此把
        # low/high 列表排成「实际调用情况」的顺序，而不是字典序。
        "model_calls": store.model_call_counts(7),
        "probes": store.list_probes()[:80],
        "pricing": {
            mid: {
                "points": len(c.points),
                "free_upto": c.free_upto,
                "flat_credit": c.flat_credit,
                "max_tokens": c.measured_max_tokens,
                "min_credit": min((p.credit for p in c.points), default=None),
                "max_credit": max((p.credit for p in c.points), default=None),
            }
            for mid, c in curves.items()
        },
        "cooldowns": store.list_cooldowns(),
        "accounts": [
            {k: v for k, v in r.items()
             if k in ("label", "platform", "enabled", "balance", "source", "expires_at",
                      "last_sync_at", "nickname", "note", "quota", "auth_status")}
            for r in store.list_accounts()
        ],
        "log": store.list_schedule_log(40),
        # P49：后台任务状态（自动签到 / 凭据续期），路由页展示。
        "background": _background_status(),
        # P49：当前上游模型 + 账号，和顶栏/模型页/接入页同一口径。
        # R2.79：一次线程切换拿到，避免同步调度预览堵事件循环。
        "active_model": sched_active_model,
        "active_account": sched_active_account,
        # R2.59：每日积分消耗上限（策略区第一行）。today 是当天已消耗，
        # 两个平台各自累计、不混加，前端按比例画进度条。
        "daily_credit_cap": _daily_cap_view(),
    }


def _daily_cap_view() -> dict[str, Any]:
    """策略区「每日积分消耗上限」的展示数据（已消耗 + 配置）。"""
    from .store import store

    cfg = router.load_config().get("daily_credit_cap") or {}
    if not isinstance(cfg, dict):
        cfg = {}
    eff = router_mod.daily_cap_effective(cfg)
    try:
        by_platform = store.credit_today_by_platform()
    except Exception:
        by_platform = {}
    return {
        "enabled": eff["enabled"],
        "limit": eff["limit"],          # 生效值（基础 + 当日加码），供拦截口径一致
        "base": eff["base"],            # 持久基础值（默认 200）
        "extra": eff["extra"],          # 当日临时加码（次日自动归零）
        "extra_day": eff["extra_day"],
        "scope": str(cfg.get("scope") or "platform"),  # R2.100：platform/global
        "today": {
            "workbuddy": float(by_platform.get("workbuddy", 0.0) or 0.0),
            "qoder": float(by_platform.get("qoder", 0.0) or 0.0),
        },
    }


def _preview_tokens(request: Request) -> int:
    """后台预览用的请求长度（?tokens=800）。默认 200（典型短请求）。"""
    try:
        raw = request.query_params.get("tokens")
        if raw:
            return max(0, min(200000, int(raw)))
    except (TypeError, ValueError):
        pass
    return 200


@admin.post("/schedule")
async def api_save_schedule(request: Request) -> dict:
    """保存调度策略（P37）：模型顺序、禁用列表、免费优先、付费兜底、探针参数。"""
    require_admin_token(request)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="invalid json")
    body = body or {}
    cfg = router.load_config()

    if "strategy" in body:
        strategy = str(body["strategy"]).lower()
        if strategy not in ("auto", "ordered"):
            raise HTTPException(status_code=400, detail="strategy must be auto|ordered")
        cfg["strategy"] = strategy
    if "session_affinity" in body:
        # R2.65：账号亲和开关，默认开启。
        cfg["session_affinity"] = bool(body["session_affinity"])
    if "model_order" in body:
        order = body["model_order"]
        if not isinstance(order, list):
            raise HTTPException(status_code=400, detail="model_order must be a list")
        cfg["model_order"] = [str(x) for x in order]
    if "ui_low_order" in body:
        # R2.6：low 列表显示顺序，纯 UI，不写进 profiles、不参与调度。
        order = body["ui_low_order"]
        if not isinstance(order, list):
            raise HTTPException(status_code=400, detail="ui_low_order must be a list")
        cfg["ui_low_order"] = [str(x) for x in order]
    if "disabled_models" in body:
        disabled = body["disabled_models"]
        if not isinstance(disabled, list):
            raise HTTPException(status_code=400, detail="disabled_models must be a list")
        cfg["disabled_models"] = [str(x) for x in disabled]
    def _validate_model_id(mid: str, allow_qoder: bool = False) -> str:
        # 只允许指定目录里真实存在的模型，避免写个不存在的 id 让上游 404。
        if settings.upstream == "workbuddy":
            from .workbuddy_upstream import catalog
            ids = {r.get("model_name") for r in catalog()}
            # R2.54：high 档允许 Qoder 模型（DeepSeek-Flash / GLM-5.3-Flash
            # 等），这些不在 workbuddy catalog 里。放开 Qoder 目录再校验。
            if allow_qoder:
                try:
                    from . import qoder_upstream as qu
                    ids |= {r.get("model_name") for r in qu.catalog()}
                except Exception:
                    pass
            if ids and mid not in ids:
                raise HTTPException(status_code=400, detail=f"unknown model: {mid}")
        return mid

    def _set_manual(key: str, value: Any, allow_qoder: bool = False) -> None:
        if value is None or (isinstance(value, str) and not value.strip()):
            cfg[key] = None
        else:
            cfg[key] = _validate_model_id(str(value).strip(), allow_qoder=allow_qoder)

    # R2.51：low / high 各自独立的置顶。新前端写 manual_model_low/high；
    # 旧 manual_model 保留兼容——写它等于同时设置两档（老前端/测试仍可用）。
    if "manual_model" in body:
        # 旧键照写（老测试/老前端读它断言）；同时同步两档，行为等价于旧版「全局生效」。
        # 同时设置两档时放开 Qoder（因为可能同步给 high）。
        # 注意：老调用方只传 manual_model，body 里未必有 _low/_high 键 → 用同一个值。
        _legacy_pin = body["manual_model"]
        _set_manual("manual_model", _legacy_pin, allow_qoder=True)
        _set_manual("manual_model_low", _legacy_pin, allow_qoder=True)
        _set_manual("manual_model_high", _legacy_pin, allow_qoder=True)
    if "manual_model_low" in body:
        _set_manual("manual_model_low", body["manual_model_low"])
        # 用新键 = 分档语义，清掉旧全局键，免得另一档被旧值回退影响。
        cfg["manual_model"] = None
    if "manual_model_high" in body:
        # R2.54：high 清单含 Qoder 模型，校验时放开 Qoder 目录。
        _set_manual("manual_model_high", body["manual_model_high"], allow_qoder=True)
        cfg["manual_model"] = None
    if "account_pin_high" in body:
        # R2.106：HIGH 档「模型→账号」固定。只 high，low 不读写。
        # None / 空 = 清除绑定，恢复默认自动调度。
        raw = body["account_pin_high"]
        if raw is None or (isinstance(raw, dict)
                           and not (str(raw.get("model") or "").strip()
                                    and str(raw.get("account") or "").strip())):
            cfg["account_pin_high"] = None
        elif isinstance(raw, dict):
            mid = _validate_model_id(str(raw["model"]).strip(), allow_qoder=True)
            account = str(raw["account"]).strip()
            # 账号必须在真实凭据池里（WB + Qoder），避免写个旧账号/错别字导致
            # 绑定永远不命中。口径与 dispatch temp 的账号枚举一致。
            known: set[str] = set()
            try:
                from .workbuddy_upstream import known_accounts as wb_accounts
                from . import qoder_upstream as qu
                known |= set(wb_accounts().keys())
                known |= set(qu.known_accounts().keys())
            except Exception:
                pass
            if known and account not in known:
                raise HTTPException(status_code=400, detail=f"unknown account: {account}")
            cfg["account_pin_high"] = {"model": mid, "account": account}
        else:
            raise HTTPException(status_code=400, detail="account_pin_high must be object|null")
    if body.get("clear_legacy_lock"):
        # 清掉 P15 遗留的「完全手动锁」——它会让整个自动调度失效。
        from . import modelstate
        modelstate.clear_active_model()
    for key in ("free_first", "allow_paid", "fact_preamble", "probe_enabled"):
        if key in body:
            cfg[key] = bool(body[key])
    if "probe_ttl" in body:
        cfg["probe_ttl"] = max(300, int(body["probe_ttl"]))
    if "probe_budget_per_hour" in body:
        cfg["probe_budget_per_hour"] = max(0, min(200, int(body["probe_budget_per_hour"])))
    if "probe_top_k" in body:
        cfg["probe_top_k"] = max(1, min(36, int(body["probe_top_k"])))
    # R2.35：轮转窗口 0-1440 分钟；0=退回历史累计（回滚开关）。
    if "rotation_window_minutes" in body:
        cfg["rotation_window_minutes"] = max(0, min(1440, int(body["rotation_window_minutes"])))
    # R2.36：探针模式限枚举，防止写入非法值让 probe 逻辑走错分支。
    if "probe_mode" in body:
        mode = str(body["probe_mode"]).lower()
        cfg["probe_mode"] = mode if mode in ("coldstart", "all") else "coldstart"

    # R1：分模式配置。high 独立于顶层键（顶层 = low 镜像），
    # 后台写 high 时只改 profiles.high，不会被 save_config 的 low 兼容层覆盖。
    profiles = cfg.setdefault("profiles", {})
    low_prof = profiles.setdefault("low", {})
    high_prof = profiles.setdefault("high", {})
    for mode, target in (("low", low_prof), ("high", high_prof)):
        patch = body.get("profiles", {}).get(mode) if isinstance(body.get("profiles"), dict) else None
        if not isinstance(patch, dict):
            continue
        if "allow_paid" in patch:
            target["allow_paid"] = bool(patch["allow_paid"])
        if "strategy" in patch:
            st = str(patch["strategy"]).lower()
            if st not in ("auto", "ordered"):
                raise HTTPException(status_code=400, detail=f"{mode}.strategy must be auto|ordered")
            target["strategy"] = st
        if "model_order" in patch:
            if not isinstance(patch["model_order"], list):
                raise HTTPException(status_code=400, detail=f"{mode}.model_order must be a list")
            target["model_order"] = [str(x) for x in patch["model_order"]]
        if "enabled_platforms" in patch:
            # R2.37：high 平台过滤白名单。只允许 workbuddy/qoder，空数组=不过滤（保持旧行为）。
            ep = patch["enabled_platforms"]
            if not isinstance(ep, list):
                raise HTTPException(status_code=400,
                                    detail=f"{mode}.enabled_platforms must be a list")
            clean = [str(x).lower() for x in ep if str(x).lower() in ("workbuddy", "qoder")]
            target["enabled_platforms"] = list(dict.fromkeys(clean))  # 去重保序
        if mode == "low":
            # 顶层键是 low 的镜像（router.save_config 的兼容层会用顶层覆盖 low），
            # 所以 low 改这里时必须同时写顶层，否则刚改的 profiles.low 会被顶层的旧值盖回去。
            for key in ("allow_paid", "strategy", "model_order"):
                if key in patch:
                    cfg[key] = target[key]
    if "low_balance_alert" in body and isinstance(body["low_balance_alert"], dict):
        alert = dict(cfg.get("low_balance_alert") or {})
        alert.update(body["low_balance_alert"])
        # 比值钳到 (0,1]，窗口天数为正；防止前端误填 100 当 100%。
        alert["ratio"] = max(0.001, min(1.0, float(alert.get("ratio", 0.1))))
        alert["window_days"] = max(1, min(60, int(alert.get("window_days", 7))))
        alert["enabled"] = bool(alert.get("enabled", True))
        cfg["low_balance_alert"] = alert
    if "hidden_models" in body and isinstance(body["hidden_models"], list):
        cfg["hidden_models"] = [str(x) for x in body["hidden_models"]]
    # R2.59：每日积分消耗上限。limit 只允许正整数（前端「+200」是累加，
    # 每次都给绝对新值，这里不做加法——避免两个标签页连点算两遍）。
    if "daily_credit_cap" in body and isinstance(body["daily_credit_cap"], dict):
        cap = dict(cfg.get("daily_credit_cap") or {})
        patch = body["daily_credit_cap"]
        if "limit" in patch:
            try:
                limit = int(float(patch["limit"]))
            except (TypeError, ValueError):
                raise HTTPException(status_code=400, detail="cap limit must be a number")
            if limit < 1 or limit > 1000000:
                raise HTTPException(status_code=400, detail="cap limit out of range")
            cap["limit"] = limit
        if "enabled" in patch:
            cap["enabled"] = bool(patch["enabled"])
        # R2.100：生效范围 platform（各平台各自 limit）/ global（合计 limit）。
        if "scope" in patch:
            scope = str(patch["scope"])
            cap["scope"] = scope if scope in ("platform", "global") else "platform"
        cap.setdefault("limit", 200)
        cap.setdefault("enabled", False)
        cap.setdefault("scope", "platform")
        cfg["daily_credit_cap"] = cap

    router.save_config(cfg)
    return {"ok": True, **cfg, "models": _model_view()}


@admin.post("/daily-cap-extra")
async def api_daily_cap_extra(request: Request) -> dict:
    """R2.63：当日临时加码 / 恢复。

    body: {action:"add", amount:200} 累加；{action:"clear"} 清空。
    加码只写带日期的 state，次日自动归零；绝不改持久的 router.json。
    """
    require_admin_token(request)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="invalid json")
    cfg = router.load_config().get("daily_credit_cap") or {}
    eff = router_mod.daily_cap_effective(cfg)
    action = str((body or {}).get("action") or "")
    if action == "add":
        try:
            amount = float((body or {}).get("amount") or 200)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="amount must be a number")
        if amount <= 0 or amount > 1000000:
            raise HTTPException(status_code=400, detail="amount out of range")
        eff = router_mod.daily_cap_set_extra(eff["extra"] + amount, cfg)
    elif action == "clear":
        eff = router_mod.daily_cap_clear_extra(cfg)
    else:
        raise HTTPException(status_code=400, detail="unknown action")
    return {"ok": True, "cap": _daily_cap_view()}


def _run_probe_sync(top_k: int) -> dict:
    """同步跑一轮探针（在 to_thread 里调用，绝不占事件循环）。

    C4-A / 判例C：`refresh_pool()` 内部 `list(iter_sse())` -> `urlopen(timeout=20)`，
    6 个模型串行 ≈ 42s；`catalog()` 撞上 60s TTL 过期也会同步 `urlopen(20s)`。
    这些上游 IO 必须整体挪出事件循环，否则静态页面/登录/纯 DB API 一起转圈。
    """
    from . import probe as PROBE
    from .workbuddy_upstream import catalog, known_accounts

    models = [m.get("model_name") for m in catalog()
              if (m.get("kind") or "chat") == "chat" and m.get("model_name")]
    models = models[:top_k]
    if not list(known_accounts()) or not models:
        return {"ok": False, "error": "没有账号或没有候选模型"}
    result = PROBE.refresh_pool(models)
    # _model_view 内部调 _active_preview 会同步拉余额，必须在同一线程里算完。
    return {**result, "models": _model_view()}


def _run_health_probe_sync() -> dict:
    """同步做一次健康探测（在 to_thread 里调用，绝不占事件循环）。"""
    from . import probe as PROBE
    from .workbuddy_upstream import known_accounts

    accounts = list(known_accounts())
    if not accounts:
        return {"ok": False, "error": "没有可用账号"}
    mid = PROBE.health_probe_model()
    if not mid:
        return {"ok": False, "error": "没有免费模型可探"}
    result = PROBE.health_check(accounts[0], mid)
    return {**result, "account": accounts[0], "model": mid}


@admin.post("/probe")
async def api_run_probe(request: Request) -> dict:
    """手动跑一轮探针（P34）：量出哪些模型真的免费。

    探针自己也要花钱，所以受「每小时预算」限制；额度用完会直接告诉你。
    同步探针整段 to_thread（C4-A 判例C），返回结构与 offload 前完全一致。
    """
    require_admin_token(request)
    cfg = router.load_config()
    top_k = int(cfg.get("probe_top_k", 6))
    return await asyncio.to_thread(_run_probe_sync, top_k)


@admin.post("/probe/health")
async def api_run_health_probe(request: Request) -> dict:
    """R2.36：手动用官方免费模型做一次链路健康探测（不花积分）。

    同步健康探测 to_thread（C4-A 判例C）。
    """
    require_admin_token(request)
    return await asyncio.to_thread(_run_health_probe_sync)


@admin.get("/probe")
async def api_probe_list(request: Request) -> dict:
    require_admin_token(request)
    from .store import store

    return {"items": store.list_probes()[:120]}


# P41：价格标定。免费是一段长度区间，单点探测只能测到一个长度，
# 所以这里一次打多档长度，把模型的价格曲线测出来。
# 成本：每模型约 0.01~0.15 积分（各档长度分别计费），受校准次数限制。
#
# **异步**（P41 线上实测后改的）：一次标定 = N 模型 × 5 档 = 5N 次真实请求，
# 实测每次约 7 秒（2 模型 10 次用了 70 秒）。同步接口会让浏览器干等好几分钟，
# 用户以为卡死。所以 POST 立刻返回、后台线程跑、GET 轮询进度。


@admin.post("/pricing/calibrate")
async def api_pricing_calibrate(request: Request) -> dict:
    """启动一次价格标定（后台跑，立刻返回）。"""
    require_admin_token(request)
    from . import pricing_task
    from .workbuddy_upstream import catalog

    try:
        body = await request.json()
    except Exception:
        body = {}
    body = body or {}

    catalog_ids = [m.get("model_name") for m in catalog()
                   if (m.get("kind") or "chat") == "chat" and m.get("model_name")]
    wanted = body.get("models")
    if isinstance(wanted, list) and wanted:
        models = [str(m) for m in wanted if str(m) in catalog_ids]
    else:
        limit = int(body.get("limit") or 8)
        models = catalog_ids[:max(1, min(36, limit))]

    if not models:
        return {"ok": False, "error": "没有候选模型"}

    result = pricing_task.start(models)
    return {"ok": True, **result}


@admin.get("/pricing/calibrate")
async def api_pricing_calibrate_status(request: Request) -> dict:
    """标定进度。"""
    require_admin_token(request)
    from . import pricing_task

    return {"ok": True, **pricing_task.snapshot()}


@admin.post("/pricing/reset")
async def api_pricing_reset(request: Request) -> dict:
    """清空价格观测点（重新标定前先清干净）。"""
    require_admin_token(request)
    from . import costmodel
    from .store import store

    try:
        body = await request.json()
    except Exception:
        body = {}
    model = (body or {}).get("model")
    n = store.clear_pricing_points(model)
    costmodel.reload()
    return {"ok": True, "cleared": n, "models": _model_view()}


@admin.get("/config")
async def api_config(request: Request) -> dict:
    """接入页需要的真实配置块（P16）。

    用户反馈：「应该提供对应配置项的一键复制（包括真实的 key），而不是复制之后
    还要拆开一个一个输入」。所以这里把每个客户端的完整配置拼好返回，前端只负责
    渲染 + 复制，不做二次拼接。

    安全：与后台同一套令牌鉴权；未配置 GATEWAY_API_KEY 时明说「本机未启用鉴权」，
    不编造一个假 key。
    """
    require_admin_token(request)
    base = public_base(request)
    api_base = f"{base}/v1"
    key = settings.api_key or ""
    key_line = key or "（本机未配置 GATEWAY_API_KEY）"
    model = settings.public_model
    # P49：接入页也带当前上游账号，与顶栏/模型页同源。
    # R2.79：一次线程切换拿模型+账号，避免同步调度预览堵事件循环。
    cfg_model, active_acc = await active_model_account_async()
    instr = str(CLIENT_PROJECT_DIR / "docs" / "examples" / "codex-gateway-instructions.md")

    # P20/P22：手机 App 必须走 HTTPS（iOS ATS / Android cleartext 默认禁明文 http）。
    # 首选固定域名（sslip.io + Let's Encrypt，不依赖任何隧道进程，重启也不变）；
    # 只有固定域名不可用时才退回 Cloudflare quick tunnel（域名随进程重启而变）。
    from .tunnel import fixed_https_base, quick_tunnel_url

    fixed = fixed_https_base()
    tunnel = "" if fixed else quick_tunnel_url()
    https_base = fixed or tunnel
    https_api = f"{https_base}/v1" if https_base else ""
    mobile_api = https_api or api_base
    # P38：固定 HTTPS 与反代推断出来的接口地址常常是同一个（都带 /gw 前缀）。
    # 两栏一模一样时只留「接口地址」一栏，不然用户会以为是两个地址。
    same_as_api = https_api and https_api.rstrip("/") == api_base.rstrip("/")
    if fixed:
        mobile_note = "固定 HTTPS 域名（重启不变）"
    elif tunnel:
        mobile_note = "HTTPS 隧道（重启后域名会变）"
    else:
        mobile_note = "未检测到 HTTPS 入口，手机 App 可能连不上"

    blocks = [
        {
            "id": "openai",
            "title": "通用 OpenAI 兼容",
            "hint": "任何支持自定义 OpenAI 接口的客户端都能填这四项",
            "code": (
                "{\n"
                f'  "base_url": "{api_base}",\n'
                f'  "api_key": "{key_line}",\n'
                f'  "model": "{model}"\n'
                "}"
            ),
        },
        {
            "id": "workbuddy",
            "title": "WorkBuddy 自定义模型",
            "hint": "设置 → 模型 → 自定义模型 → 添加，按行填",
            # 逐项对照表：宁可横向滚动，也不要让「标签 + 地址」折成两行
            "nowrap": True,
            "code": (
                "供应商      Custom / 自定义（OpenAI 兼容）\n"
                "模型名      " + model + "\n"
                f"Base URL    {api_base}\n"
                "接口路径    /chat/completions\n"
                f"API Key     {key_line}\n"
                "工具调用    开启\n"
                "图片输入    开启（当前模型支持时）"
            ),
        },
        {
            "id": "workbuddy-json",
            "title": "WorkBuddy models.json",
            "hint": "粘到 ~/.workbuddy/models.json 的数组里，不用在界面逐项填",
            "code": (
                "[\n"
                "  {\n"
                f'    "id": "{model}",\n'
                '    "name": "Personal Agent Gateway",\n'
                '    "vendor": "Custom",\n'
                f'    "url": "{api_base}/chat/completions",\n'
                f'    "apiKey": "{key_line}",\n'
                '    "supportsToolCall": true,\n'
                '    "supportsImages": true,\n'
                '    "supportsReasoning": false,\n'
                '    "useCustomProtocol": true,\n'
                '    "maxOutputTokens": 0\n'
                "  }\n"
                "]"
            ),
        },
        {
            "id": "qoder",
            "title": "Qoder 自定义模型",
            "hint": "设置 → 模型 → 添加模型 → Provider 选 OpenAI Compatible",
            # P43：Qoder 桌面端（Node/undici）聊天必带 31 个工具 + developer 角色，
            # 之前每次都被上游 11128 拒掉；现已做角色适配，可用。
            "nowrap": True,
            "code": (
                "供应商      OpenAI Compatible\n"
                "接口类型    Chat Completions API（不是 Responses API）\n"
                "Base URL    " + api_base + "\n"
                "Model ID    " + model + "\n"
                f"API Key     {key_line}\n"
                "上下文窗口  128000\n"
                "视觉        开启\n"
                "思考模式    关闭"
            ),
        },
        {
            "id": "codex-cli",
            "title": "Codex CLI",
            "hint": "整份存成 ~/.codex/gateway.config.toml，然后 codex --profile gateway",
            "code": (
                "# ~/.codex/gateway.config.toml（整份覆盖，无需再设环境变量）\n"
                f'model = "{model}"\n'
                'model_provider = "gateway"\n'
                'sandbox_mode = "danger-full-access"\n'
                'approval_policy = "never"\n'
                f'model_instructions_file = "{instr}"\n'
                "include_permissions_instructions = false\n"
                "include_apps_instructions = false\n"
                "include_collaboration_mode_instructions = false\n"
                "\n[skills]\ninclude_instructions = false\n"
                "\n[skills.bundled]\nenabled = false\n"
                "\n[features]\nplugins = false\nmemories = false\nhooks = false\n"
                "\n[mcp_servers.node_repl]\nenabled = false\n"
                "\n[mcp_servers.code-review-graph]\nenabled = false\n"
                "\n[model_providers.gateway]\n"
                'name = "gateway"\n'
                f'base_url = "{api_base}"\n'
                'wire_api = "responses"\n'
                "requires_openai_auth = false\n"
                f'http_headers = {{ Authorization = "Bearer {key_line}" }}\n'
            ),
        },
        {
            "id": "codex-app",
            "title": "Codex App（桌面客户端）",
            "hint": "App 只读顶层 ~/.codex/config.toml；先备份原文件再整份替换",
            "code": (
                "# ~/.codex/config.toml（App 专用顶层配置）\n"
                f'model = "{model}"\n'
                'model_provider = "gateway"\n'
                'sandbox_mode = "danger-full-access"\n'
                'approval_policy = "never"\n'
                f'model_instructions_file = "{instr}"\n'
                "include_permissions_instructions = false\n"
                "include_apps_instructions = false\n"
                "include_collaboration_mode_instructions = false\n"
                "\n[features]\nplugins = false\nmemories = false\nhooks = false\n"
                "\n[skills]\ninclude_instructions = false\n"
                "\n[skills.bundled]\nenabled = false\n"
                "\n[model_providers.gateway]\n"
                'name = "gateway"\n'
                f'base_url = "{api_base}"\n'
                'wire_api = "responses"\n'
                "requires_openai_auth = false\n"
                f'http_headers = {{ Authorization = "Bearer {key_line}" }}\n'
            ),
        },
        {
            "id": "chatbox",
            "title": "Chatbox（手机端）",
            "hint": mobile_note,
            "code": (
                "API 模式      OpenAI API Compatible\n"
                f"API 域名      {mobile_api.rsplit('/v1', 1)[0]}\n"
                f"API Path      {mobile_api}\n"
                f"API Key       {key_line}\n"
                f"模型          {model}"
            ),
        },
        {
            "id": "curl",
            "title": "命令行验证",
            "hint": "返回一段 JSON 即连通；不需要另配环境变量",
            "code": (
                f"curl -s {api_base}/chat/completions \\\n"
                f'  -H "Authorization: Bearer {key_line}" \\\n'
                '  -H "Content-Type: application/json" \\\n'
                f'  -d \'{{"model":"{model}","messages":[{{"role":"user","content":"你好"}}]}}\''
            ),
        },
    ]
    return {
        "public_model": model,
        # R1：对外现在有两个模型名（low / high），接入页要一起给，
        # 否则用户只会把 low 填进客户端，永远用不到 high 的强模型策略。
        "low_model": settings.low_model,
        "high_model": settings.high_model,
        "api_key": key,
        "api_key_set": bool(key),
        "base_url": base,
        "api_base": api_base,
        "admin_url": f"{base}/admin",
        "upstream": settings.upstream,
        # P38：接入页「模型名」一行要同时说明「客户端填什么」和「背后实际是谁」，
        # 否则模型自述（P36）说的是上游模型，用户填的却是 personal-agent，两边对不上。
        "active_model": cfg_model,
        # P49：当前实际会选的账号（与顶栏/模型页同源）。
        "active_account": active_acc,
        # P20：手机端地址（HTTPS 隧道优先）+ 为什么必须 HTTPS 的一句话
        "access": {
            "direct_api": api_base,
            "https_api": "" if same_as_api else https_api,
            "mobile_api": mobile_api,
            "fixed_host": fixed,
            "tunnel_host": tunnel,
            "https_kind": "fixed" if fixed else ("tunnel" if tunnel else ""),
            "same_as_api": same_as_api,
            "note": mobile_note,
        },
        "blocks": blocks,
    }


def _active_upstream() -> dict[str, Any]:
    """全站唯一的「当前上游」口径来源（P49）：模型 + 账号一体。

    返回调度器此刻实际会选的那个候选：
      {"model": "hy4flash-free", "account": "<掩码账号>",
       "platform": "workbuddy", "platform_label": "WorkBuddy"}

    P49 之前只统一了**模型**口径（P40 接入页 → P48 模型页 → P49 顶栏/路由页），
    **账号**口径没管：顶栏按「余额最多」挑一个账号展示，而调度器是按
    「本次预计扣费升序 + 轮转摊平」挑的，两者经常不是同一个账号 —— 用户
    看顶栏以为在用 A 账号，实际请求打的是 B 账号。模型和账号本来就是一次
    选择的结果，必须同源。

    mock 模式没有真实候选，只给对外模型名（手动锁优先）。
    """
    out: dict[str, Any] = {
        "model": None, "account": None, "platform": None, "platform_label": None,
        "blocked": None,
    }
    if settings.upstream != "workbuddy":
        # mock 模式的手动锁走 modelstate（app.build_plan 也是这么读的），
        # 顶栏要尊重它，否则测试 / 本地开发里点了手动切换却显示没变。
        model = settings.public_model
        try:
            from . import modelstate
            model = modelstate.active_model() or model
        except Exception:
            pass
        out["model"] = model
        return out
    try:
        from . import scheduler as SCHED
        cand = SCHED.preview_candidate()
        if cand is not None:
            out["model"] = cand.model_name
            out["account"] = cand.account_label
            out["platform"] = cand.platform
            try:
                out["platform_label"] = platform_label(cand.platform)
            except Exception:
                out["platform_label"] = cand.platform
            return out
    except Exception:
        pass
    try:
        from .workbuddy_upstream import effective_model
        out["model"] = effective_model()
    except Exception:
        out["model"] = settings.public_model
    # R2.44：走到这里说明调度器一个候选都给不出来。模型名只是「默认值」，
    # 不代表在服务——一并带上原因，页面据此显式报「不可用」。
    out["blocked"] = _preview_blocked()
    return out


async def active_upstream_async() -> dict[str, Any]:
    """R2.79：`_active_upstream()` 走调度器预览会同步拉账号余额（8.3s），
    挪到线程里跑，避免堵住事件循环导致管理页整体转圈。"""
    return await asyncio.to_thread(_active_upstream)


def _active_upstream_account() -> dict[str, Any] | None:
    """当前调度会选中的账号（给模型 tab 卡片显示用）。

    与 `_active_upstream()` 同源，模型和账号永远说的是同一次选择。
    """
    act = _active_upstream()
    if not act.get("account"):
        return None
    return {
        "label": act.get("account"),
        "platform": act.get("platform"),
        "platform_label": act.get("platform_label"),
    }


async def active_model_account_async() -> tuple[str, dict[str, Any] | None]:
    """R2.79：一次 to_thread 拿到 (当前模型, 当前账号)，供 async 路由复用。

    调同步的 `_active_upstream_model()` / `_active_upstream_account()`（而非直接
    用 `_active_upstream()` 的返回值）——保持 P49 全站唯一口径的契约：老测试与
    调用方 mock `_active_upstream_model` 时这里也跟着变，四处永远同源。
    两个 helper 内部都调 `_active_upstream()`，打包进一次线程切换。
    """
    def _both():
        return _active_upstream_model(), _active_upstream_account()

    return await asyncio.to_thread(_both)


def _active_upstream_model() -> str:
    """全站唯一的「当前上游模型」口径来源（P49）。

    返回调度器此刻实际会选的上游模型 id（mock 模式返回对外模型名）。
    四个页面都调这一个函数，杜绝同一模型在不同 tab 显示不一致：
      - 顶栏 chip      → api_state
      - 模型 tab        → api_models / _live_models
      - 接入 tab        → api_config
      - 路由 tab        → api_routes

    历史：P40 修了接入页、P48 修了模型页，但顶栏 state 与路由页 routes
    仍用 `effective_model()`（P15 手动锁 / 环境变量默认值），于是顶栏显示
    Hy4 flash、接入页显示 space-bunny。P49 把剩下两处也收编到本函数。
    定义在下方、被上面的接口前向调用：Python 运行时解析名字，无问题。
    """
    model = _active_upstream().get("model")
    return model or settings.public_model


@admin.post("/test")
async def api_self_test(request: Request) -> dict:
    """真跑一次最小对话（P16）：返回 AI 的实际回复 + 实际上游模型 + 耗时 + 扣费。

    为什么不只 ping：用户要「返回模型名称（ai 回复的）才能判断」，只有真正走完
    上游一次请求才能证明 key、路由、模型、计费都是通的。
    """
    require_admin_token(request)
    from .workbuddy_upstream import credit_from_usage, effective_model

    started = time.monotonic()
    payload = {
        "model": settings.public_model,
        "messages": [{"role": "user", "content": "只回复四个字：连接正常"}],
        "max_tokens": 64,
        "temperature": 0,
    }
    try:
        # C4-A / 判例C：build_nonstream_response 是同步上游请求，
        # async 路由里直调会堵死事件循环（R2.17/R2.79 同类）。挪到线程。
        result = await asyncio.to_thread(UPSTREAM.build_nonstream_response, payload)
    except Exception as e:  # 上游错误原样回给后台，方便判断是限流还是配置错
        return {
            "ok": False,
            "error": str(e)[:300],
            "latency_ms": int((time.monotonic() - started) * 1000),
        }
    msg = ((result.get("choices") or [{}])[0].get("message") or {})
    usage = result.get("usage") or {}
    used_model = effective_model() if settings.upstream == "workbuddy" else "mock"
    return {
        "ok": True,
        "reply": (msg.get("content") or "").strip() or "（空回复）",
        "model": used_model,
        "public_model": settings.public_model,
        "latency_ms": int((time.monotonic() - started) * 1000),
        "credit": credit_from_usage(usage),
        "usage": {
            "prompt_tokens": usage.get("prompt_tokens"),
            "completion_tokens": usage.get("completion_tokens"),
            "total_tokens": usage.get("total_tokens"),
        },
    }


@admin.get("/cache-hit-today")
async def api_cache_hit_today(request: Request) -> dict:
    """今日缓存命中汇总（R2.75）：记录 tab 顶部一行极简 pill 用。"""
    require_admin_token(request)
    return {"ok": True, **store.cache_hit_today()}


@admin.get("/switch-history")
async def api_switch_history(request: Request) -> dict:
    """最近的调度切换段（P48）：连续相同 (账号,模型) 折叠成一段。

    回答用户的问题「今天为什么从 176 切到 153」——每段带 reason（来自调度器
    落库的 choose_reason）和 switched_from（上一段是谁），不用再猜。
    """
    require_admin_token(request)
    try:
        limit = max(1, min(100000, int(request.query_params.get("limit", "300"))))
    except (TypeError, ValueError):
        limit = 300
    # R2.26：days 给定时按时间窗口取（最近 N 天全量），不再受 limit 条数限制。
    # 前端「最近使用」聚合需要看全一周，否则近期 low 密集会把 high 挤出窗口。
    days = None
    if "days" in request.query_params:
        try:
            days = max(1, min(90, int(request.query_params.get("days"))))
        except (TypeError, ValueError):
            days = None
    return {"ok": True, "items": store.switch_history(limit, days=days)}


@admin.get("/requests")
async def api_requests(request: Request) -> dict:
    require_admin_token(request)
    rows = store.list_requests(limit=100)
    return {"items": [{
        "id": r["id"],
        "created_at": r["created_at"],
        "public_model": r["public_model"],
        "platform": r["platform"],
        "model_name": r["model_name"],
        "account_label": r["account_label"],
        "choose_reason": r["choose_reason"],
        "status": r["status"],
        "error": r["error"],
        "latency_ms": r["latency_ms"],
        "token_estimate": r["token_estimate"],      # 估算（非账单）
        "price_factor": r["price_factor"],          # 目录倍率（非账单）
        "actual_credit": r["actual_credit"],        # 可取得的真实扣费；NULL=未知
        "cached_tokens": r.get("cached_tokens"),    # R2.75：本次缓存命中 token；NULL=未知
        "prompt_tokens": r.get("prompt_tokens"),    # R2.75：真实输入 token（缓存命中率分母）
        "ttfb_ms": r.get("ttfb_ms"),                # R2.80：首内容帧时延；NULL=没观测（≠0）
        "max_gap_ms": r.get("max_gap_ms"),          # R2.80：相邻内容帧最大间隔；NULL=没观测（≠0）
        "stream": bool(r["stream"]),
    } for r in rows]}


@admin.get("/security")
async def api_security(request: Request) -> dict:
    """「安全」页：当前会话 + 策略 + 最近登录/失败 + 封禁名单（P17）。"""
    from .admin_auth import security_snapshot
    require_admin_token(request)
    snap = security_snapshot(request)
    # R2.54：积分消耗提醒配置（安全页邮件区展示）
    try:
        ca = (router.load_config().get("credit_alert") or {})
        snap["credit_alert"] = {
            "enabled": bool(ca.get("enabled", True)),
            "step": float(ca.get("step", 100) or 100),
        }
    except Exception:
        snap["credit_alert"] = {"enabled": True, "step": 100}
    return snap


@admin.post("/security/unban")
async def api_unban(request: Request) -> dict:
    """解除某个 IP 的封禁（口令错误太多次时自己把自己锁了，得有出口）。"""
    require_admin_token(request)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="invalid json")
    ip = str((body or {}).get("ip") or "").strip()
    if not ip:
        raise HTTPException(status_code=400, detail="ip required")
    from .admin_auth import unblock
    unblock(ip)
    return {"ok": True, "ip": ip}


@admin.post("/security/email")
async def api_set_email(request: Request) -> dict:
    """保存「找回邮箱」（P20）。只存地址，SMTP 口令始终在 .env。"""
    from .admin_auth import mask_email, set_recipient

    require_admin_token(request)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="invalid json")
    try:
        addr = set_recipient(str((body or {}).get("email") or ""))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"ok": True, "email": addr, "masked": mask_email(addr)}


@admin.get("/mail-settings")
async def api_get_mail_settings(request: Request) -> dict:
    """读取 SMTP 配置（安全页用）。授权码只回「是否已设置」，绝不回明文。"""
    require_admin_token(request)
    from .mailer import MAIL_KEYS, _smtp_cfg
    from .store import store

    c = _smtp_cfg()
    out = {k: c[k] for k in ("host", "port", "user", "from", "ssl")}
    out["password_set"] = bool(c["password"])
    # 每个字段的来源：存库 or 环境变量（前端提示「留空沿用环境变量」）
    out["stored"] = {k: bool(store.get_setting("mail_" + k, "")) for k in MAIL_KEYS}
    return out


@admin.post("/mail-settings")
async def api_set_mail_settings(request: Request) -> dict:
    """保存 SMTP 配置到 SQLite settings 表。授权码留空 = 保留原值。"""
    require_admin_token(request)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="invalid json")
    body = body or {}
    from .mailer import MAIL_KEYS
    from .store import store

    # 只接受白名单键；授权码为空字符串时跳过写入（保留原值）。
    for k in MAIL_KEYS:
        if k not in body:
            continue
        val = body[k]
        if k == "smtp_password" and (val is None or str(val) == ""):
            continue
        if k == "smtp_ssl":
            val = "1" if str(val).lower() in ("1", "true", "yes", "on") else "0"
        else:
            val = str(val if val is not None else "").strip()
        store.set_setting("mail_" + k, val)
    from .mailer import mail_status
    return {"ok": True, **mail_status()}


# R2.54：每累计 N 积分提醒的配置（放 routes.json，安全页邮件区可改）。
@admin.get("/credit-alert")
async def api_get_credit_alert(request: Request) -> dict:
    require_admin_token(request)
    cfg = (router.load_config().get("credit_alert") or {})
    if not isinstance(cfg, dict):
        cfg = {}
    return {
        "enabled": bool(cfg.get("enabled", True)),
        "step": float(cfg.get("step", 100) or 100),
    }


@admin.post("/credit-alert")
async def api_set_credit_alert(request: Request) -> dict:
    require_admin_token(request)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="invalid json")
    body = body or {}
    cfg = router.load_config()
    try:
        step = float(body.get("step", 100) or 100)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="invalid step")
    if step <= 0 or step > 100000:
        raise HTTPException(status_code=400, detail="step out of range")
    cfg["credit_alert"] = {
        "enabled": bool(body.get("enabled", True)),
        "step": step,
    }
    router.save_config(cfg)
    return {"ok": True, **cfg["credit_alert"]}


@admin.post("/credit-report/send")
async def api_credit_report_send(request: Request) -> dict:
    """R2.59：手动发一封「当前积分消耗情况」邮件（积分消耗提醒弹窗里的按钮）。"""
    from .admin_auth import magic_recipient, mask_email
    from . import notify

    require_admin_token(request)
    to = magic_recipient()
    if not to:
        return {"ok": False, "error": "还没设置收件邮箱"}
    base = str(request.base_url).rstrip("/")
    try:
        from .admin_auth import absolute_base

        base = absolute_base(request)
    except Exception:
        pass
    link = f"{base}/admin?tab=routes"
    token = (settings.admin_token or "").strip()
    if token:
        import urllib.parse

        link += "&token=" + urllib.parse.quote(token, safe="")
    ok = notify.send_credit_report(cta="打开管理后台", link=link)
    if not ok:
        return {"ok": False, "to": mask_email(to),
                "error": "邮件没发出去：检查发件邮箱配置"}
    return {"ok": True, "to": mask_email(to)}


@admin.get("/credit-report/preview")
def api_credit_report_preview(request: Request) -> HTMLResponse:
    """R2.59：邮件预览（浏览器里直接看渲染效果，不发信、不产生任何记录）。"""
    from . import notify

    require_admin_token(request)
    html = notify.credit_report_preview_html(link="#")
    return HTMLResponse(html)


@admin.post("/security/email/test")
async def api_test_email(request: Request) -> dict:
    """发一封测试邮件，用来确认 SMTP 与收件箱都是通的。"""
    from .admin_auth import absolute_base, copy_link_for, magic_recipient, mask_email
    from .mailer import magic_mail, send

    require_admin_token(request)
    to = magic_recipient()
    if not to:
        return {"ok": False, "error": "还没设置收件邮箱"}
    ip = request.headers.get("x-real-ip") or (request.client.host if request.client else "")
    subject, text, html = magic_mail(
        f"{absolute_base(request)}/admin", minutes=0, ip=ip or "本机",
        ua="SMTP 测试", test=True, token=(settings.admin_token or ""),
        copy_link=copy_link_for(request, settings.admin_token or ""),
    )
    ok, msg = send(to, subject, text, html)
    return {"ok": ok, "to": mask_email(to), "message": msg}


# ---------------------------------------------------------------- P46 签到
@admin.get("/signin/status")
def api_signin_status(request: Request) -> dict:
    """后台维护任务状态 + 最近一次日报快照（只读，不含凭据）。"""
    require_admin_token(request)
    from . import background, daily_report

    state = daily_report._load_state()
    today = datetime.date.today().isoformat()
    entry = dict(state.get(today) or {})
    entry.pop("_done", None)
    return {
        "ok": True,
        "background": background.status(),
        "today": today,
        "snapshot": entry,
        "accounts": [
            {"app": p, "label": label} for p, label, _ in daily_report._accounts()
        ],
    }


@admin.post("/signin/run")
def api_signin_run(request: Request) -> dict:
    """手动触发一轮签到+日报（同步执行，约 10–60 秒；带 ?mail=1 才发信）。

    排在线程池里跑（同步 def），不堵事件循环。
    """
    require_admin_token(request)
    from . import daily_report

    mail = request.query_params.get("mail", "") in ("1", "true", "yes")
    try:
        return daily_report.run(mail=mail)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


# ---------------------------------------------------------------- R2.20 额度监控
@admin.get("/quota/status")
def api_quota_status(request: Request) -> dict:
    """额度监控状态 + 各账号最新快照 + 最近历史（只读，不含凭据）。

    `?label=xxx&limit=168` 可看单账号历史曲线数据。
    """
    require_admin_token(request)
    from . import daily_report
    from .store import store

    label = request.query_params.get("label", "").strip()
    if label:
        try:
            limit = min(int(request.query_params.get("limit", "168")), 1000)
        except ValueError:
            limit = 168
        return {
            "ok": True, "label": label,
            "latest": store.latest_quota(label),
            "history": store.quota_history(label, limit),
        }
    # 所有账号的最新一条
    out = []
    for _p, lbl, _path in daily_report._accounts():
        q = store.latest_quota(lbl)
        if q:
            out.append(q)
    return {"ok": True, "accounts": out, "count": len(out)}


@admin.post("/quota/run")
def api_quota_run(request: Request) -> dict:
    """手动触发一轮额度政策采集（同步只读，约数秒；带 ?mail=1 才发信）。

    `?force=1` 无视「当天已发」去重，立即重采重发（后台「发测试汇总」用）。
    兼容旧参数名 `force_summary`。
    """
    require_admin_token(request)
    from . import daily_report, quota_watch

    mail = request.query_params.get("mail", "") in ("1", "true", "yes")
    force = (request.query_params.get("force", "")
             or request.query_params.get("force_summary", "")) in ("1", "true", "yes")
    try:
        return quota_watch.run(send=daily_report.send_mail if mail else False,
                               force=force)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


# ---------------------------------------------------------------------------
# R2.61：定时任务 & 邮件的统一管理（「安全」页两个新区）
# ---------------------------------------------------------------------------
@admin.get("/tasks")
def api_tasks(request: Request) -> dict:
    """定时任务 + 邮件两份清单（含当前开关/间隔/上次运行）。"""
    require_admin_token(request)
    from . import background, tasks as TASKS

    snap = TASKS.snapshot()
    try:
        snap["runner"] = background.status()
    except Exception:
        snap["runner"] = {}
    return {"ok": True, **snap}


@admin.post("/tasks/{task_id}")
async def api_task_update(task_id: str, request: Request) -> dict:
    """改一个任务的开关 / 间隔 / 每日时刻 / 隔天天数。

    **不重启服务**：后台线程每轮都重读状态，下一轮就按新值跑。
    """
    require_admin_token(request)
    from . import tasks as TASKS

    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="invalid json")
    try:
        state = TASKS.set_task(task_id, body or {})
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"ok": True, "state": state, **TASKS.snapshot()}


@admin.post("/tasks/{task_id}/run")
def api_task_run(task_id: str, request: Request) -> dict:
    """手动立即跑一次（调试用，也让用户能验证「改完真的会跑」）。"""
    require_admin_token(request)
    from . import background as BG
    from . import tasks as TASKS

    runners = {
        "probe": BG._refresh_probes,
        "health": BG._run_health_probe,
        "freepool": BG._refresh_free_pool,
        "freewatch": BG._check_free_pool_available,
        "renew": BG._renew_credentials,
        "cleanup": BG._cleanup,
        "signin": lambda: BG._maybe_signin({}),
        "quota": lambda: BG._maybe_watch_quota({}),
    }
    fn = runners.get(task_id)
    if not fn:
        raise HTTPException(status_code=404, detail="unknown task")
    try:
        result = fn()
        TASKS.mark_run(task_id, "手动触发")
        return {"ok": True, "result": result if isinstance(result, dict) else {}}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


@admin.post("/mails/{mail_id}")
async def api_mail_update(mail_id: str, request: Request) -> dict:
    """开关一封邮件（停发某类提醒）。"""
    require_admin_token(request)
    from . import tasks as TASKS

    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="invalid json")
    try:
        TASKS.set_mail(mail_id, bool((body or {}).get("enabled", True)))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"ok": True, **TASKS.snapshot()}


@admin.get("/mails/{mail_id}/template")
def api_mail_template_get(mail_id: str, request: Request) -> dict:
    """读某封邮件的可编辑模板（标题 + 正文）+ 默认值 + 可用变量。"""
    require_admin_token(request)
    from . import mailtpl, tasks as TASKS

    if mail_id not in TASKS.MAIL_INDEX:
        raise HTTPException(status_code=404, detail="unknown mail")
    meta = TASKS.MAIL_INDEX[mail_id]
    return {
        "ok": True,
        "id": mail_id,
        "name": meta["name"],
        "editable": bool(meta.get("editable")),
        "vars": [{"key": k, "label": lb} for k, lb in meta.get("vars", [])],
        "template": mailtpl.load_template(mail_id),
        "default": mailtpl.default_template(mail_id),
    }


@admin.post("/mails/{mail_id}/template")
async def api_mail_template_save(mail_id: str, request: Request) -> dict:
    """保存模板；body {subject, body, reset:true} —— reset 表示恢复默认。"""
    require_admin_token(request)
    from . import mailtpl, tasks as TASKS

    if mail_id not in TASKS.MAIL_INDEX:
        raise HTTPException(status_code=404, detail="unknown mail")
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="invalid json")
    body = body or {}
    if body.get("reset"):
        return {"ok": True, "template": mailtpl.reset_template(mail_id)}
    try:
        tpl = mailtpl.save_template(mail_id, subject=str(body.get("subject") or ""),
                                    body=str(body.get("body") or ""))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"ok": True, "template": tpl}


@admin.get("/mails/{mail_id}/preview")
def api_mail_template_preview(mail_id: str, request: Request,
                             subject: str = "", body: str = "") -> HTMLResponse:
    """渲染预览。

    - 可手动发送的邮件（sendable，如 credit_alert/credit_report）：走真实数据，
      预览到的就是真发出去的样子（用户点预览看不到实际情况的抱怨）。
    - 带 subject/body 草稿时（编辑弹窗里实时看效果）：仍用草稿渲染。
    - 其余邮件：沿用模板样例。
    """
    require_admin_token(request)
    from . import mailtpl, notify, tasks as TASKS

    if mail_id not in TASKS.MAIL_INDEX:
        raise HTTPException(status_code=404, detail="unknown mail")
    if subject or body:
        return HTMLResponse(mailtpl.preview_html(mail_id, subject=subject, body=body))
    if mail_id == "credit_alert":
        return HTMLResponse(notify.credit_alert_preview_html(link="#"))
    if mail_id == "credit_report":
        return HTMLResponse(notify.credit_report_preview_html(link="#"))
    return HTMLResponse(mailtpl.preview_html(mail_id))


@admin.post("/mails/{mail_id}/send")
async def api_mail_send(mail_id: str, request: Request) -> dict:
    """R2.65：手动触发一封可发送邮件（安全页「发送」按钮）。

    只放行 registry 里标了 sendable 的邮件；手动发送不受去重 state / 停发开关约束。
    带后台深链 token，收件人做掩码，不回显地址。
    """
    require_admin_token(request)
    from . import notify, tasks as TASKS
    from .admin_auth import absolute_base, magic_recipient, mask_email

    if mail_id not in TASKS.MAIL_INDEX:
        raise HTTPException(status_code=404, detail="unknown mail")
    if not TASKS.MAIL_INDEX[mail_id].get("sendable"):
        raise HTTPException(status_code=400, detail="mail not sendable")
    to = magic_recipient()
    if not to:
        return {"ok": False, "error": "还没设置收件邮箱"}
    base = str(request.base_url).rstrip("/")
    try:
        base = absolute_base(request)
    except Exception:
        pass
    link = f"{base}/admin?tab=security"
    token = (settings.admin_token or "").strip()
    if token:
        import urllib.parse

        link += "&token=" + urllib.parse.quote(token, safe="")
    if mail_id == "credit_alert":
        ok = notify.send_credit_alert_manual(cta="打开管理后台", link=link)
    elif mail_id == "credit_report":
        ok = notify.send_credit_report(cta="打开管理后台", link=link)
    else:
        return {"ok": False, "error": "该邮件暂无手动发送实现"}
    if not ok:
        return {"ok": False, "to": mask_email(to),
                "error": "邮件没发出去：检查发件邮箱配置"}
    return {"ok": True, "to": mask_email(to)}
