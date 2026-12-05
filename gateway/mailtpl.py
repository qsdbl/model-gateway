"""邮件正文模板：标题 + 正文，支持 {{变量}} 占位（R2.61）。

设计取舍
--------
用户想要「后台能改邮件标题和正文，正文里能插变量、变量能删能调位置」。

初版只把**内容层**开放出来：
  - 可编辑：邮件主题（subject）、正文段落（body）；
  - 不可编辑：卡片外壳（渐变头、表格行、按钮、页脚）—— 那部分是
    `mailer.card_html()` 的统一视觉，签收/别处都在用，破了就全乱。

变量用最朴素的 `{{key}}` 双花括号，渲染就是把已知数据里的 key 替换掉。
**找不到的 key 原样保留**（`{{foo}}` 留在那里），这样用户能一眼看出自己写错了
变量名，也不会悄悄变成空字符串导致「邮件少了一句话却查不出来」。

存储：`settings` 表里的 `state:mail_tpl:<id>`，JSON `{subject, body}`。
读不到/损坏 → 回落到代码里的默认模板，绝不因为一段 JSON 让邮件发不出去。
"""
from __future__ import annotations

import html as _html
import re
from typing import Any

STATE_PREFIX = "mail_tpl:"
_VAR_RE = re.compile(r"\{\{\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*\}\}")

# 默认模板：就是现在系统里实际在发的那几句话。
# 改这里等于改「恢复默认」回到的内容，**不要随手改文案**——用户会以为是 bug。
DEFAULTS: dict[str, dict[str, str]] = {
    "daily_report": {
        "subject": "签到日报 · 积分变化",
        "body": "{{date}} 共 {{total}} 个账号，成功 {{ok_count}}，失败 {{fail_count}}。",
    },
    "quota_summary": {
        "subject": "额度政策汇总 · {{date}}",
        "body": "{{total}} 个账号，{{changed}} 项政策发生变化。",
    },
    "credit_alert": {
        "subject": "[网关] {{platform}} 今日消耗 {{used}} 积分",
        "body": "{{platform}} 今日已消耗 {{used}} 积分，达 {{step}} 积分提醒档位。",
    },
    "daily_cap": {
        "subject": "[网关] 已达每日积分上限 {{limit}} 积分",
        "body": "{{date}} 的累计消耗已达每日上限 {{limit}} 积分，付费模型暂时不可用，免费模型仍可继续调用。",
    },
    "free_available": {
        "subject": "[网关] 免费池已恢复 {{free}} 组",
        "body": "免费池已恢复可用（{{free}} 组）。可用模型：{{models}}。",
    },
    "credit_report": {
        "subject": "积分消耗报表",
        "body": "WorkBuddy：{{workbuddy}} 积分；Qoder：{{qoder}} 积分。",
    },
}

# 预览用的示例数据（编辑器右侧实时渲染用，不参与真实发信）
SAMPLE: dict[str, dict[str, Any]] = {
    "daily_report": {"date": "2026-11-29", "total": 9, "ok_count": 8, "fail_count": 1},
    "quota_summary": {"date": "2026-11-29", "changed": 2, "total": 9},
    "credit_alert": {"platform": "WorkBuddy", "step": 100, "used": 128.5},
    "daily_cap": {"date": "2026-11-29", "limit": 200, "used": 260},
    "free_available": {"free": "2/2", "cap": 2, "models": "hy4flash-free"},
    "credit_report": {"workbuddy": "128.50", "qoder": "12.00"},
}


def _store():
    from .store import store

    return store


def default_template(mail_id: str) -> dict[str, str]:
    return dict(DEFAULTS.get(mail_id) or {"subject": "", "body": ""})


def load_template(mail_id: str) -> dict[str, str]:
    """读用户保存的模板；没存过或读坏了都回默认。"""
    base = default_template(mail_id)
    try:
        val = _store().get_admin_state(STATE_PREFIX + mail_id)
    except Exception:
        val = None
    if not isinstance(val, dict):
        return base
    out = dict(base)
    for k in ("subject", "body"):
        v = val.get(k)
        if isinstance(v, str):
            out[k] = v
    return out


def save_template(mail_id: str, *, subject: str, body: str) -> dict[str, str]:
    """保存模板。主题不能为空（空主题的邮件看起来像垃圾邮件）。"""
    if mail_id not in DEFAULTS:
        raise ValueError("mail not editable")
    subject = (subject or "").strip()
    if not subject:
        raise ValueError("subject required")
    if len(subject) > 120:
        raise ValueError("subject too long")
    body = (body or "").strip()
    if len(body) > 2000:
        raise ValueError("body too long")
    tpl = {"subject": subject, "body": body}
    _store().set_admin_state(STATE_PREFIX + mail_id, tpl)
    return tpl


def reset_template(mail_id: str) -> dict[str, str]:
    try:
        _store().set_admin_state(STATE_PREFIX + mail_id, None)
    except Exception:
        pass
    return default_template(mail_id)


def render(text: str, data: dict[str, Any]) -> str:
    """把 {{key}} 替换成 data[key]。**未知 key 原样保留**，让人看见写错了。"""
    def sub(m):
        key = m.group(1)
        if key in data and data[key] is not None:
            return str(data[key])
        return m.group(0)
    return _VAR_RE.sub(sub, text or "")


def compose(mail_id: str, data: dict[str, Any]) -> tuple[str, str]:
    """返回 (subject, body) —— 已替换变量。发信处直接拿去用。"""
    tpl = load_template(mail_id)
    return render(tpl["subject"], data), render(tpl["body"], data)


def preview_html(mail_id: str, data: dict[str, Any] | None = None,
                 subject: str = "", body: str = "") -> str:
    """编辑弹窗的预览。

    `subject`/`body` 非空时用这份**草稿**（编辑中还没保存）渲染，否则用已存的模板。
    """
    data = data if data is not None else (SAMPLE.get(mail_id) or {})
    if subject or body:
        tpl = {"subject": subject, "body": body}
    else:
        tpl = load_template(mail_id)
    subj = render(tpl["subject"], data)
    body = render(tpl["body"], data)
    esc = lambda s: _html.escape(s, quote=True)  # noqa: E731
    return f"""<div style="font-family:-apple-system,BlinkMacSystemFont,'PingFang SC',sans-serif;
  border:1px solid #e5e7eb;border-radius:12px;overflow:hidden;max-width:100%">
  <div style="background:linear-gradient(135deg,#0A62C4,#185FA5);padding:16px 20px;color:#fff">
    <div style="font-size:12px;opacity:.85;margin-bottom:4px">模型网关</div>
    <div style="font-size:16px;font-weight:600">{esc(subj)}</div>
  </div>
  <div style="padding:16px 20px">
    <div style="font-size:13px;line-height:21px;color:#374151;white-space:pre-wrap">{esc(body)}</div>
  </div>
  <div style="padding:0 20px 16px;font-size:11px;color:#9ca3af">本邮件由模型网关自动发出</div>
</div>"""
