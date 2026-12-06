"""后台维护任务：刷新探针、自动签到、凭据续期、清理过期状态。

为什么需要后台线程：
- **探针刷新**：实测免费判定有 TTL，过期了就退回目录价（而目录价是错的），
  所以要定期重测；
- **自动签到 + 凭据续期**：签到系统已完全迁移进网关（daily_report.py 读网关
  自己的 credentials 目录），账号新增/更新只走本页面扫码，不再从外部签到目录同步；
- **清理**：冷却表和探针表会越积越多，得定期修剪。

账号来源唯一：网关 credentials/ + 页面扫码导入。旧签到目录单向同步已移除
（R2.41：它会把扫码后刷新的 token 用旧目录里的老 token 覆盖回去，导致「假更新」）。

R2.61：任务清单不再写死成常量，而是由 `tasks.py` 的注册表驱动——
用户在「安全 → 定时任务」里改的开关/间隔/时刻，下一轮循环就生效，
不用改代码重部署。本模块只负责「什么时候跑哪个函数」。

节流原则：
- 探针**要花钱**，所以受「每小时预算」限制，且只在到期时才重测；
- 全部在后台线程里做，不阻塞请求。
"""
from __future__ import annotations

import datetime
import os
import threading
import time
from typing import Any

from . import tasks as TASKS
from .config import settings

# 这些常量保留给测试与外部引用（status() 也会读），真实跑批以 tasks.py 为准。
PROBE_INTERVAL = 1800.0   # 30 分钟刷新一轮探针（R2.36 起只探新模型冷启动）
HEALTH_INTERVAL = 1800.0  # 30 分钟用免费模型探一次链路健康
CLEAN_INTERVAL = 3600.0   # 1 小时清理一次
FREEPOOL_INTERVAL = 1800.0  # 30 分钟检测一次两平台官方免费模型（R1.5）
FREEWATCH_INTERVAL = 60.0   # R2.61：1 分钟检测一次免费池是否恢复
CATALOG_WARM_INTERVAL = 30.0  # R2.78：30 秒预热一次模型目录缓存（< TTL 60s）
RENEW_INTERVAL = 21600.0   # 6 小时检查一次凭据续期

# P46：签到任务。对齐签到系统原来的时间（12:45），但改成「窗口内跑一次」而不是
# cron 定点 —— 后台线程是 30 秒轮询，刚好到点时可能在 sleep，所以给一个窗口。
SIGNIN_HOUR = 12
SIGNIN_MINUTE = 45
SIGNIN_WINDOW_MIN = 90     # 12:45–14:15 之间任意时刻跑一次
# R2.21：额度政策监控改为**每天一次**（用户 2026-11-23 拍板）。政策是天级慢变化，
# 且可用积分会被请求消耗、签到增量日报已有——每小时查是噪音。窗口内每 60s 检查，
# 由 quota_watch.run() 内部的当天 state 去重保证只跑一轮。
QUOTA_HOUR = 9
QUOTA_MINUTE = 0
QUOTA_WINDOW_MIN = 90      # 09:00–10:30 之间跑一次

_thread: threading.Thread | None = None
_lock = threading.Lock()
_last_error = ""          # P49：后台线程启动/运行错误，status() 里能看到


def _log_error(msg: str) -> None:
    """把后台错误写进调度日志（后台页/记录页都看得到），别只留在内存里。"""
    try:
        from .store import store
        store.log_schedule("background", msg[:480], "error")
    except Exception:
        pass


def enabled() -> bool:
    """后台任务开关。测试环境默认关（PYTEST_CURRENT_TEST 会被设上）。"""
    if os.environ.get("GATEWAY_BACKGROUND", "").strip().lower() in ("0", "off", "false"):
        return False
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return False
    return True


def _refresh_probes() -> dict[str, Any]:
    from . import probe as PROBE
    from .workbuddy_upstream import catalog, known_accounts

    # R2.36 修复：旧代码 `from .router import router` 导的是**模块**不是实例
    # （Router 实例在 app.py:38），一直 ImportError 被外层 try 吞掉——
    # 意味着后台探针（价格标定）从未真正跑过。改用 app 里的实例。
    from .app import router

    cfg = router.load_config()
    if not cfg.get("probe_enabled", True):
        return {"ok": False, "reason": "探针已关闭"}
    top_k = int(cfg.get("probe_top_k", 6))
    models = [m.get("model_name") for m in catalog()
              if (m.get("kind") or "chat") == "chat" and m.get("model_name")]
    if not list(known_accounts()) or not models:
        return {"ok": False, "reason": "没有账号或模型"}
    return PROBE.refresh_pool(models[:top_k])


def _run_health_probe() -> dict[str, Any]:
    """R2.36：用官方免费模型做一次链路健康探测，零积分成本。

    和价格标定探针分开：这个只验证「账号凭据 + 上游链路」是否通，
    结果不喂 costmodel（免费模型喂 0 没有标定价值）。失败会记一条 warn 日志，
    便于将来区分「免费池不可用」到底是额度问题还是链路问题。
    """
    from . import probe as PROBE
    from .app import router
    from .store import store
    from .workbuddy_upstream import known_accounts

    cfg = router.load_config()
    if not cfg.get("probe_enabled", True):
        return {"ok": False, "reason": "探针已关闭"}
    accounts = list(known_accounts())
    if not accounts:
        return {"ok": False, "reason": "没有可用账号"}
    mid = PROBE.health_probe_model()
    if not mid:
        return {"ok": False, "reason": "没有免费模型可探"}
    result = PROBE.health_check(accounts[0], mid)
    if not result.get("ok"):
        store.log_schedule(
            "health_probe",
            f"{accounts[0]}/{mid} 健康探测失败：{(result.get('error') or '')[:120]}",
            "warn",
        )
    return result


def _warm_catalog() -> dict[str, Any]:
    """R2.78：后台预热 WorkBuddy 模型目录缓存，避免 admin API 同步阻塞事件循环。

    上游慢时 fetch 也会失败，warm_catalog() 内部会「失败续期 at」，保证 at 常新，
    请求路径只命中缓存。这里只负责调度与留痕，具体 stale-while-revalidate 在
    workbuddy_upstream.warm_catalog()。

    R2.105：目录刷新后顺手对新出现的模型做一次探活预检（见 _precheck_new_models）。
    """
    from .workbuddy_upstream import warm_catalog

    try:
        result = warm_catalog()
        # 余额快照是 admin API 的另一处同步阻塞源（preview_plan 串行拉 9 个
        # 账号余额，冷缓存 8.3s）。一起预热，请求路径才真正只命中缓存。
        from .app import warm_balances
        bal = warm_balances()
        result = {**result, "balances": bal}
    except Exception as exc:  # noqa: BLE001
        result = {"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)}
    # 只在真拉到目录时才预检（失败续期的那次拿到的是旧目录，没有「新增」可言）
    if result.get("ok"):
        try:
            result["precheck"] = _precheck_new_models()
        except Exception as exc:  # noqa: BLE001 — 预检是旁路，不能影响预热
            result["precheck"] = {"ok": False, "error": str(exc)[:120]}
    TASKS.mark_run("catalog_warm",
                   "缓存已刷新" if result.get("ok") else "刷新失败：%s" % result.get("error", "")[:60])
    return result


# 目录预检的状态落在路由配置里（跟着部署走、用户在后台能看见/清掉），
# 结构：{"seen": [模型名...], "dead": {模型名: {at, reason}}, "checked_at": epoch}
PRECHECK_KEY = "catalog_precheck"
# 每次预检最多探几个新模型：新模型一次上来可能好几个，全探会打满上游并烧积分。
PRECHECK_MAX_NEW = 3


def _precheck_new_models() -> dict[str, Any]:
    """R2.105：目录里**新出现**的模型各探一次，探不通的直接拉黑。

    为什么需要：上游目录会带上下架的滞后——`hunyuan-2.0-thinking` 就在目录里
    挂着、倍率还写着 0.04，实际推理必回 11102（R2.104 的根因）。这种模型进候选池
    后要等一次真实请求失败才会被发现，用户先吃了一次错误。提前探一发就没事了。

    成本控制：
    - **只探「从没见过」的模型**，见过的一律不重复探（seen 记在配置里，跨重启有效）；
    - 每次最多 PRECHECK_MAX_NEW 个，其余留到下一轮（每轮都跑，慢慢消化）；
    - prompt 用最短的（probe.LIVE_PROMPT + max_tokens=1），单次成本接近 0。

    探活结果的处理：
    - 通 → 记进 seen，正常参与调度；
    - `dead_model`（上游说没这个模型）→ 写 dead_models（R2.104 同一张表），
      并在本函数的状态里留痕；
    - 其它失败（额度/凭据/超时）→ **不拉黑**，也**不记 seen**，下一轮再试。
      这类失败不是模型本身的问题，拉黑会误伤（今天配额用完，明天还能用）。
    """
    import time as _t

    from . import probe as PROBE
    from .app import router
    from .scheduler import mark_dead_model
    from . import router as router_mod
    from .workbuddy_upstream import catalog

    cfg = router.load_config()
    state = cfg.get(PRECHECK_KEY)
    if not isinstance(state, dict):
        state = {}
    seen = [str(x) for x in (state.get("seen") or [])]
    seen_set = {s.lower() for s in seen}
    dead_hist = state.get("dead") if isinstance(state.get("dead"), dict) else {}

    disabled = {str(x) for x in (cfg.get("disabled_models") or [])}
    already_dead = {(str(it.get("platform") or "").lower(), str(it.get("model") or ""))
                    for it in (cfg.get("dead_models") or []) if isinstance(it, dict)}

    # 只考虑 chat 类、未禁用、未拉黑的模型
    pool: list[dict] = []
    for m in catalog():
        if (m.get("kind") or "chat") != "chat":
            continue
        mid = str(m.get("model_name") or "")
        if not mid or mid in disabled:
            continue
        if ("workbuddy", mid) in already_dead or ("", mid) in already_dead:
            continue
        if mid.lower() in seen_set:
            continue
        pool.append(m)

    if not pool:
        # 没有新模型也要把首轮 seen 补上（否则每次都把所有模型当「新」）
        if state.get("checked_at") is None:
            cfg[PRECHECK_KEY] = {"seen": sorted({str(m.get("model_name")) for m in catalog()}),
                                 "dead": dead_hist, "checked_at": _t.time()}
            router.save_config(cfg)
        return {"ok": True, "new": 0, "probed": 0, "dead": 0}

    # 首轮（从没预检过）不探全部历史模型——那等于把整个目录探一遍，很贵。
    # 首轮只把现有目录记进 seen 当作基线，从下一轮新增开始探。
    if state.get("checked_at") is None:
        cfg[PRECHECK_KEY] = {
            "seen": sorted({str(m.get("model_name") or "") for m in catalog()
                            if m.get("model_name")}),
            "dead": dead_hist,
            "checked_at": _t.time(),
        }
        router.save_config(cfg)
        return {"ok": True, "new": 0, "probed": 0, "dead": 0, "baseline": True,
                "reason": "首轮只建基线，不探历史模型"}

    from .admin import _accounts_for_switch

    probed = 0
    killed = 0
    details: list[dict] = []
    for m in pool[:PRECHECK_MAX_NEW]:
        mid = str(m.get("model_name") or "")
        labels = _accounts_for_switch("workbuddy", "low")
        if not labels:
            details.append({"model": mid, "ok": False, "reason": "没有可用账号"})
            break
        r = PROBE.run_liveness(labels[0], mid)
        probed += 1
        if r.get("ok"):
            seen_set.add(mid.lower())
            seen.append(mid)
            details.append({"model": mid, "ok": True})
            continue
        if r.get("kind") == PROBE.LIVE_DEAD_MODEL:
            try:
                mark_dead_model(router_mod.Candidate(
                    account_label=labels[0], platform="workbuddy", model_name=mid,
                    public_name=None, balance=None, balance_unit=None, auth_status="ok",
                    is_free=None, price_factor=m.get("credits_factor"),
                    promotion_until=None, tools=True, image=False,
                    context_window=None, price_fetched_at=None,
                ), str(r.get("error") or ""))
                dead_hist[mid] = {"at": _t.time(), "reason": str(r.get("error") or "")[:200]}
                killed += 1
            except Exception:
                pass
        # 其它失败：不记 seen（下轮再试）、不拉黑
        details.append({"model": mid, "ok": False,
                        "kind": r.get("kind"), "reason": str(r.get("error") or "")[:120]})

    cfg = router.load_config()
    cfg[PRECHECK_KEY] = {
        "seen": sorted(set(seen)),
        "dead": dead_hist,
        "checked_at": _t.time(),
    }
    router.save_config(cfg)
    if killed:
        try:
            from .store import store
            store.log_schedule(
                "precheck",
                f"目录预检：新模型 {len(details)} 个，其中 {killed} 个上游已下架已自动拉黑",
                "warn",
            )
        except Exception:
            pass
    return {"ok": True, "new": len(pool), "probed": probed, "dead": killed,
            "details": details}


def _refresh_free_pool() -> dict[str, Any]:
    """定时检测两平台官方免费模型，变化记进调度日志（R1.5）。

    用户要的能力：官方免费模型会换代（3.1→3.2→4），要定时检测并刷新免费池。
    只认官方标记的免费模型（freepool 唯一口径）；Qoder 官方不标免费，如实为空。
    比对上次结果，上新/下架都记 info 日志，方便用户在后台看到免费池变化。
    """
    from . import freepool
    from .store import store

    try:
        result = freepool.refresh(force=True)
        if result["changed"]:
            parts = []
            if result["added"]:
                parts.append("新增免费：" + "、".join(result["added"]))
            if result["removed"]:
                parts.append("下架免费：" + "、".join(result["removed"]))
            store.log_schedule("freepool", "官方免费模型变化 · " + "；".join(parts), "info")
        return {"ok": True, **result}
    except Exception as exc:  # noqa: BLE001
        _log_error("免费池检测失败：%s: %s" % (type(exc).__name__, exc))
        return {"ok": False, "error": str(exc)[:200]}


def _admin_link(tab: str) -> str:
    """后台深链（后台线程里没有 request，用固定域名；拿不到就返回空）。"""
    try:
        from .tunnel import fixed_https_base

        base = (fixed_https_base() or "").rstrip("/")
    except Exception:
        base = ""
    if not base:
        return ""
    link = f"{base}/admin?tab={tab}"
    try:
        from .config import settings as _s

        token = (_s.admin_token or "").strip()
        if token:
            import urllib.parse

            link += "&token=" + urllib.parse.quote(token, safe="")
    except Exception:
        pass
    return link


def _check_free_pool_available() -> dict[str, Any]:
    """R2.61：免费池从「耗尽」变为「可用」时发一封提醒。

    用户场景：几个账号的免费额度都用完了，得熬到次日重置。以前只能自己隔一会儿
    去后台刷一下免费池条，看到 2/2 才知道恢复了。现在每分钟看一眼，一旦恢复就发信。

    口径（与免费池健康度条完全一致）：`forecast` 的 `free_pairs` ——
    真免费模型 × 当前可用账号的组合数。>0 即可用。

    去重：只在**状态翻转**时发一次（上次记的是「不可用」）。同一天内反复
    恢复/耗尽不会重复轰炸；中间任何异常都不更新状态，下一分钟会重试。
    """
    from .store import store

    prev = None
    try:
        prev = store.get_admin_state("freewatch_last")
    except Exception:
        prev = None
    try:
        from . import forecast

        health = forecast._pool_health()
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": "%s: %s" % (type(exc).__name__, str(exc)[:120])}

    free = int(health.get("free_pairs") or 0)
    cap = int(health.get("free_capacity") or 0)
    exceeds = free > 0

    # 首次运行（没有基线）：只记状态不发信 —— 否则部署完立刻来一封莫名其妙的邮件。
    if not isinstance(prev, dict):
        store.set_admin_state("freewatch_last", {"free": free, "cap": cap,
                                                "at": time.time()})
        return {"ok": True, "free": free, "cap": cap, "notified": False}

    was = int(prev.get("free") or 0)
    notified = False
    if was <= 0 and exceeds:
        try:
            from . import notify

            notified = bool(notify.notify_free_pool_available(
                health, link=_admin_link("security")))
        except Exception:
            notified = False
        store.log_schedule(
            "freewatch",
            "免费池恢复可用：%d/%d 组" % (free, cap),
            "info" if notified else "warn",
        )
    store.set_admin_state("freewatch_last", {"free": free, "cap": cap,
                                             "at": time.time()})
    return {"ok": True, "free": free, "cap": cap, "notified": notified}


def _cleanup() -> None:
    from .store import store

    try:
        store.purge_cooldowns()
        store.prune_probes(time.time() - 7 * 86400)
        store.prune_schedule_log(500)
    except Exception:
        pass


def _daily_due(task_id: str, st: dict) -> bool:
    """R2.61：每日任务是否该跑了（支持改时刻 + 隔 N 天）。

    `every_days` 用「上次运行日期」和今天的天数差判断，而不是靠内存计数——
    服务重启后不会漏跑也不会一天跑两次。

    窗口逻辑沿用历史做法：到点后 `QUOTA_WINDOW_MIN` 分钟内都允许补跑，
    避免服务恰好在整点前启动、那一刻判断落在窗口外就整天不跑。
    """
    item = st.get(task_id) or {}
    try:
        hh, mm = str(item.get("at") or "00:00").split(":")
        start_m = int(hh) * 60 + int(mm)
    except Exception:
        start_m = 0
    n = datetime.datetime.now()
    now_m = n.hour * 60 + n.minute
    if not (0 <= now_m - start_m <= max(QUOTA_WINDOW_MIN, SIGNIN_WINDOW_MIN)):
        return False
    every = max(1, int(item.get("every_days") or 1))
    last_run = float(item.get("last_run") or 0)
    if last_run <= 0:
        return True
    last_day = datetime.date.fromtimestamp(last_run)
    return (n.date() - last_day).days >= every


def _maybe_signin(st: dict | None = None) -> None:
    """每天一次：签到 + 积分核对 + 邮件日报。快照里的 `_done` 保证重启不重发。

    R2.61：时刻与「隔几天」由安全页配置（tasks.py），不再是死常量。
    """
    from . import daily_report

    st = st or TASKS.task_state()
    if not _daily_due("signin", st):
        return
    n = datetime.datetime.now()
    today = n.date().isoformat()
    state = daily_report._load_state()
    if (state.get(today) or {}).get("_done"):
        return
    try:
        result = daily_report.run(mail=True)
        from .store import store
        # P49：邮件没发出去也要留痕。原来只按 fail_count 决定等级，
        # 「签到全成功但邮件没发」记成 info，日志里看不出问题。
        level = "warn" if (result["fail_count"] or not result.get("mail_sent")) else "info"
        store.log_schedule(
            "signin",
            "每日签到：%d 个账号，%d 成功 / %d 失败，邮件%s" % (
                result["total"], result["ok_count"], result["fail_count"],
                "已发送" if result["mail_sent"] else "未发送"),
            level,
        )
        TASKS.mark_run("signin", "%d 成功 / %d 失败" % (
            result["ok_count"], result["fail_count"]))
    except Exception as exc:  # noqa: BLE001
        # P49：原来这里 `except Exception: pass` —— 签到整体崩掉时日志里
        # 一条痕迹都没有，用户只会觉得「今天怎么没收到邮件」，无从排查。
        try:
            from .store import store
            store.log_schedule(
                "signin",
                "每日签到执行异常：%s: %s" % (type(exc).__name__, str(exc)[:180]),
                "error",
            )
            TASKS.mark_run("signin", "异常：" + str(exc)[:80])
        except Exception:
            pass


def _maybe_watch_quota(st: dict | None = None) -> None:
    """R2.21/R2.61：每天一次，只读采集额度政策 + 发一封汇总。

    与签到同款「窗口内检查 + 内部 state 去重」；时刻与隔天天数可在安全页改。
    """
    from . import quota_watch

    st = st or TASKS.task_state()
    if not _daily_due("quota", st):
        return
    try:
        result = quota_watch.run()
        if result.get("skipped"):
            return
        parts = ["%d 个账号" % result["total"]]
        if result.get("changed"):
            parts.append("%d 项政策变化" % result["changed"])
        parts.append("汇总已发" if result.get("summary_sent") else "汇总未发")
        from .store import store
        store.log_schedule("quota", "额度政策：" + "，".join(parts),
                           "info" if result.get("summary_sent") else "warn")
        TASKS.mark_run("quota", "，".join(parts))
    except Exception as exc:  # noqa: BLE001
        _log_error("额度监控失败：%s: %s" % (type(exc).__name__, exc))


RENEW_FAIL_ALERT_STREAK = 2     # 连续失败几次发邮件（每 6h 一次 → 2 次=12h）
RENEW_ALERT_COOLDOWN = 24 * 3600  # 同一账号提醒冷却：24h 内不重复轰炸


def _notify_renew_failures() -> None:
    """把连续续期失败且冷却期已过的账号汇总成一封卡片邮件。

    只发一封汇总（不是每账号一封），用 mailer.card_html 的签到日报式表格行，
    与每日日报逐像素同款。没配 SMTP/收件人时不发（不误报"发送失败"）。
    """
    from . import mailer
    from .config import settings
    from .store import store

    if not (settings.smtp_host and settings.smtp_user and settings.smtp_password
            and (settings.admin_email or os.environ.get("GATEWAY_NOTIFY_EMAIL"))):
        return  # 没配邮件通道——部署本来就不打算发，不当失败
    if not TASKS.mail_enabled("renew_fail"):
        return  # R2.61：该类邮件已在后台关闭
    now = time.time()
    alerts = [
        s for s in store.renew_states()
        if s.get("fail_streak", 0) >= RENEW_FAIL_ALERT_STREAK
        and (not s.get("notified_at") or now - s["notified_at"] >= RENEW_ALERT_COOLDOWN)
    ]
    if not alerts:
        return
    rows = []
    # R2.48：账号名必须过 display_label 掩码——底层 label 可能是内部昵称
    # （如历史遗留的「主号」），直接塞进邮件会把内部称呼裸露给用户。
    # 用户已多次指出：登录的是多个平等账号，不存在「主号」，一律掩码显示。
    from .display import display_label
    for s in sorted(alerts, key=lambda x: -x.get("fail_streak", 0)):
        label, plat = display_label(s["account_label"]), s["platform"]
        streak = s["fail_streak"]
        last = datetime.datetime.fromtimestamp(s["last_fail_at"]).strftime("%m-%d %H:%M") \
            if s.get("last_fail_at") else "-"
        rows.append((plat, label, "需重新授权", "#A32D2D", "#FEE2E2",
                     "连续续期失败 %d 次 · 最近 %s｜请重新扫码登录" % (streak, last)))
    html = mailer.card_html(
        title="凭据续期失败提醒",
        subtitle="下列账号自动续期连续失败，可能到期掉线",
        badge="需处理", badge_fg="#A32D2D", badge_bg="#FEE2E2",
        rows=rows, cta="", link="", footnote="本邮件由模型网关自动发出 · 24 小时内同一账号只提醒一次",
        section_title="待处理账号", rows_style="table",
        grad="#7F1D1D,#A32D2D",
    )
    recipient = os.environ.get("GATEWAY_NOTIFY_EMAIL", "").strip() or settings.admin_email
    ok, err = mailer.send(recipient, "⚠ 模型网关：%d 个账号凭据续期失败" % len(alerts),
                          "凭据续期失败，请重新扫码登录", html)
    if ok:
        for s in alerts:
            store.mark_renew_notified(s["account_label"], s["platform"])
        store.log_schedule("renew_alert", "已发续期失败提醒：%d 个账号" % len(alerts), "info")
    else:
        store.log_schedule("renew_alert", "续期失败提醒发送失败：" + err[:120], "error")


def _renew_credentials() -> None:
    """每 6 小时扫一遍凭据：dt- 剩 ≤7 天就用 drt- 续，写回 0600 文件。

    WorkBuddy 的 refreshToken 是 `$wbEncrypted` 信封，服务器端续不了 —— 只在
    网关扫码写出的那份恰好是明文时才尝试，失败不阻塞、不记敏感信息。
    R2.33：连续失败达阈值发邮件提醒重新扫码；成功清零。
    """
    from . import daily_report, signin
    from .store import store

    for platform, label, path in daily_report._accounts():
        try:
            cred = signin._load_json(path)
            days = signin._days_left(
                (cred.get("auth") or {}).get("expiresAt")
                if platform == "WorkBuddy"
                else (cred.get("token_expires_at") or cred.get("expires_at")))
            if days is None or days > 7:
                continue
            result = (signin.wb_renew(label) if platform == "WorkBuddy"
                      else signin.qoder_renew(f"qoder:{label}"))
            ok = bool(result.get("ok"))
            store.renew_result(label, platform, ok=ok)
            store.log_schedule(
                "renew", "%s/%s 凭据续期%s" % (
                    platform, label, "成功" if ok else "失败（需人工处理）"),
                "info" if ok else "warn",
            )
        except Exception:
            pass
    _notify_renew_failures()


def _loop() -> None:
    """R2.61：按 tasks.py 的注册表驱动，每轮重新读状态。

    以前是 6 个 `last_xxx` 变量 + 常量间隔；现在统一成 `last_run: {id: ts}`，
    间隔/开关来自用户配置。**每一轮都重读**，所以在页面上把 30 分钟改成 5 分钟，
    下一轮（≤30 秒）就按新值判断，不用重启服务。

    睡眠固定 30 秒：最小间隔（免费池恢复提醒 30~60 秒）也能被及时触发。
    """
    last_run: dict[str, float] = {}
    last_daily_check = 0.0

    while True:
        try:
            now = time.time()
            try:
                st = TASKS.task_state()
            except Exception:
                st = {}      # 读不到状态就什么都不跑，下一轮再试

            def due(tid: str, default: float) -> bool:
                item = st.get(tid) or {}
                if not item.get("enabled", True):
                    return False
                iv = float(item.get("interval") or default)
                iv = max(TASKS.MIN_INTERVAL, iv)
                if now - last_run.get(tid, 0.0) < iv:
                    return False
                last_run[tid] = now
                return True

            if due("catalog_warm", CATALOG_WARM_INTERVAL):
                _warm_catalog()
            if due("probe", PROBE_INTERVAL):
                _refresh_probes()
            if due("health", HEALTH_INTERVAL):
                _run_health_probe()
            if due("freepool", FREEPOOL_INTERVAL):
                _refresh_free_pool()
            if due("freewatch", FREEWATCH_INTERVAL):
                _check_free_pool_available()
                TASKS.mark_run("freewatch", "已检查")
            if due("renew", RENEW_INTERVAL):
                _renew_credentials()
            if due("cleanup", CLEAN_INTERVAL):
                _cleanup()

            # ⚠️ 不能「一天只判断一次」：服务若在窗口之前启动，那一次判断
            # 落在窗口外就直接 return，之后当天再也不会重试 → 漏跑。
            # 每日任务一律「窗口内每 60 秒检查 + 内部 state 去重」。
            if now - last_daily_check >= 60.0:
                last_daily_check = now
                _maybe_signin(st)
                _maybe_watch_quota(st)
        except Exception:
            pass
        time.sleep(30.0)


def start() -> None:
    """启动后台线程（幂等）。

    P46：签到/续期是账号维护，和「推理上游选谁」无关 —— 即使 upstream=mock
    也要能跑签到（用户可能只用 Qoder）。原来写死 `upstream == workbuddy`
    会让纯 Qoder 部署永远不签到。

    P49：启动失败必须留下痕迹。原来 app.py 里 `except Exception: pass`
    把任何异常都吞了，线程没起来也没人知道 —— 表现就是「每天到点没邮件、
    凭据也不续期」，完全无从排查。
    """
    global _thread, _last_error
    if not enabled():
        return
    with _lock:
        if _thread is not None and _thread.is_alive():
            return
        try:
            _thread = threading.Thread(target=_loop, name="gw-bg", daemon=True)
            _thread.start()
            _last_error = ""
        except Exception as exc:  # noqa: BLE001
            _last_error = "%s: %s" % (type(exc).__name__, exc)
            _log_error("后台线程启动失败：" + _last_error)


def status() -> dict[str, Any]:
    # R2.61：间隔/时刻以**用户配置**为准（读不到才用常量），否则页面上改了
    # 5 分钟，这里还报 30 分钟，两处对不上。
    try:
        st = TASKS.task_state()
    except Exception:
        st = {}
    return {
        "running": bool(_thread is not None and _thread.is_alive()),
        "enabled": enabled(),
        "probe_interval": (st.get("probe") or {}).get("interval", PROBE_INTERVAL),
        "freepool_interval": (st.get("freepool") or {}).get("interval",
                                                           FREEPOOL_INTERVAL),
        "freewatch_interval": (st.get("freewatch") or {}).get("interval",
                                                              FREEWATCH_INTERVAL),
        "catalog_warm_interval": (st.get("catalog_warm") or {}).get(
            "interval", CATALOG_WARM_INTERVAL),
        "renew_interval": (st.get("renew") or {}).get("interval", RENEW_INTERVAL),
        "quota_at": (st.get("quota") or {}).get("at",
                                                "%02d:%02d" % (QUOTA_HOUR, QUOTA_MINUTE)),
        "signin_at": (st.get("signin") or {}).get("at",
                                                  "%02d:%02d" % (SIGNIN_HOUR, SIGNIN_MINUTE)),
        "last_error": _last_error,
    }
