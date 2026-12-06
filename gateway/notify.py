"""分模式邮件提醒（R1 阶段4）。

两种提醒，触发条件完全不同：
- low：「本次请求所有免费模型都用不了 → 开始选付费模型」那一刻，每天只发一封
  （含当日累计扣费）；标记按天滚动，第二天可再发。
- high：某账号余额跌破「近 7 日峰值 × ratio」阈值时发一封，回升后重置，可再次触发。
  WB / Qoder 积分是不同货币，阈值按各自账号的历史峰值算，**绝不共用数字**。

设计要点：
- 发信一律走 mailer.send()（不抛异常）；收件人 GATEWAY_NOTIFY_EMAIL 或 settings.admin_email。
- 去重/状态存 store 的 settings 表（现成的 kv，跨进程安全），**不碰签到日报的 _done**。
- 所有函数失败都吞掉（提醒不能把正常请求搞挂），只写 schedule_log 留痕。
"""
from __future__ import annotations

import json
import os
import time
from datetime import date, datetime
from typing import Any

from . import mailer
from .config import settings
from .display import display_label, display_model
from .store import store

_PREFIX = "notify.r1."


def _money(value: float | None, unit: str = "积分") -> str:
    """金额统一两位小数——此前 2530.94000002 这种浮点尾数直接进邮件，太丑。"""
    if value is None:
        return "未知"
    return f"{float(value):.2f} {unit}".strip()


# 余额历史：每个账号滚动存近 N 天的 (ts, balance)，用来算峰值
_BAL_HISTORY_KEY = _PREFIX + "balance_history"
_MAX_HISTORY_DAYS = 8          # 多留一天边界
_MAX_POINTS_PER_ACCOUNT = 200


def _recipient() -> str:
    return (os.environ.get("GATEWAY_NOTIFY_EMAIL", "").strip()
            or settings.admin_email or "").strip()


def _enabled() -> bool:
    return bool(_recipient() and mailer.mail_configured())


def _log(event: str, detail: str) -> None:
    try:
        store.log_schedule(event, detail[:480], "info")
    except Exception:
        pass


def _get_json(key: str, default: Any):
    raw = store.get_setting(key, "")
    if not raw:
        return default
    try:
        return json.loads(raw)
    except Exception:
        return default


def _set_json(key: str, value: Any) -> None:
    try:
        store.set_setting(key, json.dumps(value, ensure_ascii=False))
    except Exception:
        pass


def _send(subject: str, text: str, html: str | None = None,
          mail_id: str = "") -> bool:
    """发一封通知邮件。`mail_id` 非空时受「安全 → 邮件」的开关控制。

    R2.61：所有通知类邮件有了统一的总开关。**读不到开关状态时照发**
    （tasks.mail_enabled 内部已兜底），宁可多一条，不可漏一条。
    """
    if mail_id:
        try:
            from . import tasks as _T

            if not _T.mail_enabled(mail_id):
                _log("notify.skip", f"{subject}：该类邮件已在后台关闭")
                return False
        except Exception:
            pass
    if not _enabled():
        _log("notify.skip", f"{subject}：未配置收件人或 SMTP")
        return False
    ok, msg = mailer.send(_recipient(), subject, text, html=html)
    _log("notify.send" if ok else "notify.fail", f"{subject}：{msg}")
    return ok


# ---------------- low：开始消耗积分 ----------------

def _current_free_pool_text() -> str:
    """当前免费池健康度（如「2/2 可用」）；取数失败留空，绝不因它影响发信。"""
    try:
        from .forecast import _pool_health
        h = _pool_health()
        return f"{h.get('free_pairs')}/{h.get('free_capacity')} 可用"
    except Exception:
        return ""


def _fmt_reset_at(ts: float | None) -> str:
    if not ts:
        return ""
    try:
        return datetime.fromtimestamp(float(ts)).strftime("%m-%d %H:%M")
    except Exception:
        return ""


def _free_pool_overview(*, trigger_account: str, trigger_model: str,
                        reset_at: float | None,
                        health: dict | None = None) -> tuple[list[tuple], int, int]:
    """免费池现状：只列**真正有官方免费模型的账号**，与页面同源。

    R2.92：旧版把 `daily_report._accounts()` 的全部 WorkBuddy 账号当清单
    （线上 8 个 → 邮件写「7/8 可用」），但页面 `forecast._pool_health()`
    只算「真免费模型 × 可用账号」（2/3）——两边都叫「免费池」，分母却
    从 3 变 8，用户当然觉得邮件不准。现在：
    - 账号清单 = 当前可用免费账号（health.free_accounts）∪ 免费模型冷却中的
      账号 ∪ 触发账号；不含免费模型的账号（如 401 失效老号）不再混进来。
    - 返回的 ok/total 直接用 health 的 free_pairs/free_capacity，与页面一致。

    health 由调用方取一次传进来（避免本函数重复拉调度池）；取不到时降级到
    「只有触发账号」，绝不退回「全部账号」那种错口径。
    """
    try:
        db_rows = store.list_accounts()
    except Exception:
        db_rows = []
    db_by_label = {str(r.get("label") or ""): r for r in db_rows}

    try:
        from .freepool import official_free_names
        free_names = set(official_free_names())
    except Exception:
        free_names = set()
    if trigger_model:
        free_names.add(trigger_model)

    try:
        cooldowns = store.list_cooldowns()
    except Exception:
        cooldowns = []

    # 真免费账号（当前可用）+ 免费模型冷却中的账号 = 免费池实际涉及的账号。
    # 401 失效但不在免费池的账号不在此列——这正是「只列真有免费模型的账号」。
    h = health if isinstance(health, dict) else {}
    labels: list[str] = list(h.get("free_accounts") or {})
    for c in cooldowns:
        if c.get("model_name") in free_names:
            lbl = str(c.get("account_label") or "")
            if lbl and lbl not in labels:
                labels.append(lbl)
    if trigger_account and trigger_account not in labels:
        labels.insert(0, trigger_account)
    cd_by_label: dict[str, list[dict]] = {}
    for c in cooldowns:
        c_reason = str(c.get("reason") or "")
        is_free_cd = c.get("model_name") in free_names
        is_account_cd = (c.get("model_name") == "*" and any(
            k in c_reason for k in ("凭据", "401", "停用", "额度")))
        if is_free_cd or is_account_cd:
            cd_by_label.setdefault(str(c.get("account_label") or ""), []).append(c)

    built: list[tuple[str, tuple, str, float, bool]] = []
    ok_count = 0
    for label in labels:
        row_db = db_by_label.get(label) or {}
        cds = cd_by_label.get(label) or []
        cd = next((c for c in cds if c.get("model_name") == trigger_model), None)
        if cd is None and cds:
            cd = cds[0]
        if label == trigger_account and cd is None:
            # 调用方已经确认这次是 6004；即使 cooldown 写入竞态还没落库，
            # 触发账号也必须在这封邮件里被标成失效，不能自己看起来是正常。
            cd = {"reason": "6004", "until_at": reset_at}
        reason = str((cd or {}).get("reason") or "")
        until = float((cd or {}).get("until_at") or 0) or None

        enabled = row_db.get("enabled")
        auth_status = str(row_db.get("auth_status") or "")
        status, fg, bg, fill, track, pct, detail = (
            "正常", "#0F6E56", "#E1F5EE", "#0F6E56", "#E1F5EE", 100, "")
        muted = False   # R2.102：授权失效走「整体偏灰 + 标签说明」，区别于额度失效的红
        # R2.102：授权失效必须先看 auth_status 字段——旧版只认 cooldown reason 里的
        # 「凭据/401」字样，账号 auth_status=expired 但 cooldown 只写了 6004（或没有）
        # 时会被误判成「正常/可用」，和好账号一个绿底样式。凭据失效优先级最高
        # （与 scheduler 口径一致：凭据失效 > 停用 > 额度用完）。
        if auth_status == "expired" or "凭据" in reason or "401" in reason:
            status, fg, bg, fill, track, pct = (
                "授权失效", "#6B7280", "#F3F4F6", "#9CA3AF", "#E5E7EB", 0)
            detail = "需重新扫码授权"
            muted = True
        elif enabled is not None and not enabled:
            status, fg, bg, fill, track, pct = (
                "失效", "#A32D2D", "#FEE2E2", "#A32D2D", "#FEE2E2", 0)
            detail = "后台已停用"
        elif "6004" in reason or "额度" in reason or "配额" in reason:
            status, fg, bg, fill, track, pct = (
                "失效", "#A32D2D", "#FEE2E2", "#A32D2D", "#FEE2E2", 0)
            detail = "免费额度用完"
        elif "临时禁用" in reason:
            status, fg, bg, fill, track, pct = (
                "失效", "#A32D2D", "#FEE2E2", "#A32D2D", "#FEE2E2", 0)
            detail = "后台临时禁用"
        elif cd:
            status, fg, bg, fill, track, pct = (
                "冷却中", "#854F0B", "#FEF3C7", "#854F0B", "#FEF3C7", 0)
            detail = "临时冷却"
        else:
            ok_count += 1
            detail = "可用"

        q = None
        try:
            q = store.latest_quota(label)
        except Exception:
            q = None
        balance = row_db.get("balance")
        balance_ts = float(row_db.get("balance_checked_at") or 0)
        quota_ts = float((q or {}).get("ts") or 0)
        available = total = None
        source = ""
        if q and q.get("available") is not None and (not balance_ts or quota_ts >= balance_ts):
            available, total, source = q.get("available"), q.get("quota_total"), "可用"
        elif balance is not None:
            available, source = balance, "账面"
        elif q and q.get("available") is not None:
            available, total, source = q.get("available"), q.get("quota_total"), "可用"

        if available is not None:
            try:
                points_sort = float(available)
                points = f"{source} {points_sort:.2f} 积分"
                if total:
                    points += f"/{float(total):.0f}"
            except (TypeError, ValueError):
                points_sort, points = -1.0, "积分未知"
        else:
            points_sort, points = -1.0, "积分未知"

        metrics_parts = []
        if detail:
            metrics_parts.append(detail)
        reset_text = _fmt_reset_at(until) or (
            _fmt_reset_at(reset_at) if label == trigger_account else "")
        if reset_text:
            metrics_parts.append(f"{reset_text} 重置")
        metrics_parts.append(points)
        metrics = " ｜ ".join(metrics_parts)

        bars = [("免费池", pct, fill, track, detail or status)]
        if available is not None and total:
            try:
                ratio = max(0, min(100, float(available) / float(total) * 100))
                point_fill = "#A32D2D" if ratio <= 10 else "#854F0B" if ratio <= 30 else "#0F6E56"
                bars.append(("积分", ratio, point_fill, "#F3F4F6",
                             f"{float(available):.0f}/{float(total):.0f}"))
            except (TypeError, ValueError, ZeroDivisionError):
                pass
        is_trigger = (label == trigger_account)
        name_text = f"★ {display_label(label)}" if is_trigger else display_label(label)
        badge_text = f"{status} · 本次触发" if is_trigger else status
        built.append((label, (
            "WorkBuddy", name_text, badge_text, fg, bg, metrics, bars,
            "muted" if muted else ""),  # 第8位 style_hint：授权失效整体偏灰
            status, points_sort, is_trigger))

    # 两组：上=已失效，下=未失效（含临时冷却）。组内按积分降序，未知积分排最后；
    # 本次触发账号单独置顶，不参与积分排序——这是这封邮件的存在理由。
    # R2.102：授权失效（灰色）与额度/停用失效（红色）都归到「已失效」组，
    # 组内靠徽章文案和灰化样式区分原因；绿底正常/琥珀冷却留在「未失效」组。
    failed = [x for x in built if str(x[2]).endswith("失效")]
    trigger_rows = [x for x in failed if x[4]]
    failed_rest = [x for x in failed if not x[4]]
    failed_rest.sort(key=lambda x: (-x[3], x[0]))
    others = [x for x in built if not str(x[2]).endswith("失效")]
    others.sort(key=lambda x: (-x[3], x[0]))

    def section(text: str) -> tuple:
        return ("", text, "", "", "", "", [], "section")

    rows = [section(f"已失效（{len(failed)}）")]
    rows += [x[1] for x in trigger_rows + failed_rest]
    rows.append(section(f"未失效 / 可用（{len(others)}）"))
    rows += [x[1] for x in others]
    # R2.92：免费池 X/Y 与页面同源——优先取 health 的 free_pairs/free_capacity；
    # 取不到才退回清单内计数（老口径，仅作降级）。绝不再拿「全部 WB 账号」当分母。
    if h.get("free_pairs") is not None and h.get("free_capacity"):
        return rows, int(h["free_pairs"]), int(h["free_capacity"])
    return rows, ok_count, len(labels)


def free_pool_exhausted() -> tuple[bool, str]:
    """判断是否该发「开始消耗积分」提醒，并返回免费池状态文本。

    R2.52（用户拍板）：只有 free_pairs==0（所有官方免费模型的账号都冷却/额度
    用完）才算「免费池耗尽」，才发扣费提醒。单次免费模型超时回落付费、免费池
    仍有账号时**绝不发**——21:10 那次就是 hy4flash-free 单次 TimeoutError
    临时冷却后换付费，免费池还有 2 个账号，根本不该打扰用户。

    取数失败时返回 (False, "")：宁可不发，绝不误报「免费池耗尽」。
    """
    try:
        from .forecast import _pool_health
        h = _pool_health()
    except Exception:
        return False, ""
    pairs = h.get("free_pairs")
    status = f"{pairs}/{h.get('free_capacity')} 可用" if pairs is not None else ""
    # R2.80：防御「假耗尽」。价格曲线缓存抖动时，官方免费模型的 est_cost 会
    # 全变 None，_pool_health 据此把 free_pairs 算成 0 —— 但这是**数据缺失**，
    # 不是真的所有账号额度用完。forecast 用 free_pricing_missing 专门标记这种
    # 情况（见 forecast.py 的 2026-11-21 抖动事故注释），而这里以前没检查它，
    # 于是误发「免费池已耗尽」邮件；用户打开页面时缓存已恢复，看到满池 8/8，
    # 两边对不上。取数异常宁可不发，绝不误报耗尽。
    # 真耗尽时 6004 账号被冷却剔除、pool 里没有该模型条目，missing_free 为空，
    # 所以这个防御不会误伤真实耗尽告警。
    if h.get("free_pricing_missing"):
        return False, status
    return (pairs == 0), status


# ---------------- R2.61：免费池恢复可用 ----------------

def notify_free_pool_available(health: dict, *, cta: str = "", link: str = "") -> bool:
    """免费池从「耗尽」变为「可用」时发一封（R2.61）。

    用户场景：几个账号的免费额度都熬到次日照样用完，只能靠付费硬撑；
    希望一恢复就收到通知，然后切回免费。以前只能自己反复刷后台看。

    `health` 就是 `forecast._pool_health()` 的返回，口径与页面上的免费池条
    完全一致（真免费模型 × 当前可用账号）。发信开关在「安全 → 邮件」里。
    """
    from . import tasks as TASKS

    if not TASKS.mail_enabled("free_available"):
        return False
    free = int(health.get("free_pairs") or 0)
    cap = int(health.get("free_capacity") or 0)
    models = "、".join(health.get("free_models") or []) or "—"
    accounts = health.get("free_accounts") or {}
    from .display import display_label

    rows = []
    for label, mids in accounts.items():
        rows.append(("WorkBuddy", display_label(label), "可用", "#0F6E56", "#E1F5EE",
                     " · ".join(mids)))
    text = (
        f"免费池已恢复可用：{free}/{cap} 组。\n\n"
        f"免费模型：{models}\n"
        f"可用账号：{'、'.join(display_label(a) for a in accounts) or '—'}\n"
        + (f"\n管理后台：{link}\n" if link else "")
    )
    # R2.61：主题与正文取自可编辑模板（后台「安全 → 邮件」可改），
    # 卡片外壳仍是统一的 card_html。
    from . import mailtpl

    subj, body = mailtpl.compose("free_available", {
        "free": f"{free}/{cap}", "cap": cap, "models": models,
    })
    html = mailer.card_html(
        title="免费池已恢复",
        subtitle=f"{free}/{cap} 组可用 · 模型 {models}",
        badge="可切回免费",
        badge_fg="#0F6E56", badge_bg="#E1F5EE",
        rows=rows or [("WorkBuddy", "—", "可用", "#0F6E56", "#E1F5EE", models)],
        cta=cta or ("打开管理后台" if link else ""),
        link=link or "",
        intro=body,
        footnote="本邮件由模型网关自动发出 · 免费池转为不可用后会重新提醒一次",
        section_title="可用账号",
        rows_style="table",
        grad="#0F6E56,#157F63",
    )
    return _send(subj, text, html)


def note_paid_start(*, model: str, account: str, cost: float | None,                    balance: float | None, daily_total: float | None = None,
                    price_factor: float | None = None,
                    choose_reason: str | None = None,
                    free_alternatives: list[str] | None = None,
                    platform: str | None = None,
                    free_pool_status: str | None = None) -> bool:
    """low 模式本次请求选了付费模型 → 当天首次发一封提醒。

    返回是否真的发了邮件。去重标记按天滚动，存 settings 表。

    R2.39（用户诉求）：邮件要说清「这次为什么用了付费模型」——
    - `price_factor`：目录倍率（付费池身份的证据，不是「免费吗」的判据）；
    - `choose_reason`：调度器给出的选模原因；
    - `free_alternatives`：本次真免费模型为什么没用上（429/冷却等）；
    - `platform`：账号所在平台（WorkBuddy / Qoder），用户要求写明账号是谁家的。
    开头那句「免费模型不可用，已自动切换付费」是旧叙事——按新口径，
    免费池只认官方真免费模型（hy4flash-free），付费短请求免扣不代表免费，
    所以改成中性的「本次用了付费模型」，不再暗示「免费池没了」。
    """
    today = date.today().isoformat()
    key = f"{_PREFIX}low_paid_sent_on"
    sent_on = store.get_setting(key, "")
    if sent_on == today:
        return False
    account_disp = display_label(account)
    # R2.39b：账号行带平台，一眼看出是谁家的号（WorkBuddy / Qoder）
    plat_disp = (platform or "").strip()
    if plat_disp:
        # 不 import admin（防循环依赖）；这张小表与 admin.PLATFORM_LABELS 保持一致
        plat_disp = {"workbuddy": "WorkBuddy", "qoder": "Qoder"}.get(
            plat_disp.lower(), plat_disp)
    account_row = (f"{plat_disp} · {account_disp}" if plat_disp else account_disp)
    cost_text = f"{float(cost):.2f}" if cost is not None else "未知（价格无观测数据）"
    bal_text = f"{float(balance):.2f}" if balance is not None else "未知"
    total_text = f"{float(daily_total):.2f}" if daily_total is not None else "（今日累计见后台记录页）"
    factor_text = (
        f"x{float(price_factor):g}" if price_factor is not None else "目录未标价"
    )
    # 账号显示名在源头（scheduler 生成 reason 时）就已经过 display_label，
    # 这里直接用，不再做字符串层面的二次洗——那是补丁，不是根治。
    reason_text = (choose_reason or "按本次预计扣费择优").strip()
    free_text = (
        "；".join(free_alternatives)
        if free_alternatives else "官方免费模型全部不可用（限流 / 额度耗尽 / 冷却）"
    )
    if free_pool_status is None:
        free_pool_status = _current_free_pool_text()
    subject = "[网关] low 免费池已耗尽，开始消耗积分"
    intro = (
        "当前所有官方免费模型都不可用（账号全部冷却或额度用完），"
        "本次调度被迫选中付费模型，开始消耗账号积分。"
    )
    footnote = (
        "当天首次提醒，后续不再单独发信。免费模型在冷却到期/额度重置后会自动回到免费池，"
        "无需手动干预。付费模型短请求可能免扣，不代表它属于免费池。"
    )
    rows = [
        ("模型", model),
        ("倍率", factor_text),
        ("为何选它", reason_text),
        ("免费模型为何没用上", free_text),
        ("当前免费池", free_pool_status or "未知"),
        ("账号", account_row),
        ("本次扣费", f"{cost_text} 积分"),
        ("当前余额", bal_text),
        ("今日累计", total_text),
    ]
    text = (
        intro + "\n\n"
        + f"模型：{model}\n"
        + f"倍率：{factor_text}\n"
        + f"为何选它：{reason_text}\n"
        + f"免费模型为何没用上：{free_text}\n"
        + f"当前免费池：{free_pool_status or '未知'}\n"
        + f"账号：{account_row}\n"
        + f"本次扣费：{cost_text} 积分\n"
        + f"当前余额：{bal_text}\n"
        + f"今日累计：{total_text}\n\n"
        + footnote + "\n"
    )
    # 卡片样式：与登录邮件 / 签到日报逐像素同款（无跳转目标 → 自动省略按钮）
    html = mailer.card_html(
        title="low 开始消耗积分",
        subtitle=f"{date.today().isoformat()} · 本次用了付费模型，非免费池",
        badge="首次提醒",
        rows=rows,
        cta="", link="",
        intro=intro,
        footnote=footnote,
        section_title="本次概况",
        grad="#7A3B12,#A8551B",          # 暖橙：与「花钱」语义匹配，区别于登录绿/测试蓝
        button_color="#A8551B",
        badge_fg="#B45309",
        badge_bg="#FEF3C7",
    )
    ok = _send(subject, text, html=html, mail_id="paid_start")
    if ok:
        store.set_setting(key, today)
    return ok


# ---------------- low：某账号免费模型额度用完 / 429 ----------------
# R2.49：与「开始消耗积分」是**独立事件**，各自独立去重。
# 用户明确：额度占用（去重标记）不该吞掉另一类提醒。
_FREE_EXHAUSTED_KEY = _PREFIX + "free_exhausted_sent_on"


def note_free_exhausted(*, account: str, model: str, platform: str | None = None,
                        reset_at: float | None = None,
                        reason: str | None = None) -> bool:
    """某账号的免费模型撞 429 code 6004（额度用完）→ 当天首次发一封提醒。

    触发判据由调用方给出（调度 cooldown 写入 / 请求 error 里出现 6004）。
    本函数只管「提醒 + 去重」，去重按**天 + 账号**滚动：
    - 同一天同一账号只发一次；
    - 不同账号各发一次（A 号用完不影响 B 号的提醒）。
    与 `note_paid_start` 的 `low_paid_sent_on` 完全独立。
    """
    today = date.today().isoformat()
    seen = _get_json(_FREE_EXHAUSTED_KEY, {})
    if not isinstance(seen, dict):
        seen = {}
    last = seen.get(account)
    if isinstance(last, str) and last == today:
        return False

    account_disp = display_label(account)
    reset_text = _fmt_reset_at(reset_at)
    raw_why = (reason or "上游返回 429（code 6004）：使用量超出频率限制").strip()
    if "6004" in raw_why:
        why_short = "429 code 6004：时段额度用完"
    else:
        why_short = raw_why[:80] + ("…" if len(raw_why) > 80 else "")

    # R2.92：取一次免费池健康度，邮件数字与页面同源（2/3 对 2/3）。
    try:
        from .forecast import _pool_health
        health = _pool_health()
    except Exception:
        health = {}
    overview, ok_count, total_count = _free_pool_overview(
        trigger_account=account, trigger_model=model, reset_at=reset_at,
        health=health)
    if not overview:
        # 取数失败也不能丢掉本次触发账号：至少要告诉用户是谁、何时恢复。
        overview = [(
            (platform or "WorkBuddy"), account_disp, "失效",
            "#A32D2D", "#FEE2E2",
            f"时段额度用完 ｜ {reset_text + ' 重置' if reset_text else '重置时间未知'} ｜ 积分未知",
            [("免费池", 0, "#A32D2D", "#FEE2E2", "失效")],
        )]
    # R2.102：「失效」「失效 · 本次触发」「授权失效」都算失效；
    # 用 in 而非 startswith/endswith——徽章可能带「· 本次触发」后缀。
    invalid = sum(1 for r in overview
                  if not (len(r) > 7 and r[7] == "section") and "失效" in str(r[2]))
    cooling = sum(1 for r in overview if str(r[2]) == "冷却中")
    pool_text = f"{ok_count}/{total_count} 可用" if total_count else "未知"

    # R2.92：标题带账号名，明确是「某账号」额度用完，不是整池耗尽。
    subject = f"[网关] {account_disp} 免费额度用完"
    intro = (
        f"{account_disp} 的免费模型触发 429（6004）时段额度限制，已暂时退出免费池；"
        "网关会自动用其他可用账号或付费模型继续。"
    )
    text_lines = [
        intro,
        f"免费池：{pool_text} ｜ 失效 {invalid} 个 ｜ 冷却中 {cooling} 个",
        f"本次触发：{account_disp}/{model} ｜ {why_short} ｜ "
        f"{reset_text + ' 重置' if reset_text else '重置时间未知'}",
        "",
    ]
    text_lines += [
        f"{r[1]}：{r[2]} ｜ {r[5]}" for r in overview
        if not (len(r) > 7 and r[7] == "section")
    ]
    text = "\n".join(text_lines)
    footnote = (
        "颜色：绿=可用，红=免费额度用完/停用，黄=冷却中，灰=授权失效（需重新扫码，"
        "整行灰化区别于红色额度问题）；条形只表示当前状态，不表示剩余额度百分比。"
        "本邮件只列真正提供官方免费模型的账号（与网关页面「免费池」同源，"
        "Qoder 无官方免费模型不纳入）；积分为最近快照或账面值，不同平台不合并。"
        "这里说的是「这个账号」的时段额度用完，不是整个免费池耗尽——其余账号仍可继续。"
        "上面是已失效，下面是未失效（可用 / 冷却中）；本次触发账号置顶且不参与排序，"
        "其余按积分从大到小。当天该账号只提醒一次，重置后自动恢复；"
        "与「开始消耗积分」提醒各自独立。"
    )
    html = mailer.card_html(
        title=f"{account_disp} 免费额度用完",
        subtitle=f"{date.today().isoformat()} · 免费池 {pool_text} · "
                 f"{reset_text + ' 重置' if reset_text else '重置时间未知'}",
        badge=f"{invalid} 个失效" if invalid else "额度提醒",
        rows=overview,
        cta="", link="",
        intro=intro,
        footnote=footnote,
        section_title="免费池现状",
        rows_style="bars",
        grad="#6E2A2A,#8C3838" if invalid else "#854F0B,#B45309",
        button_color="#B45309",
        badge_fg="#A32D2D" if invalid else "#854F0B",
        badge_bg="#FEE2E2" if invalid else "#FEF3C7",
    )
    ok = _send(subject, text, html=html, mail_id="free_exhausted_429")
    if ok:
        seen[account] = today
        _set_json(_FREE_EXHAUSTED_KEY, seen)
    return ok


# ---------------- high：单账号积分将耗尽 ----------------

def _balance_history() -> dict[str, list[list[float]]]:
    return _get_json(_BAL_HISTORY_KEY, {})


def _peak_of(history: dict, account: str, window_days: int) -> float | None:
    """近 N 天该账号的余额峰值。没有历史返回 None（无法判定，不发信）。"""
    cutoff = time.time() - window_days * 86400
    pts = [b for ts, b in history.get(account, []) if ts >= cutoff]
    return max(pts) if pts else None


def check_low_balance(*, account: str, platform: str, balance: float | None) -> bool:
    """high 模式请求结算后检查：余额跌破平台百分比阈值 → 发一封（边沿触发）。

    阈值 = 近 window_days 天该账号余额峰值 × ratio。
    回升到阈值之上会清掉告警标记，下次跌破可再次提醒。
    """
    from .app import router
    try:
        acfg = router.load_config().get("low_balance_alert") or {}
    except Exception:
        acfg = {}
    if not acfg.get("enabled", True):
        return False
    if balance is None:
        return False
    ratio = float(acfg.get("ratio", 0.1) or 0.1)
    window = int(acfg.get("window_days", 7) or 7)

    # 先更新历史（记录这次观测到的余额），再算峰值
    hist = _balance_history()
    pts = hist.setdefault(account, [])
    pts.append([round(time.time(), 3), float(balance)])
    cutoff = time.time() - _MAX_HISTORY_DAYS * 86400
    pts[:] = [p for p in pts if p[0] >= cutoff][-_MAX_POINTS_PER_ACCOUNT:]
    _set_json(_BAL_HISTORY_KEY, hist)

    peak = _peak_of(hist, account, window)
    if peak is None:
        return False  # 没有基线，不猜
    threshold = peak * ratio
    alert_key = f"{_PREFIX}high_low_alerted"
    alerted = _get_json(alert_key, {})
    already = bool(alerted.get(account))

    if balance > threshold:
        # 回升：清标记，下次跌破可再提醒
        if already:
            alerted.pop(account, None)
            _set_json(alert_key, alerted)
        return False
    # 跌破且未告警 → 发信
    if already:
        return False
    subject = "[网关] high 账号积分将尽"
    unit = "credits_qoder" if platform == "qoder" else "credits_workbuddy"
    platform_cn = {"qoder": "Qoder", "workbuddy": "WorkBuddy"}.get(platform, platform)
    intro = "high 模式：账号余额跌破预警阈值。"
    footnote = "余额耗尽会自动换号继续；需继续用本账号请及时充值。"
    account_disp = display_label(account)
    rows = [
        ("账号", account_disp),
        ("平台", platform_cn),
        ("当前余额", _money(balance, unit)),
        (f"近 {window} 日峰值", _money(peak, unit)),
        ("告警阈值", f"{threshold:.2f} {unit}（峰值 × {int(ratio * 100)}%）"),
    ]
    text = (
        intro + "\n\n"
        + f"账号：{account_disp}\n"
        + f"平台：{platform}\n"
        + f"当前余额：{_money(balance, unit)}\n"
        + f"近 {window} 日峰值：{_money(peak, unit)}\n"
        + f"告警阈值：{threshold:.2f} {unit}（峰值 × {int(ratio * 100)}%）\n\n"
        + footnote + "\n"
    )
    html = mailer.card_html(
        title="high 账号积分将尽",
        subtitle=f"{date.today().isoformat()} · {platform_cn} 账号余额跌破阈值",
        badge="余额预警",
        rows=rows,
        cta="", link="",
        intro=intro,
        footnote=footnote,
        section_title="账号概况",
        grad="#7A1F2B,#9F2839",          # 深红：余额告警
        button_color="#9F2839",
        badge_fg="#B91C1C",
        badge_bg="#FEE2E2",
    )
    ok = _send(subject, text, html=html, mail_id="low_balance")
    if ok:
        alerted[account] = True
        _set_json(alert_key, alerted)
    return ok


# ---------------- R2.54：每累计 N 积分提醒一次 ----------------
# WB / Qoder 积分是不同货币，按平台各自独立累计、各自独立触发；绝不混加。
# 当日累计，跨天自动重置（key 里带日期）。达到 N 的整数倍各发一封：
# 100 → 200 → 300…，若一次跳过多档（单请求扣很多），只发「当前跨到的最高档」，
# 并把已发档位记到最新，避免补发一串历史档位。
_CREDIT_ALERT_KEY = _PREFIX + "credit_alert_sent"


# R2.59：积分现状报表 + 每日上限，与「每 N 积分提醒」共用同一套版式。
_PLAT_DISPLAY = {"workbuddy": "WorkBuddy", "qoder": "Qoder"}
_DAILY_CAP_KEY = _PREFIX + "daily_cap_sent"


def credit_overview() -> dict[str, float]:
    """当天各平台累计真实扣费（取不到返回空 dict，绝不估算）。"""
    try:
        return dict(store.credit_today_by_platform())
    except Exception:
        return {}


# R2.66：邮件里每个账号最多逐项列出的模型数，超出聚合成一行，避免邮件过长。
_MAX_MAIL_MODELS = 8


def _fmt_credit(value: float) -> str:
    """积分显示：整数就不带小数点尾数（200 而不是 200.00）。"""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return "0"
    return f"{v:.0f}" if abs(v - round(v)) < 0.005 else f"{v:.2f}"


def _credit_rows(by_platform: dict[str, float], limit: float | None = None,
                 detail: dict | None = None) -> list:
    """平台 + 当日消耗 + 上限 的明细行（附卡片样式用的徽章色）。

    R2.64：detail 非空时，每个平台行后面追加「账号汇总 + 账号下模型明细」，
    账号名在源头用 display_label 脱敏（不在发出前再洗一遍）。
    """
    rows = []
    for plat, total in sorted(by_platform.items(),
                              key=lambda kv: (kv[0] != "workbuddy", kv[0])):
        disp = _PLAT_DISPLAY.get(str(plat).lower(), str(plat))
        # R2.64：chip=平台名、name=「今日消耗」——之前两处都写平台名，
        # 渲染成「WorkBuddyWorkBuddy」。徽标超上限时百分比会爆到 2207%，
        # 改用绝对值「N 积分」更直观；未超上限才显示占比。
        limit_pct = float(total) / limit if limit else None
        badge = (f"{limit_pct * 100:.0f}%" if limit_pct is not None and limit_pct <= 1
                 else _fmt_credit(total) + " 积分")
        far = limit_pct is not None and limit_pct < 0.8
        # R2.68：徽章已经是「N 积分」或占比，下方 metrics 再写「当日已用 N 积分」
        # 就是重复文案，删掉；只在设了上限时保留「上限 N」这条有用信息。
        metrics = f"上限 {_fmt_credit(limit)}" if limit else ""
        rows.append((disp, "今日消耗", badge,
                     "#0F6E56" if far else "#B45309",
                     "#E1F5EE" if far else "#FEF3C7",
                     metrics))
        # 账号汇总 + 账号下模型明细
        # R2.66：模型消耗从「一段文字」改成逐项列表——每个模型独占一行，
        # 更直观；模型名统一走 display_model（hunyuan-chat → Hunyuan-Turbos）。
        if detail:
            p = (detail.get(str(plat)) or {})
            for acc in p.get("accounts", []):
                name = display_label(acc.get("label", ""))
                a_badge = _fmt_credit(acc.get("credit", 0)) + " 积分"
                mods = list(acc.get("models", []))
                rows.append(("账号", name, a_badge,
                             "#185FA5", "#E6F1FB",
                             f"本账号今日 {len(mods)} 个模型有真实扣费"))
                # R2.66 修正：模型行是账号行的从属行（第 7 位 "sub"）——缩进、
                # 边距收紧、chip 弱化；模型已缩进在账号下，不再重复写「属于谁」。
                for m in mods[:_MAX_MAIL_MODELS]:
                    credit = float(m.get("credit") or 0)
                    # R2.68：0 积分的真免费模型写「免费」而不是「0 积分」——
                    # 后者看着像漏记/异常，前者一眼说明「这次调用没花钱」。
                    badge = "免费" if credit == 0 else _fmt_credit(credit) + " 积分"
                    fg, bg = ("#0F6E56", "#E1F5EE") if credit == 0 else ("#6B7280", "#F3F4F6")
                    rows.append(("模型", display_model(m.get("name")),
                                 badge, fg, bg, "", "sub"))
                if len(mods) > _MAX_MAIL_MODELS:
                    rows.append(("模型", f"另 {len(mods) - _MAX_MAIL_MODELS} 个模型",
                                 "—", "#9CA3AF", "#F3F4F6", "", "sub"))
    return rows


def credit_report_parts(*, cta: str = "", link: str = "") -> tuple[str, str, str]:
    """「当前积分消耗情况」邮件的 (主题, 纯文本, HTML)。

    发信与后台预览共用这一份，保证预览看到的就是真发出去的样子。
    取不到数据时用 0 展示（预览不撒谎：真的没有就是 0）。
    """
    by_platform = credit_overview()
    cfg = _daily_cap_cfg()
    limit = float(cfg.get("limit") or 200) if cfg.get("enabled") else None
    today = date.today().isoformat()
    rows = _credit_rows(by_platform, limit) or [
        ("WorkBuddy", "今日消耗", "0 积分", "#0F6E56", "#E1F5EE", ""),
        ("Qoder", "今日消耗", "0 积分", "#0F6E56", "#E1F5EE", ""),
    ]
    subject = f"[网关] {today} 积分消耗 {_fmt_credit(sum(by_platform.values()))}"
    text = today + " 积分消耗\n\n" + "".join(
        f"{_PLAT_DISPLAY.get(k.lower(), k)}：{_fmt_credit(v)} 积分\n"
        for k, v in by_platform.items())
    if limit:
        text += f"\n每日上限：{_fmt_credit(limit)} 积分\n"
    html = mailer.card_html(
        title="积分消耗",
        subtitle=f"{today} · 每日上限 {_fmt_credit(limit) + ' 积分' if limit else '未开启'}",
        badge="实时",
        rows=rows,
        rows_style="table",
        cta=cta or "打开管理后台",
        link=link,
        footnote="",
        section_title="今日消耗",
        grad="#14543F,#1F6E52",
        button_color="#1F4E3D",
        badge_fg="#0F6E56",
        badge_bg="#E1F5EE",
    )
    return subject, text, html


def send_credit_report(*, cta: str = "", link: str = "") -> bool:
    """发一封「当前积分消耗情况」邮件（安全页「立即发送」按钮用）。"""
    subject, text, html = credit_report_parts(cta=cta, link=link)
    # 手动触发的报表不受「停发」开关约束——用户点按钮就是要发。
    return _send(subject, text, html)


def credit_report_preview_html(*, link: str = "#") -> str:
    """后台预览用的整页 HTML（只包一层浅色底，邮件本体样式不变）。"""
    _, _, body = credit_report_parts(cta="打开管理后台", link=link)
    return _preview_page("积分消耗邮件预览", body)


def _preview_page(title: str, body: str) -> str:
    """把邮件卡片包一层浅色底，供后台 iframe 预览。"""
    return ("<!DOCTYPE html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
            f"<title>{title}</title></head>"
            "<body style=\"margin:0;padding:24px 12px;background:#f2f2f7;\">"
            + body + "</body></html>")


def credit_alert_parts(*, cta: str = "", link: str = "") -> tuple[str, str, str]:
    """「积分消耗提醒（平台 + 账号 + 模型明细）」邮件的 (主题, 纯文本, HTML)。

    手动「发送」与安全页「预览」共用这一份，保证预览看到的就是真发出去的样子。
    全部平台一起展示；真实扣费取不到就显示 0，绝不估算冒充账单。
    与定时触发 check_credit_threshold 的区别：这里不写去重 state、不带「跨过档位」徽标。
    """
    today = date.today().isoformat()
    try:
        by_platform = store.credit_today_by_platform()
    except Exception:
        by_platform = {}
    try:
        detail_all = store.credit_today_detail()
    except Exception:
        detail_all = {}
    cap = _daily_cap_cfg()
    cap_limit = float(cap.get("limit") or 200) if cap.get("enabled") else None
    rows = _credit_rows(by_platform, cap_limit, detail_all) or [
        ("WorkBuddy", "今日消耗", "0 积分", "#0F6E56", "#E1F5EE", ""),
        ("Qoder", "今日消耗", "0 积分", "#0F6E56", "#E1F5EE", ""),
    ]
    total = sum(float(v or 0) for v in by_platform.values())
    subject = f"[网关] {today} 积分消耗提醒 {_fmt_credit(total)} 积分"
    text = f"{today} 积分消耗提醒（含账号/模型明细）\n\n"
    for k, v in by_platform.items():
        text += f"{_PLAT_DISPLAY.get(str(k).lower(), k)}：{_fmt_credit(v)} 积分\n"
        for acc in (detail_all.get(str(k), {}).get("accounts", [])):
            aname = display_label(acc.get("label", ""))
            text += (f"  · 账号 {aname} "
                     f"{_fmt_credit(acc.get('credit', 0))} 积分\n")
            mods = list(acc.get("models", []))
            for m in mods[:_MAX_MAIL_MODELS]:
                c = float(m.get("credit") or 0)
                text += (f"      - {display_model(m.get('name'))} "
                         + ("免费\n" if c == 0 else f"{_fmt_credit(c)} 积分\n"))
            if len(mods) > _MAX_MAIL_MODELS:
                text += f"      - 另 {len(mods) - _MAX_MAIL_MODELS} 个模型\n"
    if cap_limit:
        text += f"\n每日上限 {_fmt_credit(cap_limit)} 积分\n"
    html = mailer.card_html(
        title="积分消耗提醒",
        subtitle=f"{today} · 平台/账号/模型明细",
        # R2.68：顶部「今日消耗 N 积分」与下方平台行的「N 积分」徽章重复，
        # 去掉总数徽章——各平台消耗在下面逐行列着，一眼能看到，不必再汇总一遍。
        badge="",
        rows=rows,
        rows_style="table",
        cta=cta, link=link,
        footnote="",
        section_title="平台消耗明细",
        grad="#7A3B12,#A8551B",
        button_color="#A8551B",
        badge_fg="#B45309",
        badge_bg="#FEF3C7",
    )
    return subject, text, html


def send_credit_alert_manual(*, cta: str = "", link: str = "") -> bool:
    """手动发一封「积分消耗提醒（含明细）」——不受去重与停发开关约束。"""
    subject, text, html = credit_alert_parts(cta=cta, link=link)
    return _send(subject, text, html)


def credit_alert_preview_html(*, link: str = "#") -> str:
    """安全页预览用的整页 HTML（真实数据）。"""
    _, _, body = credit_alert_parts(cta="打开管理后台", link=link)
    return _preview_page("积分消耗提醒预览", body)


# ---------------- R2.59：每日积分消耗上限 ----------------
# 达到上限后拒绝所有请求（含免费模型），并发一封邮件带后台直达链接。
# 判定口径与报表一致：当天各平台真实扣费，WB / Qoder 各自累计、不混加。
def _daily_cap_cfg() -> dict:
    try:
        from .app import router
        cfg = router.load_config().get("daily_credit_cap") or {}
        return cfg if isinstance(cfg, dict) else {}
    except Exception:
        return {}


def daily_cap_state() -> dict | None:
    """超出每日上限时返回拦截状态，未超返回 None。

    R2.100：口径从「今天网关停摆」改为「今天不再花积分」——只拦付费候选，
    免费模型照常用。作用域 scope：
    - platform（默认）：WB / Qoder 各自累计，谁先到 limit 谁被拦；
    - global：两平台合计达到 limit 才拦（返回 platform="global"）。

    取数失败一律返回 None：宁可不拦，也不能因为读库出错把整个网关拒了。
    """
    cfg = _daily_cap_cfg()
    if not cfg.get("enabled"):
        return None
    try:
        # R2.63：用生效值（基础 + 当日临时加码），不是持久配置里的裸 limit——
        # 否则点 +200 加码后拦截仍按老值算，用户以为按钮没反应。
        from . import router as _router
        eff = _router.daily_cap_effective(cfg)
        limit = float(eff.get("limit", 200))
    except (TypeError, ValueError):
        return None
    if limit <= 0:
        return None
    scope = str(cfg.get("scope") or "platform")
    if scope not in ("platform", "global"):
        scope = "platform"
    try:
        by_platform = credit_overview()
    except Exception:
        return None          # 读库失败绝不拦请求
    if scope == "global":
        total = sum(float(v or 0) for v in by_platform.values())
        if total >= limit:
            return {"platform": "global", "used": total, "limit": limit, "scope": "global"}
        return None
    worst = None
    for plat, total in by_platform.items():
        if float(total or 0) >= limit and (worst is None or float(total) > worst["used"]):
            worst = {"platform": str(plat), "used": float(total),
                     "limit": limit, "scope": "platform"}
    return worst


def cap_reach_message(state: dict) -> str:
    """给客户端的拒绝文案（只拦付费、免费仍可用 + 调整路径）。"""
    scope = str(state.get("scope") or "platform")
    if scope == "global":
        target = f"全平台合计 {_fmt_credit(state['limit'])} 积分"
    else:
        disp = _PLAT_DISPLAY.get(str(state["platform"]).lower(), str(state["platform"]))
        target = f"{disp} {_fmt_credit(state['limit'])} 积分"
    return (
        f"已达到每日使用的积分上限（{target}），付费模型暂时不可用，免费模型仍可继续调用。"
        "如需继续使用付费模型，请到管理后台「路由 · 策略 · 每日积分消耗上限」调整上限。"
    )


def notify_daily_cap_reached(state: dict, *, cta: str = "", link: str = "") -> bool:
    """上限触发时发一封邮件（当天每个平台只发一次，调高上限后可再触发）。"""
    today = date.today().isoformat()
    plat = str(state["platform"])
    seen = _get_json(_DAILY_CAP_KEY, {})
    if not isinstance(seen, dict):
        seen = {}
    entry = seen.get(plat) or {}
    if isinstance(entry, dict) and entry.get("day") == today \
            and float(entry.get("limit") or 0) == float(state["limit"]):
        return False
    used, limit = float(state["used"]), float(state["limit"])
    by_platform = credit_overview() or {plat: used}
    rows = _credit_rows(by_platform, limit)
    # R2.61：主题/正文走可编辑模板（安全 → 邮件 → 每日积分上限）
    from . import mailtpl

    scope = str(state.get("scope") or "platform")
    scope_text = ("两个平台合计" if scope == "global"
                  else f"{_PLAT_DISPLAY.get(plat.lower(), plat)} 平台")
    subj, body = mailtpl.compose("daily_cap", {
        "date": today, "limit": _fmt_credit(limit), "used": _fmt_credit(used),
    })
    text = (
        f"{today} 的累计消耗已达每日上限 {_fmt_credit(limit)} 积分"
        f"（{scope_text}口径）。付费模型暂时不可用，免费模型仍可继续调用。\n\n"
        + "".join(f"{_PLAT_DISPLAY.get(k.lower(), k)}：{_fmt_credit(v)} 积分\n"
                  for k, v in by_platform.items())
        + f"\n后台调整上限：{link}\n"
    )
    html = mailer.card_html(
        title="已达每日积分上限",
        subtitle=f"{today} · 上限 {_fmt_credit(limit)} 积分 · {scope_text}",
        badge="付费已暂停",
        rows=rows,
        rows_style="table",
        cta=cta or "调整上限",
        link=link,
        intro=("已达到每日上限，付费模型暂时不可用；免费模型不受影响，仍可继续调用。"
               f"（{scope_text}口径）"),
        footnote="免费模型不消耗积分，超限后照常可用；调高上限或次日重置后付费恢复。",
        section_title="今日消耗",
        grad="#7A1F2B,#9F2839",
        button_color="#9F2839",
        badge_fg="#A32D2D",
        badge_bg="#FEE2E2",
    )
    if not _send(subj, text, html):
        return False
    seen[plat] = {"day": today, "limit": limit}
    _set_json(_DAILY_CAP_KEY, seen)
    return True


def _credit_alert_cfg() -> dict:
    """读阈值配置（routes.json 的 credit_alert），失败回默认。"""
    try:
        from .app import router
        cfg = router.load_config().get("credit_alert") or {}
        return cfg if isinstance(cfg, dict) else {}
    except Exception:
        return {}


def check_credit_threshold() -> bool:
    """每次请求结算后调用：按平台看当日累计扣费是否跨过配置的整数倍档位。

    返回本次是否真的发了邮件。配置 enabled=False 或 step<=0 时直接跳过。
    平台独立：WB 累计到 200 与 Qoder 累计到 200 互不影响、各发各的。
    """
    cfg = _credit_alert_cfg()
    if not cfg.get("enabled", True):
        return False
    try:
        step = float(cfg.get("step", 100) or 100)
    except (TypeError, ValueError):
        step = 100.0
    if step <= 0:
        return False

    today = date.today().isoformat()
    seen = _get_json(_CREDIT_ALERT_KEY, {})
    if not isinstance(seen, dict):
        seen = {}

    try:
        by_platform = store.credit_today_by_platform()
    except Exception:
        return False

    sent = False
    for platform, total in by_platform.items():
        total = float(total or 0)
        # 跨过了几个完整档位（向下取整），不足一档不提醒
        reached = int(total // step)
        if reached < 1:
            continue
        plat_key = str(platform or "unknown")
        state = seen.get(plat_key) or {}
        if not isinstance(state, dict):
            state = {}
        # 同一天 + 同一档位只发一次；跨天 state["day"] 变了就重置
        if state.get("day") == today and int(state.get("tier", 0)) >= reached:
            continue
        # 只发当前跨到的最高档（跳档不补发）
        tier_credit = reached * step
        plat_disp = _PLAT_DISPLAY.get(plat_key.lower(), plat_key)
        cap = _daily_cap_cfg()
        cap_limit = float(cap.get("limit") or 200) if cap.get("enabled") else None
        # R2.64：账号汇总 + 账号下模型明细，让这封邮件能看清钱花在哪个账号/模型上。
        try:
            detail_all = store.credit_today_detail()
        except Exception:
            detail_all = {}
        rows = _credit_rows({plat_key: total}, cap_limit, detail_all)
        subject = f"[网关] {plat_disp} 今日消耗 {_fmt_credit(total)} 积分"
        text = (f"{today} {plat_disp} 已用 {_fmt_credit(total)} 积分"
                f"（每 {_fmt_credit(step)} 积分提醒）。\n")
        if cap_limit:
            text += f"每日上限 {_fmt_credit(cap_limit)} 积分。\n"
        # 纯文本也带上账号/模型明细（邮件客户端纯文本视图一致）
        # R2.66：模型逐项列出 + display_model 统一显示名。
        for acc in (detail_all.get(plat_key, {}).get("accounts", [])):
            aname = display_label(acc.get("label", ""))
            text += (f"  · 账号 {aname} "
                     f"{_fmt_credit(acc.get('credit', 0))} 积分\n")
            mods = list(acc.get("models", []))
            for m in mods[:_MAX_MAIL_MODELS]:
                c = float(m.get("credit") or 0)
                text += (f"      - {display_model(m.get('name'))} "
                         + ("免费\n" if c == 0 else f"{_fmt_credit(c)} 积分\n"))
            if len(mods) > _MAX_MAIL_MODELS:
                text += f"      - 另 {len(mods) - _MAX_MAIL_MODELS} 个模型\n"
        html = mailer.card_html(
            title="积分消耗提醒",
            subtitle=f"{today} · {plat_disp}",
            badge=f"跨过 {_fmt_credit(tier_credit)}",
            rows=rows,
            rows_style="table",
            cta="", link="",
            footnote="",
            section_title="今日消耗",
            grad="#7A3B12,#A8551B",
            button_color="#A8551B",
            badge_fg="#B45309",
            badge_bg="#FEF3C7",
        )
        if _send(subject, text, html=html, mail_id="credit_alert"):
            state = {"day": today, "tier": reached}
            seen[plat_key] = state
            sent = True
    if sent:
        _set_json(_CREDIT_ALERT_KEY, seen)
    return sent


def reset_state() -> None:
    """仅用于测试/手动重置：清掉所有 R1 提醒状态。"""
    for suffix in ("low_paid_sent_on", _BAL_HISTORY_KEY.replace(_PREFIX, ""),
                   "high_low_alerted", "credit_alert_sent", "daily_cap_sent"):
        store.set_setting(_PREFIX + suffix, "")
