"""活动/签到积分的「哪天领的、大概哪天过期」推算（R2.107）。

背景（用户 2026-12-17 问「积分哪个快过期，我要锁定账号优先花掉」）：
  - WorkBuddy 官方签到消息说「领取的积分有效期一个月」，但网关能调的接口
    （get-user-resource-summary 的 CreditGroups / Packages、签到状态接口）
    **都不返回逐笔积分的过期日期**——d 实测确认过字段结构。
  - 唯一能推的依据是签到历史快照 signin_report_state.json：每天记了
    `metric`（累计签到积分，只增），相邻两天 diff 就是「那天领了多少」。

所以本模块产出的是**推算值**，不是上游权威数据：
  - 余额（benefit 组的 remain）是真实值，直接取账单；
  - 领取流水（哪天领多少）由 metric diff 得出，是真实发生过的签到；
  - 过期日 = 领取日 + ACTIVITY_TTL_DAYS（默认 30 天），**按官方「一个月」规则推算**，
    上游的实际扣减顺序（先进先出 or 后进先出）、是否按自然月，我们都不知道，
    因此前端必须明确标注「预计/推算」，绝不能当成精确数据。

红线：
  - 不把推算值冒充权威账单；拿不到历史就返回空流水，不编造。
  - 只对 WorkBuddy 推算（Qoder 积分单位/规则不同，绝不互比）。
"""
from __future__ import annotations

import datetime as _dt
import json
from pathlib import Path
from typing import Any

from .config import PROJECT_ROOT, settings

# 官方签到消息口径「有效期一个月」→ 按 30 天推算。可环境覆盖，便于口径调整。
ACTIVITY_TTL_DAYS = 30
# 签到历史里 metric 的 key 前缀：wb:<label>（workbuddy）/ qoder:<label>
_WB_PREFIX = "wb:"


def state_path() -> Path:
    d = Path(settings.data_dir).expanduser()
    d = d if d.is_absolute() else PROJECT_ROOT / d
    return d / "signin_report_state.json"


def _load_history() -> dict[str, dict[str, Any]]:
    """读签到历史快照。坏文件/缺文件都当没数据，绝不抛给用户。"""
    try:
        data = json.loads(state_path().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _day_diff(days: list[str]) -> int:
    try:
        a = _dt.date.fromisoformat(days[0])
        b = _dt.date.fromisoformat(days[1])
        return (b - a).days
    except Exception:
        return 0


def activity_ledger(label: str, *, ttl_days: int = ACTIVITY_TTL_DAYS,
                    history: dict[str, dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """从签到历史推算某个 WorkBuddy 账号的逐笔领取流水。

    返回按领取日升序的列表，每项：
      {claimed_on: 'YYYY-MM-DD', amount: int, est_expire_on: 'YYYY-MM-DD',
       days_left: int}
    `amount` 是当天 metric 相对前一天的增量（>0 才算领取）；metric 缺失的
    日期跳过，不用 0 兜底——跨过缺口的 diff 会失真，宁可不出这笔。
    """
    hist = history if history is not None else _load_history()
    key = _WB_PREFIX + str(label)
    days = sorted(d for d in hist if isinstance(hist.get(d), dict) and key in hist[d])
    out: list[dict[str, Any]] = []
    prev_day: str | None = None
    prev_metric: float | None = None
    for day in days:
        raw = hist[day][key].get("metric")
        try:
            metric = float(raw) if raw is not None else None
        except (TypeError, ValueError):
            metric = None
        if metric is not None and prev_metric is not None:
            gap = _day_diff([prev_day, day])  # type: ignore[arg-type]
            delta = metric - prev_metric
            # 只有相邻 1 天、且增量 >0 才算「这一天领的」；跨天缺口不摊。
            if gap == 1 and delta > 0:
                try:
                    exp = (_dt.date.fromisoformat(day)
                           + _dt.timedelta(days=ttl_days))
                    out.append({
                        "claimed_on": day,
                        "amount": int(delta) if float(delta).is_integer() else round(delta, 2),
                        "est_expire_on": exp.isoformat(),
                        "days_left": (exp - _dt.date.today()).days,
                    })
                except Exception:
                    pass
        if metric is not None:
            prev_day, prev_metric = day, metric
        # metric 为 None 的日期不更新 prev，等下一个有值的日子再比
    return out


def _benefit_remain(credits: dict[str, Any] | None) -> float | None:
    """从账单 credits.groups 里取 benefit（平台奖励/签到积分）的剩余余额。"""
    for g in (credits or {}).get("groups") or []:
        if str(g.get("kind") or "").lower() == "benefit":
            try:
                return float(g.get("remain") or 0)
            except (TypeError, ValueError):
                return 0.0
    return None


def summarize_account(label: str, credits: dict[str, Any] | None, *,
                      ttl_days: int = ACTIVITY_TTL_DAYS,
                      history: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
    """单个账号的活动积分汇总：真实余额 + 推算流水 + 最早预计过期日。"""
    ledger = activity_ledger(label, ttl_days=ttl_days, history=history)
    remain = _benefit_remain(credits)
    soonest = min((r for r in ledger), key=lambda r: r["est_expire_on"], default=None)
    return {
        "label": label,
        "platform": "workbuddy",
        "activity_remain": remain,           # 真实余额（账单 benefit 组）
        "ledger": ledger,                    # 推算流水
        "est_soonest_expire": (soonest or {}).get("est_expire_on"),
        "days_left": (soonest or {}).get("days_left"),
        "estimated": True,                   # 前端必须标注「推算」
        "note": ("有效期按官方签到消息「一个月」推算（领取日+%d 天）；"
                 "上游接口不返回逐笔过期日期，扣减顺序未知，仅供参考。" % ttl_days),
    }


def summarize_all(accounts: list[dict[str, Any]], *,
                  ttl_days: int = ACTIVITY_TTL_DAYS,
                  history: dict[str, dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """批量：只处理 WorkBuddy 账号；Qoder 单位/规则不同，明确跳过。"""
    hist = history if history is not None else _load_history()
    out = []
    for a in accounts:
        if str(a.get("platform") or "workbuddy").lower() != "workbuddy":
            continue
        label = str(a.get("label") or "")
        if not label:
            continue
        out.append(summarize_account(label, a.get("credits"), ttl_days=ttl_days, history=hist))
    # 最早过期的排前面，方便用户一眼看到该先花谁
    out.sort(key=lambda r: (r.get("est_soonest_expire") or "9999-12-31",
                            -(r.get("activity_remain") or 0)))
    return out
