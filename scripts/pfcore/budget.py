"""预算执行与提醒：月度/年度预算对比实际支出，生成超支预警与各类提醒。

预算维度（scope）：
- overall   总预算（全部支出）
- category  分类预算（如 餐饮 / 交通 / 购物）
- account   账户预算（按账户名，如 招行储蓄）
- ledger    账本预算（按账本名，如 支付宝）

提醒（build_reminders）：
- 预算超支 / 接近上限
- 应收应付逾期、即将到期
- 待确认交易（OCR 待复核）、疑似重复
"""
from __future__ import annotations

from datetime import date, timedelta

from .db import FinanceDB

SCOPE_LABEL = {"overall": "总预算", "category": "分类", "account": "账户", "ledger": "账本"}


def _period_key(period: str, month: str | None = None) -> str:
    """预算期间键：monthly → 'YYYY-MM'，yearly → 'YYYY'。默认当前月/年。"""
    today = date.today()
    base = month or today.strftime("%Y-%m")
    return base[:4] if period == "yearly" else base[:7]


def _time_ratio(period: str, month: str | None = None) -> float:
    """时间进度 0~1：月度按当月天数，年度按当年天数；过去期间按 1.0。"""
    today = date.today()
    if period == "yearly":
        base = (month or "")[:4]
        if base and base < str(today.year):
            return 1.0
        doy = today.timetuple().tm_yday
        return min(round(doy / 365, 4), 1.0)
    base = (month or "")[:7]
    if base and base < today.strftime("%Y-%m"):
        return 1.0
    if base == today.strftime("%Y-%m"):
        total = (date(today.year + (1 if today.month == 12 else 0), 1, 1)
                 if today.month == 12 else date(today.year, today.month + 1, 1))
        first = date(today.year, today.month, 1)
        days = (total - first).days
        return min(round(today.day / days, 4), 1.0)
    return 1.0  # 未来期间按满进度口径，避免误导


def spent_for(db: FinanceDB, scope: str, target: str, period: str,
              month: str | None = None) -> float:
    """期间内实际支出（confirmed expense 的基准币种绝对值之和）。"""
    key = _period_key(period, month)
    sql = (
        "SELECT COALESCE(SUM(-t.amount_base), 0) AS spent "
        "FROM transactions t "
        "LEFT JOIN accounts a ON a.id = t.account_id "
        "LEFT JOIN ledgers l ON l.id = t.ledger_id "
        "WHERE t.status='confirmed' AND t.kind='expense' "
        "AND substr(t.date, 1, ?) = ?"
    )
    args = [len(key), key]
    if scope == "category":
        if target in ("未分类", "uncategorized"):
            sql += " AND (t.category = '' OR t.category = '未分类')"
        else:
            sql += " AND t.category = ?"; args.append(target)
    elif scope == "account":
        sql += " AND a.name = ?"; args.append(target)
    elif scope == "ledger":
        sql += " AND l.name = ?"; args.append(target)
    row = db.conn.execute(sql, args).fetchone()
    return round(float(row["spent"] or 0), 2)


def budget_report(db: FinanceDB, month: str | None = None) -> list[dict]:
    """预算执行报告：每个预算给出实际/剩余/使用率/状态/时间进度。"""
    out = []
    for b in db.list_budgets():
        spent = spent_for(db, b["scope"], b["target"], b["period"], month)
        amount = float(b["amount"] or 0)
        ratio = round(spent / amount, 4) if amount else 0.0
        if amount and ratio >= 1.0:
            status = "over"
        elif amount and ratio >= 0.8:
            status = "warn"
        else:
            status = "ok"
        tr = _time_ratio(b["period"], month)
        if amount and tr < 1.0:  # 期间未结束才对比进度
            pace = "超前" if ratio - tr > 0.05 else ("偏慢" if tr - ratio > 0.05 else "正常")
        else:
            pace = "-"
        out.append({
            "id": b["id"],
            "scope": b["scope"],
            "target": b["target"],
            "label": (SCOPE_LABEL.get(b["scope"], b["scope"])
                      + (f"·{b['target']}" if b["target"] else "")),
            "period": b["period"],
            "amount": amount,
            "spent": spent,
            "remaining": round(amount - spent, 2),
            "ratio": ratio,
            "status": status,
            "time_ratio": tr,
            "pace": pace,
            "note": b["note"],
        })
    return out


def build_reminders(db: FinanceDB, due_in: int = 7,
                    month: str | None = None) -> list[dict]:
    """提醒清单：预算超支/将超、债务逾期/临近到期、待确认、疑似重复。

    每个提醒 dict 额外包含 ``items`` 字段，存放触发该提醒的具体数据行，
    供 HTML/Markdown 直接展示，无需用户自行查找。
    """
    today = date.today()
    reminders: list[dict] = []

    # 预算
    for r in budget_report(db, month):
        pct = f"{r['ratio'] * 100:.0f}%"
        if r["status"] == "over":
            reminders.append({
                "level": "danger", "type": "budget_over",
                "title": f"{r['label']} 预算超支",
                "detail": (f"{r['period']} 预算 {r['amount']:,.2f}，已支出 {r['spent']:,.2f}"
                           f"（{pct}），超支 {abs(r['remaining']):,.2f}"),
                "items": [{"kind": "budget", **r}],
            })
        elif r["status"] == "warn":
            reminders.append({
                "level": "warn", "type": "budget_warn",
                "title": f"{r['label']} 预算将超",
                "detail": (f"{r['period']} 预算 {r['amount']:,.2f}，已支出 {r['spent']:,.2f}"
                           f"（{pct}），剩余 {r['remaining']:,.2f}"),
                "items": [{"kind": "budget", **r}],
            })

    # 债权债务
    for d in db.list_debts():
        if d["status"] == "settled" or not d["due_date"]:
            continue
        due = date.fromisoformat(d["due_date"])
        tag = "应收" if d["kind"] == "receivable" else "应付"
        base_txt = f"{abs(d['amount_base']):,.2f} {db.base_currency}"
        item = {**dict(d), "tag": tag, "kind": "debt"}
        if due < today:
            days = (today - due).days
            reminders.append({
                "level": "danger", "type": "debt_overdue",
                "title": f"{tag}逾期 {days} 天 · {d['counterparty']}",
                "detail": f"{d['description'] or d['counterparty']} {base_txt}，到期日 {d['due_date']}",
                "items": [item],
            })
        elif due <= today + timedelta(days=due_in):
            days = (due - today).days
            reminders.append({
                "level": "warn", "type": "debt_due_soon",
                "title": f"{tag} {days} 天后到期 · {d['counterparty']}",
                "detail": f"{d['description'] or d['counterparty']} {base_txt}，到期日 {d['due_date']}",
                "items": [item],
            })

    # 数据健康
    counts = db.tx_counts_by_status()
    pending_txs = db.list_txs(status="pending")
    if pending_txs:
        reminders.append({
            "level": "info", "type": "pending",
            "title": f"{len(pending_txs)} 笔待确认交易",
            "detail": "多为 OCR/截图导入，建议 pf export --status pending 复核后确认",
            "items": [{**dict(t), "kind": "tx"} for t in pending_txs],
        })
    duplicate_txs = db.list_txs(status="duplicate")
    if duplicate_txs:
        reminders.append({
            "level": "info", "type": "duplicate",
            "title": f"{len(duplicate_txs)} 笔疑似重复交易",
            "detail": "建议导出后人工复核，避免重复计入统计",
            "items": [{**dict(t), "kind": "tx"} for t in duplicate_txs],
        })

    order = {"danger": 0, "warn": 1, "info": 2}
    reminders.sort(key=lambda r: order.get(r["level"], 9))
    return reminders


def render_reminders_text(reminders: list[dict]) -> str:
    """提醒清单转终端友好文本。"""
    if not reminders:
        return "🎉 暂无提醒，一切正常。"
    icon = {"danger": "🔴", "warn": "🟠", "info": "🔵"}
    lines = []
    for r in reminders:
        lines.append(f"{icon.get(r['level'], '•')} [{r['level'].upper()}] {r['title']}")
        lines.append(f"    {r['detail']}")
    return "\n".join(lines)
