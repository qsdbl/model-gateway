"""账号显示名唯一口径（R1.2）。

背景（用户已两次指出同一问题）：内部标签不能直接显示给用户，要统一换成
手机号掩码。此前修过两次——日报一次、前端 DISP_ALIAS 一次——都是各修各的，
第三处（提醒邮件/流向图）漏掉又犯。这次抽成单一模块：

- 底层 label（凭据文件名 / DB 唯一键 / 快照 key）保持原样，绝不改写；
- **所有展示层**（后台页面、邮件、日报、流向图）拿 label 显示前必须过
  `display_label()`；
- 前端没有 Python 环境，`admin/index.html` 的 `DISP_ALIAS` 与这里保持同一
  张表（README §15 有约定：改一处必须同步另一处）。

新增账号时的规则：
- label 本身是 11 位手机号 → 自动掩码，不用登记；
- 其它 label（昵称/主账号）→ 在 DISPLAY_ALIAS 登记掩码；没登记就原样显示。
"""
from __future__ import annotations

import os
import re


def _load_alias() -> dict[str, str]:
    """从环境变量加载「昵称→显示名」映射（JSON 对象）。

    例如：GATEWAY_DISPLAY_ALIAS='{"my-nick":"<掩码手机号>"}'
    默认空表：没有需要改名的账号时零配置。
    """
    import json
    raw = os.environ.get("GATEWAY_DISPLAY_ALIAS", "").strip()
    if not raw:
        return {}
    try:
        data = json.loads(raw)
        return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}
    except (ValueError, TypeError):
        return {}


# 与 admin/index.html 的 DISP_ALIAS 同一张表（见模块 docstring）
DISPLAY_ALIAS: dict[str, str] = _load_alias()


def display_model(model_id: str | None) -> str:
    """真实模型 id → 目录显示名（如 hunyuan-chat → Hunyuan-Turbos）。

    model_id 是 DB/API/调度的唯一键，绝不改写；只在**展示层**（邮件、报表）用它。
    目录取不到时原样返回 id，绝不因为显示名缺失就把模型弄丢。

    R2.68：目录里存在**多个 id 共用同一个 display_name** 的情况（线上
    hy4flash-free 与 hy4flash 都叫「Hy4 flash」），邮件/页面里并列出现时会让人
    以为重复列出同一个模型。这里对重名做消歧：免费档（pricing=free 或 id 带
    -free 后缀）追加「·免费」，其余追加「·付费」——只在检测到重名时才加。
    """
    mid = str(model_id or "").strip()
    if not mid:
        return mid
    try:
        from .workbuddy_upstream import catalog as wb_catalog

        rows = list(wb_catalog())
        from . import qoder_upstream as qu

        rows += list(qu.catalog())
        # 两个目录可能有同 id（WB/Qoder 各列一次），按 id 去重，避免重名计数虚高
        seen_ids: set[str] = set()
        uniq = []
        for m in rows:
            k = str(m.get("model_name") or "")
            if k and k not in seen_ids:
                seen_ids.add(k)
                uniq.append(m)
        rows = uniq
        hit = None
        for m in rows:
            if str(m.get("model_name") or "") == mid:
                hit = m
                break
        if hit is None:
            return mid
        disp = str(hit.get("display_name") or mid)
        # 同一 display_name 有两个以上不同 id → 消歧
        same = [m for m in rows if str(m.get("display_name") or "") == disp]
        if len(same) > 1:
            is_free = (str(hit.get("pricing") or "").lower() == "free"
                       or mid.endswith("-free"))
            return disp + ("·免费" if is_free else "·付费")
        return disp
    except Exception:
        pass
    return mid


def display_label(label: str | None) -> str:
    """底层 label → 用户可读的显示名（手机号掩码优先）。"""
    s = str(label or "").strip()
    # 前端唯一键带平台前缀（qoder:<掩码>），先剥掉
    s = re.sub(r"^qoder:", "", s)
    if s in DISPLAY_ALIAS:
        return DISPLAY_ALIAS[s]
    # 11 位大陆手机号 → 自动掩码（新增账号零登记成本）
    if re.fullmatch(r"1\d{10}", s):
        return s[:3] + "****" + s[-4:]
    return s
