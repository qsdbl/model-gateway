"""定时任务与邮件的统一注册表（R2.61）。

为什么要有这个模块
------------------
以前定时任务是 `background.py` 里一堆**常量**（`PROBE_INTERVAL = 1800.0`），
邮件的入口散落在「安全 → 邮件找回」里（SMTP、测试邮件、积分提醒、跑签到），
用户既看不到全貌，也没法开关或改间隔——想改成 10 分钟得改代码重部署。

本模块把「系统里跑着哪些后台任务」和「系统会发哪些邮件」做成**数据**：

- `TASKS`：每个任务的 id / 名称 / 说明 / 默认间隔 / 可调范围 / 是否发信；
- `MAILS`：每类邮件的 id / 名称 / 触发时机 / 默认开关 / 可用模板变量。

状态（开关 + 间隔 + 上次运行时间）存 `admin_state` 表里的一个 JSON，不改代码
就能生效：`background._loop` 每一轮都读一次注册表，改间隔下一轮就按新值跑。

红线
----
- **默认全部启用**（用户明确要求），且状态读取失败时一律回落到默认值 ——
  宁可照默认跑，也不因为一个 JSON 损坏就把所有任务停了。
- **间隔有下限**：给 0 或负数会把后台线程变成死循环，一律夹到 `MIN_INTERVAL`。
"""
from __future__ import annotations

import time
from typing import Any

STATE_KEY = "tasks_state"       # admin_state 表里的键
MAIL_KEY = "mails_state"        # 邮件开关
MIN_INTERVAL = 30.0             # 间隔下限（秒）：再小就是空转

# ---------------------------------------------------------------------------
# 定时任务注册表
# ---------------------------------------------------------------------------
# kind: "interval" = 每 N 秒跑一次；"daily" = 每天某个时刻跑一次（窗口内补跑）
# 这里的默认值必须与 background.py 里的历史常量一致，避免升级后行为突变。
TASKS: list[dict[str, Any]] = [
    {
        "id": "probe",
        "name": "价格探针",
        "desc": "实测新模型的真实扣费，喂给价格曲线",
        "kind": "interval",
        "default_interval": 1800,
        "min_interval": 300,
        "max_interval": 86400,
        "step": 300,
        "interval_label": "分钟",
        "unit_div": 60,
        "costly": True,          # 探针要花钱，界面上要提示
    },
    {
        "id": "health",
        "name": "链路健康探测",
        "desc": "用官方免费模型探一次上游通不通",
        "kind": "interval",
        "default_interval": 1800,
        "min_interval": 300,
        "max_interval": 86400,
        "step": 300,
        "interval_label": "分钟",
        "unit_div": 60,
    },
    {
        "id": "freepool",
        "name": "免费池换代检测",
        "desc": "检测官方免费模型是否有上新或下架",
        "kind": "interval",
        "default_interval": 1800,
        "min_interval": 300,
        "max_interval": 86400,
        "step": 300,
        "interval_label": "分钟",
        "unit_div": 60,
    },
    {
        "id": "freewatch",
        "name": "免费池恢复提醒",
        "desc": "免费池从耗尽转为可用时发一封邮件",
        "kind": "interval",
        "default_interval": 60,
        "min_interval": 30,
        "max_interval": 3600,
        "step": 10,
        "interval_label": "秒",
        "unit_div": 1,
        "default_enabled": True,
    },
    {
        "id": "catalog_warm",
        "name": "模型目录预热",
        "desc": "定时刷新模型目录缓存，避免管理页被同步拉取上游卡住",
        "kind": "interval",
        "default_interval": 30,
        "min_interval": 30,
        "max_interval": 300,
        "step": 10,
        "interval_label": "秒",
        "unit_div": 1,
    },
    {
        "id": "renew",
        "name": "凭据续期",
        "desc": "凭据剩 7 天内用 refresh token 自动续",
        "kind": "interval",
        "default_interval": 21600,
        "min_interval": 1800,
        "max_interval": 86400,
        "step": 1800,
        "interval_label": "小时",
        "unit_div": 3600,
    },
    {
        "id": "cleanup",
        "name": "数据清理",
        "desc": "修剪过期冷却、探针与调度日志",
        "kind": "interval",
        "default_interval": 3600,
        "min_interval": 600,
        "max_interval": 86400,
        "step": 600,
        "interval_label": "分钟",
        "unit_div": 60,
    },
    {
        "id": "signin",
        "name": "签到 + 日报",
        "desc": "每天跑一轮签到并发汇总邮件",
        "kind": "daily",
        "default_at": "12:45",
        "mail": "daily_report",
        "every_days": 1,
    },
    {
        "id": "quota",
        "name": "额度政策监控",
        "desc": "每天采集额度政策并发汇总邮件",
        "kind": "daily",
        "default_at": "09:00",
        "mail": "quota_summary",
        "every_days": 1,
    },
]

TASK_INDEX = {t["id"]: t for t in TASKS}


# ---------------------------------------------------------------------------
# 邮件注册表
# ---------------------------------------------------------------------------
# key: 模板标识；vars: 该邮件可用的模板变量（编辑器下方「数据」栏据此列出）。
# 只列**真实可替换**的量，不做能力承诺。
MAILS: list[dict[str, Any]] = [
    {
        "id": "daily_report",
        "name": "签到日报",
        "trigger": "每天签到后",
        "desc": "各账号签到结果 + 积分变化",
        "vars": [
            ("date", "日期"),
            ("total", "账号总数"),
            ("ok_count", "成功数"),
            ("fail_count", "失败数"),
        ],
        "editable": True,
    },
    {
        "id": "quota_summary",
        "name": "额度政策汇总",
        "trigger": "每天 09:00",
        "desc": "额度政策变化汇总",
        "vars": [("date", "日期"), ("changed", "变化项数"), ("total", "账号总数")],
        "editable": True,
    },
    {
        "id": "credit_alert",
        "name": "积分消耗提醒",
        "trigger": "每累计 N 积分",
        "desc": "平台消耗汇总 + 账号模型明细",
        "vars": [
            ("platform", "平台"),
            ("step", "提醒档位"),
            ("used", "已消耗积分"),
        ],
        "editable": True,
        "config_key": "credit_alert",
        "sendable": True,
    },
    {
        "id": "daily_cap",
        "name": "每日积分上限",
        "trigger": "触发上限时",
        "desc": "当天消耗达上限、开始拒绝请求",
        "vars": [("date", "日期"), ("limit", "上限"), ("used", "已消耗")],
        "editable": True,
    },
    {
        "id": "free_available",
        "name": "免费池恢复",
        "trigger": "免费池重新可用时",
        "desc": "免费池从耗尽转为可用",
        "vars": [("free", "可用组数"), ("cap", "总容量"), ("models", "免费模型")],
        "editable": True,
    },
    {
        "id": "renew_fail",
        "name": "凭据续期失败",
        "trigger": "连续 2 次续期失败",
        "desc": "需重新扫码授权的账号",
        "vars": [("count", "账号数"), ("accounts", "账号清单")],
        "editable": False,
    },
    {
        "id": "paid_start",
        "name": "开始消耗积分",
        "trigger": "免费池耗尽时",
        "desc": "免费池已空、请求开始走付费",
        "vars": [("model", "模型"), ("account", "账号"), ("cost", "本次扣费")],
        "editable": False,
    },
    {
        "id": "low_balance",
        "name": "余额告警",
        "trigger": "余额低于阈值",
        "desc": "账号积分余额偏低",
        "vars": [("account", "账号"), ("balance", "余额")],
        "editable": False,
    },
    {
        "id": "free_exhausted_429",
        "name": "429 额度用完",
        "trigger": "免费模型撞 6004",
        "desc": "免费额度当天用完",
        "vars": [("account", "账号"), ("model", "模型"), ("reset", "重置时间")],
        "editable": False,
    },
    {
        "id": "credit_report",
        "name": "积分消耗报表",
        "trigger": "手动触发",
        "desc": "当场生成一份消耗明细",
        "vars": [("workbuddy", "WorkBuddy 消耗"), ("qoder", "Qoder 消耗")],
        "editable": True,
        "sendable": True,
    },
]

MAIL_INDEX = {m["id"]: m for m in MAILS}


# ---------------------------------------------------------------------------
# 状态读写
# ---------------------------------------------------------------------------
def _store():
    from .store import store

    return store


def _load(key: str) -> dict:
    try:
        val = _store().get_admin_state(key)
        return val if isinstance(val, dict) else {}
    except Exception:
        return {}


def _save(key: str, val: dict) -> None:
    try:
        _store().set_admin_state(key, val)
    except Exception:
        pass


def task_state() -> dict[str, dict]:
    """{task_id: {enabled, interval|at, every_days, last_run, last_result}}，已合默认值。"""
    raw = _load(STATE_KEY)
    out: dict[str, dict] = {}
    for t in TASKS:
        cur = raw.get(t["id"]) if isinstance(raw.get(t["id"]), dict) else {}
        item: dict[str, Any] = {
            "enabled": bool(cur.get("enabled", t.get("default_enabled", True))),
            "last_run": cur.get("last_run") or 0,
            "last_result": cur.get("last_result") or "",
        }
        if t["kind"] == "interval":
            try:
                iv = float(cur.get("interval") or t["default_interval"])
            except (TypeError, ValueError):
                iv = float(t["default_interval"])
            item["interval"] = max(MIN_INTERVAL, iv)
        else:
            item["at"] = str(cur.get("at") or t["default_at"])
            try:
                item["every_days"] = max(1, int(cur.get("every_days") or 1))
            except (TypeError, ValueError):
                item["every_days"] = 1
        out[t["id"]] = item
    return out


def set_task(task_id: str, patch: dict) -> dict:
    """改一个任务的开关/间隔/时刻。返回改完的完整状态；未知 id 抛 ValueError。"""
    t = TASK_INDEX.get(task_id)
    if not t:
        raise ValueError("unknown task")
    raw = _load(STATE_KEY)
    cur = raw.get(task_id) if isinstance(raw.get(task_id), dict) else {}
    if "enabled" in patch:
        cur["enabled"] = bool(patch["enabled"])
    if t["kind"] == "interval" and "interval" in patch:
        try:
            iv = float(patch["interval"])
        except (TypeError, ValueError):
            raise ValueError("interval must be number")
        cur["interval"] = max(MIN_INTERVAL, min(float(t["max_interval"]), iv))
    if t["kind"] == "daily":
        if "at" in patch:
            at = str(patch["at"] or "").strip()
            try:
                hh, mm = at.split(":")
                if not (0 <= int(hh) <= 23 and 0 <= int(mm) <= 59):
                    raise ValueError
            except Exception:
                raise ValueError("at must be HH:MM")
            cur["at"] = "%02d:%02d" % (int(hh), int(mm))
        if "every_days" in patch:
            try:
                cur["every_days"] = max(1, min(30, int(patch["every_days"])))
            except (TypeError, ValueError):
                raise ValueError("every_days must be int")
    raw[task_id] = cur
    _save(STATE_KEY, raw)
    return task_state()


def mark_run(task_id: str, result: str = "") -> None:
    """记一次执行（时间 + 一句话结果），供后台界面显示「上次运行」。"""
    raw = _load(STATE_KEY)
    cur = raw.get(task_id) if isinstance(raw.get(task_id), dict) else {}
    cur["last_run"] = time.time()
    cur["last_result"] = (result or "")[:120]
    raw[task_id] = cur
    _save(STATE_KEY, raw)


def mail_state() -> dict[str, dict]:
    """{mail_id: {enabled}}，默认启用。"""
    raw = _load(MAIL_KEY)
    out: dict[str, dict] = {}
    for m in MAILS:
        cur = raw.get(m["id"]) if isinstance(raw.get(m["id"]), dict) else {}
        out[m["id"]] = {"enabled": bool(cur.get("enabled", True))}
    return out


def mail_enabled(mail_id: str) -> bool:
    """某封邮件是否允许发。**读不到状态时返回 True**（照发，不漏报）。"""
    try:
        return bool(mail_state().get(mail_id, {}).get("enabled", True))
    except Exception:
        return True


def set_mail(mail_id: str, enabled: bool) -> dict:
    if mail_id not in MAIL_INDEX:
        raise ValueError("unknown mail")
    raw = _load(MAIL_KEY)
    cur = raw.get(mail_id) if isinstance(raw.get(mail_id), dict) else {}
    cur["enabled"] = bool(enabled)
    raw[mail_id] = cur
    _save(MAIL_KEY, raw)
    return mail_state()


def snapshot() -> dict[str, Any]:
    """后台「安全」页用：任务 + 邮件两份清单，已合上当前状态。"""
    from . import mailtpl

    st = task_state()
    ms = mail_state()
    tasks = []
    for t in TASKS:
        s = st[t["id"]]
        item = {k: v for k, v in t.items()}
        item.update(s)
        tasks.append(item)
    mails = []
    for m in MAILS:
        item = {k: v for k, v in m.items()}
        item.update(ms[m["id"]])
        item["vars"] = [{"key": k, "label": lb} for k, lb in m.get("vars", [])]
        # 只有同时有默认模板的才真能编辑，避免界面上给了「编辑」却打不开。
        item["editable"] = bool(item.get("editable")) and m["id"] in mailtpl.DEFAULTS
        mails.append(item)
    return {"tasks": tasks, "mails": mails}
