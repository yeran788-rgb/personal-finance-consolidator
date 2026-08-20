"""资产快照：汇总多账本 → 资产/负债/净资产/折旧净值/债权债务/收支统计/跨境统计。

输出：
- 结构化 dict（供 CLI / 其他程序消费）
- Markdown 报告
- 自包含 HTML 报告（内嵌 CSS + div 条形图，无外部依赖，可直接分享）
"""
from __future__ import annotations

import html as _html
from collections import defaultdict
from datetime import date

from . import align as align_mod
from . import budget as budget_mod
from . import depreciation as dep_mod
from . import fx
from .db import FinanceDB


def build_snapshot(db: FinanceDB, snapshot_date: str | None = None) -> dict:
    sd = snapshot_date or date.today().isoformat()
    balances = db.account_balances()
    assets = db.list_assets()
    debts = db.list_debts()
    base = db.base_currency

    # 账户余额（基准币种）。opening 为原币，需按账户币种兜底汇率换算为基准币
    cash_total = 0.0
    inv_total = 0.0
    acct_rows = []
    for a in balances:
        acct_cur = a["acct_currency"] or base
        opening = a["opening"] or 0
        if acct_cur != base and opening:
            rate, _src = fx.rate_for(db, acct_cur)  # 期初无日期 → 兜底汇率
            opening = opening * rate
        bal = opening + (a["tx_delta"] or 0)
        acct_rows.append({**dict(a), "opening_base": round(opening, 2),
                          "balance": round(bal, 2)})
        if a["type"] in ("cash", "bank", "wallet", "credit"):
            cash_total += bal
        elif a["type"] == "investment":
            inv_total += bal

    # 固定资产
    depr = dep_mod.all_depreciations(assets, sd)
    asset_total_cost = round(sum(d["cost"] for d in depr), 2)
    asset_total_depr = round(sum(d["accumulated"] for d in depr), 2)
    asset_total_net = round(asset_total_cost - asset_total_depr, 2)

    # 债权债务
    recv_open = sum(d["amount_base"] for d in debts if d["kind"] == "receivable"
                    and d["status"] != "settled")
    pay_open = sum(d["amount_base"] for d in debts if d["kind"] == "payable"
                   and d["status"] != "settled")

    # 收支统计（本年度 + 全部）。db 返回 expense 为负（带符号净值），展示统一取绝对值。
    today = date.today()
    year_start = f"{today.year}-01-01"
    inc_exp_all = {r["kind"]: {"total": r["total"], "n": r["n"]}
                   for r in db.income_expense()}
    inc_exp_ytd = {r["kind"]: {"total": r["total"], "n": r["n"]}
                   for r in db.income_expense(year_start, today.isoformat())}

    def _abs_tot(kind: str) -> float:
        return abs(inc_exp_all.get(kind, {}).get("total", 0))

    def _abs_tot_ytd(kind: str) -> float:
        return abs(inc_exp_ytd.get(kind, {}).get("total", 0))

    # 月度收支（近 12 个月）
    txs = db.list_txs(status="confirmed")
    monthly: dict[str, dict] = defaultdict(lambda: {"income": 0.0, "expense": 0.0})
    for t in txs:
        if t["kind"] not in ("income", "expense"):
            continue
        m = t["date"][:7]
        monthly[m][t["kind"]] += abs(t["amount_base"] or 0)
    last12 = sorted(monthly.items())[-12:]

    # 分类支出
    cat_spend: dict[str, float] = defaultdict(float)
    for t in txs:
        if t["kind"] == "expense":
            cat_spend[t["category"] or "未分类"] += abs(t["amount_base"] or 0)
    cat_top = sorted(cat_spend.items(), key=lambda x: -x[1])[:10]

    # 跨境收支
    cross: dict[str, dict] = defaultdict(lambda: {"income": 0.0, "expense": 0.0, "n": 0})
    for t in txs:
        if t["country"]:
            cross[t["country"]][t["kind"]] += abs(t["amount_base"] or 0)
            cross[t["country"]]["n"] += 1

    # 汇率（覆盖全部交易的币种，含待确认）
    all_cur = {t["currency"] for t in db.list_txs()}
    fx_rows = []
    quotes = sorted(all_cur | {a["currency"] for a in assets}
                    | {d["currency"] for d in debts})
    for q in quotes:
        if q == base:
            continue
        r = db.get_fx(base, q)
        if r:
            fx_rows.append({"quote": q, "rate": r["rate"], "source": r["source"]})

    # 数据健康（全部交易参与对账，含待确认）
    counts = db.tx_counts_by_status()
    al = align_mod.align(db, include_pending=True)
    health = {
        "confirmed": counts.get("confirmed", 0),
        "pending": counts.get("pending", 0),
        "duplicate": counts.get("duplicate", 0),
        "transfer": counts.get("transfer", 0),
        "align_groups": al["stats"]["groups"],
        "align_transfers": db.conn.execute(
            "SELECT COUNT(DISTINCT tx_group_id) FROM transactions "
            "WHERE status='transfer' AND tx_group_id IS NOT NULL").fetchone()[0],
        "align_unmatched": al["stats"]["unmatched"],
    }

    # 跨账户转账组
    transfer_txs = db.list_txs(status="transfer")
    transfer_groups: dict[int, list] = defaultdict(list)
    for t in transfer_txs:
        gid = t["tx_group_id"] or 0
        transfer_groups[gid].append(dict(t))
    transfer_rows = []
    for gid, members in sorted(transfer_groups.items()):
        if not gid:
            continue
        members.sort(key=lambda t: t["id"])
        expense_side = next((t for t in members if t["kind"] == "expense"), None)
        income_side = next((t for t in members if t["kind"] == "income"), None)
        transfer_rows.append({
            "group_id": gid,
            "members": members,
            "expense": expense_side,
            "income": income_side,
            "amount_base": abs(expense_side["amount_base"]) if expense_side else 0,
            "amount": abs(expense_side["amount"]) if expense_side else 0,
            "currency": expense_side["currency"] if expense_side else "",
            "date": (expense_side or income_side or members[0])["date"],
            "from_ledger": expense_side["ledger_name"] if expense_side else "",
            "from_account": expense_side["account_name"] if expense_side else "",
            "to_ledger": income_side["ledger_name"] if income_side else "",
            "to_account": income_side["account_name"] if income_side else "",
            "description": (expense_side or income_side or members[0])["description"],
            "chain_size": len(members),
        })

    # 预算执行 + 提醒（快照月份口径为快照日期所在月）
    snap_month = sd[:7]
    budget_rows = budget_mod.budget_report(db, snap_month)
    reminders = budget_mod.build_reminders(db, month=snap_month)
    rem_count = {"danger": 0, "warn": 0, "info": 0}
    for r in reminders:
        rem_count[r["level"]] = rem_count.get(r["level"], 0) + 1

    total_assets = round(cash_total + inv_total + asset_total_net + recv_open, 2)
    total_liab = round(pay_open, 2)
    net_worth = round(total_assets - total_liab, 2)

    return {
        "snapshot_date": sd,
        "base_currency": base,
        "accounts": acct_rows,
        "cash_deposit": round(cash_total, 2),
        "investment": round(inv_total, 2),
        "fixed_assets": depr,
        "fixed_cost": asset_total_cost,
        "fixed_depr": asset_total_depr,
        "fixed_net": asset_total_net,
        "receivable_open": round(recv_open, 2),
        "payable_open": round(pay_open, 2),
        "debts": [dict(d) for d in debts],
        "total_assets": total_assets,
        "total_liabilities": total_liab,
        "net_worth": net_worth,
        "income_all": _abs_tot("income"),
        "expense_all": _abs_tot("expense"),
        "income_ytd": _abs_tot_ytd("income"),
        "expense_ytd": _abs_tot_ytd("expense"),
        "monthly": last12,
        "categories": cat_top,
        "cross_border": dict(cross),
        "fx_rates": fx_rows,
        "health": health,
        "ledgers": db.list_ledgers(),
        "transfers": transfer_rows,
        "budgets": budget_rows,
        "reminders": reminders,
        "reminder_counts": rem_count,
    }


# ---------- Markdown 渲染 ----------

def _fmt(x: float | None) -> str:
    return f"{x:,.2f}" if x is not None else "-"


def _render_items_md(items: list[dict], base: str) -> str:
    """把提醒项关联的具体数据渲染成 Markdown 折叠表格。"""
    if not items:
        return ""
    kind = items[0].get("kind", "")
    lines: list[str] = []
    lines.append("<details>")
    lines.append(f"<summary>查看 {len(items)} 条关联数据</summary>")
    if kind == "budget":
        lines.append(f"| 预算 | 期间 | 额度({base}) | 已支出({base}) | 剩余({base}) | 使用率 | 状态 |")
        lines.append("|---|---|---|---|---|---|---|")
        for it in items:
            status_icon = {"over": "🔴 超支", "warn": "🟠 警告", "ok": "✅ 正常"}.get(
                it.get("status"), it.get("status", ""))
            lines.append(
                f"| {it.get('label', '')} | {it.get('period', '')} | {_fmt(it.get('amount'))} | "
                f"{_fmt(it.get('spent'))} | {_fmt(it.get('remaining'))} | "
                f"{it.get('ratio', 0) * 100:.0f}% | {status_icon} |")
    elif kind == "debt":
        lines.append(f"| 类型 | 往来方 | 事由 | 金额({base}) | 起始日 | 到期日 | 状态 |")
        lines.append("|---|---|---|---|---|---|---|")
        for it in items:
            lines.append(
                f"| {it.get('tag', '')} | {it.get('counterparty', '')} | "
                f"{it.get('description', '')} | {_fmt(it.get('amount_base'))} | "
                f"{it.get('start_date', '')} | {it.get('due_date', '')} | {it.get('status', '')} |")
    elif kind == "tx":
        lines.append("| 日期 | 账本 | 账户 | 描述 | 分类 | 对方 | 原币金额 | 基准金额 | 状态 |")
        lines.append("|---|---|---|---|---|---|---|---|---|")
        for it in items:
            base_amt = it.get("amount_base")
            base_txt = f"{_fmt(base_amt)} {base}" if base_amt is not None else "-"
            lines.append(
                f"| {it.get('date', '')} | {it.get('ledger_name', '')} | {it.get('account_name', '')} | "
                f"{it.get('description', '')} | {it.get('category', '')} | {it.get('counterparty', '')} | "
                f"{it.get('amount', '')} {it.get('currency', '')} | {base_txt} | {it.get('status', '')} |")
    lines.append("</details>")
    return "\n".join(lines)


def render_markdown(s: dict) -> str:
    b = s["base_currency"]
    L: list[str] = []
    L.append(f"# 资产快照 · {s['snapshot_date']}  （基准币种 {b}）\n")
    L.append("## 一、总览\n")
    L.append(f"| 项目 | 金额({b}) |")
    L.append("|---|---|")
    L.append(f"| 现金与存款 | {_fmt(s['cash_deposit'])} |")
    L.append(f"| 投资 | {_fmt(s['investment'])} |")
    L.append(f"| 固定资产净值 | {_fmt(s['fixed_net'])} |")
    L.append(f"| 应收（借出） | {_fmt(s['receivable_open'])} |")
    L.append(f"| **总资产** | **{_fmt(s['total_assets'])}** |")
    L.append(f"| 应付（欠款） | {_fmt(s['payable_open'])} |")
    L.append(f"| **净资产** | **{_fmt(s['net_worth'])}** |\n")
    L.append("## 二、账户余额\n")
    L.append("| 账本 | 账户 | 类型 | 期初 | 交易变动 | 余额(" + b + ") |")
    L.append("|---|---|---|---|---|---|")
    for a in s["accounts"]:
        L.append(f"| {a['ledger_name']} | {a['name']} | {a['type']} | "
                 f"{_fmt(a.get('opening_base', a['opening']))} | {_fmt(a['tx_delta'])} | "
                 f"**{_fmt(a['balance'])}** |")
    L.append("")
    if s["fixed_assets"]:
        L.append("## 三、固定资产（折旧）\n")
        L.append("| 资产 | 分类 | 购入日 | 原值 | 年限 | 残值 | 已提月 | 累计折旧 | 净值 | 折旧率 |")
        L.append("|---|---|---|---|---|---|---|---|---|---|")
        for a in s["fixed_assets"]:
            L.append(f"| {a['name']} | {a['category']} | {a['purchase_date']} | "
                     f"{_fmt(a['cost'])} | {a['useful_life_years']} | {_fmt(a['residual'])} | "
                     f"{a['elapsed_months']} | {_fmt(a['accumulated'])} | **{_fmt(a['net_value'])}** | "
                     f"{a['depreciation_rate']}% |")
        L.append(f"\n合计：原值 {_fmt(s['fixed_cost'])} / 累计折旧 {_fmt(s['fixed_depr'])} / 净值 **{_fmt(s['fixed_net'])}**\n")
    else:
        L.append("## 三、固定资产\n\n（暂无固定资产，可用 `pf add asset` 登记）\n")
    if s["debts"]:
        L.append("## 四、往来债权债务\n")
        L.append("| 类型 | 往来方 | 事由 | 金额(" + b + ") | 起始日 | 到期日 | 状态 |")
        L.append("|---|---|---|---|---|---|---|")
        for d in s["debts"]:
            tag = "应收" if d["kind"] == "receivable" else "应付"
            L.append(f"| {tag} | {d['counterparty']} | {d['description']} | {_fmt(d['amount_base'])} | "
                     f"{d['start_date']} | {d['due_date'] or '-'} | {d['status']} |")
        L.append(f"\n应收未收 **{_fmt(s['receivable_open'])}** / 应付未付 **{_fmt(s['payable_open'])}**\n")
    else:
        L.append("## 四、往来债权债务\n\n（暂无，可用 `pf add debt` 登记）\n")
    if s.get("transfers"):
        L.append("## 四·五、跨账户转账\n")
        L.append("以下转账已自动对齐，**不计入收支统计**（避免重复），但账户余额已反映资金流动。\n")
        L.append("| 日期 | 流向 | 金额 | 描述 | 链长 |")
        L.append("|---|---|---|---|---|")
        for t in s["transfers"]:
            flow = f"{t['from_ledger']}·{t['from_account']} → {t['to_ledger']}·{t['to_account']}"
            chain = f"{t['chain_size']} 笔" if t["chain_size"] > 2 else "2 笔"
            L.append(f"| {t['date']} | {flow} | {_fmt(t['amount_base'])} {b} | "
                     f"{t['description']} | {chain} |")
        L.append(f"\n共 {len(s['transfers'])} 组转账，合计 {_fmt(sum(t['amount_base'] for t in s['transfers']))} {b}（收支统计已排除）\n")
    L.append("## 五、收支统计\n")
    L.append(f"- 全部：收入 **{_fmt(s['income_all'])}** / 支出 **{_fmt(s['expense_all'])}**"
             f" / 结余 **{_fmt(s['income_all'] - s['expense_all'])}** {b}")
    L.append(f"- 本年至今：收入 **{_fmt(s['income_ytd'])}** / 支出 **{_fmt(s['expense_ytd'])}**"
             f" / 结余 **{_fmt(s['income_ytd'] - s['expense_ytd'])}** {b}\n")
    if s["monthly"]:
        L.append("### 月度收支（近 12 个月）\n")
        L.append("| 月份 | 收入 | 支出 | 结余 |")
        L.append("|---|---|---|---|")
        for m, v in s["monthly"]:
            L.append(f"| {m} | {_fmt(v['income'])} | {_fmt(v['expense'])} | "
                     f"{_fmt(v['income'] - v['expense'])} |")
        L.append("")
    if s["categories"]:
        L.append("### 支出分类 TOP10\n")
        L.append("| 分类 | 金额(" + b + ") |")
        L.append("|---|---|")
        for c, v in s["categories"]:
            L.append(f"| {c} | {_fmt(v)} |")
        L.append("")
    if s["cross_border"]:
        L.append("### 跨境收支\n")
        L.append("| 国家/地区 | 笔数 | 收入 | 支出 | 净额 |")
        L.append("|---|---|---|---|---|")
        for c, v in sorted(s["cross_border"].items()):
            L.append(f"| {c} | {v['n']} | {_fmt(v['income'])} | {_fmt(v['expense'])} | "
                     f"{_fmt(v['income'] - v['expense'])} |")
        L.append("")
    if s["fx_rates"]:
        L.append("### 汇率参考（1 外币 = X 基准币）\n")
        L.append("| 币种 | 汇率 | 来源 |")
        L.append("|---|---|---|")
        for r in s["fx_rates"]:
            L.append(f"| {r['quote']} | {r['rate']:.4f} | {r['source']} |")
        L.append("")
    h = s["health"]
    L.append("## 六、预算执行\n")
    if s["budgets"]:
        L.append("| 预算 | 期间 | 额度 | 已支出 | 剩余 | 使用率 | 时间进度 | 状态 |")
        L.append("|---|---|---|---|---|---|---|---|")
        for r in s["budgets"]:
            icon = {"over": "🔴 超支", "warn": "🟠 警告", "ok": "✅ 正常"}[r["status"]]
            pace = f"（{r['pace']}）" if r["pace"] not in ("正常", "-") else ""
            L.append(f"| {r['label']} | {r['period']} | {_fmt(r['amount'])} | {_fmt(r['spent'])} | "
                     f"{_fmt(r['remaining'])} | {r['ratio'] * 100:.0f}% | {r['time_ratio'] * 100:.0f}% | "
                     f"{icon}{pace} |")
    else:
        L.append("（暂无预算，可用 `pf budget set` 设置）")
    L.append("")
    L.append("## 七、提醒\n")
    if s["reminders"]:
        icon = {"danger": "🔴", "warn": "🟠", "info": "🔵"}
        for r in s["reminders"]:
            L.append(f"- {icon.get(r['level'], '•')} **[{r['type']}] {r['title']}** — {r['detail']}")
            if r.get("items"):
                L.append(_render_items_md(r["items"], b))
    else:
        L.append("🎉 暂无提醒，一切正常。")
    L.append("")
    L.append("## 八、数据健康度\n")
    L.append(f"- 交易：已确认 **{h['confirmed']}** / 待确认 {h['pending']} / 跨账户转账 {h.get('transfer', 0)} / 疑似重复 {h['duplicate']}")
    L.append(f"- 对账：转账组 {h.get('align_transfers', 0)} / 重复合并组 {h['align_groups']} / 未匹配 {h['align_unmatched']}")
    return "\n".join(L)


# ---------- HTML 渲染 ----------

def _bar(maxv: float, v: float, color: str = "#2f6fed") -> str:
    w = round(v / maxv * 100, 1) if maxv > 0 else 0
    return (f'<div style="background:{color};height:12px;border-radius:6px;'
            f'width:{w}%;min-width:2px"></div>')


def render_html(s: dict) -> str:
    b = s["base_currency"]
    e = _html.escape

    def money(x, bold=False):
        t = f"{x:,.2f}"
        return f"<b>{t}</b>" if bold else t

    acct_rows = "".join(
        f"<tr><td>{e(a['ledger_name'])}</td><td>{e(a['name'])}</td>"
        f"<td><span class='tag'>{e(a['type'])}</span></td>"
        f"<td>{money(a.get('opening_base', a['opening']))}</td>"
        f"<td>{money(a['tx_delta'])}</td>"
        f"<td class='num'><b>{money(a['balance'])}</b></td></tr>"
        for a in s["accounts"])

    asset_rows = "".join(
        f"<tr><td>{e(a['name'])}</td><td>{e(a['category'])}</td><td>{a['purchase_date']}</td>"
        f"<td>{money(a['cost'])}</td><td>{a['useful_life_years']}y</td>"
        f"<td>{a['elapsed_months']}m</td><td>{money(a['accumulated'])}</td>"
        f"<td class='num'><b>{money(a['net_value'])}</b></td>"
        f"<td>{a['depreciation_rate']}%</td></tr>"
        for a in s["fixed_assets"])

    debt_rows = "".join(
        f"<tr><td>{'应收' if d['kind']=='receivable' else '应付'}</td>"
        f"<td>{e(d['counterparty'])}</td><td>{e(d['description'])}</td>"
        f"<td>{money(d['amount_base'])}</td><td>{d['start_date']}</td>"
        f"<td>{d['due_date'] or '-'}</td><td><span class='tag'>{d['status']}</span></td></tr>"
        for d in s["debts"])

    max_m = max([max(v["income"], v["expense"]) for _, v in s["monthly"]] + [1])
    month_rows = "".join(
        f"<tr><td>{m}</td><td>{money(v['income'])}</td><td>{money(v['expense'])}</td>"
        f"<td class='num'>{money(v['income']-v['expense'])}</td></tr>"
        for m, v in s["monthly"])
    month_bars = "".join(
        f"<div class='bar-row'><div class='bar-label'>{m[2:]}</div>"
        f"<div class='bar-track'>{_bar(max_m, v['income'], '#2f6fed')}{_bar(max_m, v['expense'], '#e05252')}</div>"
        f"<div class='bar-val'>{money(v['expense'])}</div></div>"
        for m, v in s["monthly"][-6:])

    max_c = max([v for _, v in s["categories"]] + [1])
    cat_bars = "".join(
        f"<div class='bar-row'><div class='bar-label'>{e(c)}</div>"
        f"<div class='bar-track'>{_bar(max_c, v)}</div>"
        f"<div class='bar-val'>{money(v)}</div></div>"
        for c, v in s["categories"])

    cross_rows = "".join(
        f"<tr><td>{e(c)}</td><td>{v['n']}</td><td>{money(v['income'])}</td>"
        f"<td>{money(v['expense'])}</td><td class='num'>{money(v['income']-v['expense'])}</td></tr>"
        for c, v in sorted(s["cross_border"].items()))
    fx_rows = "".join(
        f"<tr><td>{e(r['quote'])}</td><td>{r['rate']:.4f}</td><td>{e(r['source'])}</td></tr>"
        for r in s["fx_rates"])
    h = s["health"]
    asset_block = (asset_rows if s["fixed_assets"]
                   else "<tr><td colspan='9' class='empty'>暂无固定资产</td></tr>")
    debt_block = (debt_rows if s["debts"]
                  else "<tr><td colspan='7' class='empty'>暂无往来债权债务</td></tr>")

    # 跨账户转账
    transfer_rows_html = "".join(
        f"<tr><td>{t['date']}</td>"
        f"<td>{e(t['from_ledger'])}·{e(t['from_account'])}</td>"
        f"<td>→</td>"
        f"<td>{e(t['to_ledger'])}·{e(t['to_account'])}</td>"
        f"<td class='num'>{money(t['amount_base'])}</td>"
        f"<td>{e(t['description'])}</td>"
        f"<td>{t['chain_size']} 笔</td></tr>"
        for t in s.get("transfers", []))
    transfer_total = sum(t["amount_base"] for t in s.get("transfers", []))
    transfer_block = (transfer_rows_html if s.get("transfers")
                      else "<tr><td colspan='7' class='empty'>暂无跨账户转账</td></tr>")

    # 预算执行
    budget_rows = "".join(
        f"<tr><td>{e(r['label'])}</td><td>{r['period']}</td><td>{money(r['amount'])}</td>"
        f"<td>{money(r['spent'])}</td><td class='num'>{money(r['remaining'])}</td>"
        f"<td>{r['ratio'] * 100:.0f}%</td><td>{r['time_ratio'] * 100:.0f}%</td>"
        f"<td><span class='tag {('tag-red' if r['status']=='over' else 'tag-amber' if r['status']=='warn' else 'tag-green')}'>"
        f"{'超支' if r['status']=='over' else '警告' if r['status']=='warn' else '正常'}</span></td></tr>"
        for r in s["budgets"])
    budget_block = (budget_rows if s["budgets"]
                    else "<tr><td colspan='8' class='empty'>暂无预算，可用 pf budget set 设置</td></tr>")

    # 提醒
    rem_icon = {"danger": "🔴", "warn": "🟠", "info": "🔵"}

    def _rem_items_block(items: list[dict]) -> str:
        if not items:
            return ""
        kind = items[0].get("kind", "")
        rows = ""
        if kind == "budget":
            rows = "".join(
                f"<tr><td>{e(it.get('label',''))}</td><td>{e(it.get('period',''))}</td>"
                f"<td>{money(it.get('amount',0))}</td><td>{money(it.get('spent',0))}</td>"
                f"<td class='num'>{money(it.get('remaining',0))}</td>"
                f"<td>{it.get('ratio',0)*100:.0f}%</td>"
                f"<td><span class='tag {('tag-red' if it.get('status')=='over' else 'tag-amber' if it.get('status')=='warn' else 'tag-green')}'>"
                f"{'超支' if it.get('status')=='over' else '警告' if it.get('status')=='warn' else '正常'}</span></td></tr>"
                for it in items)
            header = f"<tr><th>预算</th><th>期间</th><th>额度({e(b)})</th><th>已支出({e(b)})</th><th>剩余({e(b)})</th><th>使用率</th><th>状态</th></tr>"
        elif kind == "debt":
            rows = "".join(
                f"<tr><td>{e(it.get('tag',''))}</td><td>{e(it.get('counterparty',''))}</td>"
                f"<td>{e(it.get('description',''))}</td><td>{money(it.get('amount_base',0))}</td>"
                f"<td>{it.get('start_date','')}</td><td>{it.get('due_date','')}</td>"
                f"<td><span class='tag'>{e(it.get('status',''))}</span></td></tr>"
                for it in items)
            header = f"<tr><th>类型</th><th>往来方</th><th>事由</th><th>金额({e(b)})</th><th>起始</th><th>到期</th><th>状态</th></tr>"
        elif kind == "tx":
            rows = "".join(
                f"<tr><td>{it.get('date','')}</td><td>{e(it.get('ledger_name',''))}</td>"
                f"<td>{e(it.get('account_name',''))}</td><td>{e(it.get('description',''))}</td>"
                f"<td>{e(it.get('category',''))}</td><td>{e(it.get('counterparty',''))}</td>"
                f"<td>{it.get('amount','')} {e(it.get('currency',''))}</td>"
                f"<td class='num'>{money(it.get('amount_base',0) or 0)}</td>"
                f"<td><span class='tag'>{e(it.get('status',''))}</span></td></tr>"
                for it in items)
            header = "<tr><th>日期</th><th>账本</th><th>账户</th><th>描述</th><th>分类</th><th>对方</th><th>原币金额</th><th>基准金额</th><th>状态</th></tr>"
        else:
            return ""
        return (f"<details class='rem-items'><summary>查看 {len(items)} 条关联数据</summary>"
                f"<table>{header}{rows}</table></details>")

    rem_items = "".join(
        f"<div class='rem rem-{r['level']}'><b>{rem_icon.get(r['level'], '•')} {e(r['title'])}</b>"
        f"<div class='rem-d'>{e(r['detail'])}</div>{_rem_items_block(r.get('items', []))}</div>"
        for r in s["reminders"])
    rem_banner = ""
    rc = s.get("reminder_counts", {})
    if sum(rc.values()):
        kind = "danger" if rc.get("danger") else ("warn" if rc.get("warn") else "info")
        rem_banner = (f"<div class='rem rem-{kind}' style='margin-bottom:16px'>"
                      f"<b>{rem_icon[kind]} {sum(rc.values())} 条待办提醒</b>"
                      f"<div class='rem-d'>超支 {rc.get('danger', 0)} · 预警 {rc.get('warn', 0)} · 待办 {rc.get('info', 0)}"
                      f"（详见下方「提醒」）</div></div>")

    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>资产快照 · {e(s['snapshot_date'])}</title>
<style>
:root{{--bg:#f5f6f8;--card:#fff;--ink:#1a1d21;--sub:#6b7280;--line:#e5e7eb;
--blue:#2f6fed;--red:#e05252;--green:#1f9d61;--amber:#d97706;}}
*{{box-sizing:border-box;margin:0;padding:0}}
body{{background:var(--bg);color:var(--ink);font:14px/1.6 -apple-system,"PingFang SC","Helvetica Neue",sans-serif;padding:24px}}
.wrap{{max-width:980px;margin:0 auto}}
h1{{font-size:22px;font-weight:700}}
.sub{{color:var(--sub);font-size:13px;margin:4px 0 20px}}
.grid{{display:grid;grid-template-columns:repeat(4,1fr);gap:12px;margin-bottom:20px}}
.card{{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:16px}}
.card .k{{color:var(--sub);font-size:12px}}
.card .v{{font-size:22px;font-weight:700;margin-top:2px}}
.card .v.green{{color:var(--green)}}.card .v.red{{color:var(--red)}}.card .v.blue{{color:var(--blue)}}
section{{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:18px;margin-bottom:16px}}
h2{{font-size:15px;margin-bottom:12px;padding-left:9px;border-left:3px solid var(--blue)}}
table{{width:100%;border-collapse:collapse;font-size:13px}}
th,td{{text-align:left;padding:7px 10px;border-bottom:1px solid var(--line)}}
th{{color:var(--sub);font-weight:600;font-size:12px;background:#fafbfc}}
td.num{{text-align:right}}
.tag{{display:inline-block;background:#eef2ff;color:#3730a3;border-radius:4px;padding:0 7px;font-size:12px}}
.empty{{color:var(--sub);text-align:center;padding:16px}}
.bar-row{{display:flex;align-items:center;gap:10px;margin:6px 0}}
.bar-label{{width:64px;font-size:12px;color:var(--sub);text-align:right}}
.bar-track{{flex:1;display:flex;gap:3px;background:#f2f3f5;border-radius:6px;overflow:hidden}}
.bar-val{{width:90px;font-size:12px;color:var(--sub)}}
.hint{{color:var(--sub);font-size:12px;margin-top:10px}}
.rem{{border-radius:8px;padding:9px 12px;margin:8px 0;font-size:13px}}
.rem-danger{{background:#fdecec;border:1px solid #f3c1c1}}
.rem-warn{{background:#fdf3e3;border:1px solid #f0d5a8}}
.rem-info{{background:#eef4ff;border:1px solid #c9d8f7}}
.rem-d{{color:var(--sub);font-size:12px;margin-top:2px}}
.rem-items{{margin-top:8px}}
.rem-items summary{{cursor:pointer;color:var(--blue);font-size:12px}}
.rem-items table{{margin-top:8px;font-size:12px}}
.rem-items td,.rem-items th{{padding:5px 8px}}
.tag-red{{background:#fdecec;color:#b91c1c}}
.tag-amber{{background:#fdf3e3;color:#b45309}}
.tag-green{{background:#e7f6ee;color:#15803d}}
.foot{{color:var(--sub);font-size:12px;text-align:center;margin-top:20px}}
</style></head><body><div class="wrap">
<h1>个人资产快照</h1>
<div class="sub">{e(s['snapshot_date'])} · 基准币种 {e(b)} · 数据来源：多账本归一解析</div>

<div class="grid">
  <div class="card"><div class="k">总资产</div><div class="v blue">{money(s['total_assets'])}</div></div>
  <div class="card"><div class="k">总负债(应付)</div><div class="v red">{money(s['total_liabilities'])}</div></div>
  <div class="card"><div class="k">净资产</div><div class="v green">{money(s['net_worth'])}</div></div>
  <div class="card"><div class="k">本年结余</div><div class="v">{money(s['income_ytd']-s['expense_ytd'])}</div></div>
</div>
{rem_banner}

<section><h2>账户余额（按账本）</h2>
<table><tr><th>账本</th><th>账户</th><th>类型</th><th>期初</th><th>交易变动</th><th>余额({e(b)})</th></tr>
{acct_rows}</table>
<div class="hint">现金与存款 {money(s['cash_deposit'])} · 投资 {money(s['investment'])} · 固定资产净值 {money(s['fixed_net'])} · 应收 {money(s['receivable_open'])}</div>
</section>

<section><h2>固定资产（折旧）</h2>
<table><tr><th>资产</th><th>分类</th><th>购入日</th><th>原值</th><th>年限</th><th>已提月</th><th>累计折旧</th><th>净值</th><th>折旧率</th></tr>
{asset_block}</table>
<div class="hint">原值 {money(s['fixed_cost'])} / 累计折旧 {money(s['fixed_depr'])} / 净值 <b>{money(s['fixed_net'])}</b></div>
</section>

<section><h2>往来债权债务</h2>
<table><tr><th>类型</th><th>往来方</th><th>事由</th><th>金额({e(b)})</th><th>起始</th><th>到期</th><th>状态</th></tr>
{debt_block}</table>
</section>

<section><h2>跨账户转账</h2>
<table><tr><th>日期</th><th>来源(账本·账户)</th><th></th><th>目标(账本·账户)</th><th>金额({e(b)})</th><th>描述</th><th>链长</th></tr>
{transfer_block}</table>
<div class="hint">转账已自动对齐，<b>不计入收支统计</b>（避免重复），但账户余额已反映资金流动。{('共 ' + str(len(s['transfers'])) + ' 组，合计 ' + money(transfer_total) if s.get('transfers') else '')}</div>
</section>

<section><h2>月度收支（近 12 月）</h2>
<div style="display:grid;grid-template-columns:1fr 1fr;gap:24px">
<div><table><tr><th>月份</th><th>收入</th><th>支出</th><th>结余</th></tr>{month_rows}</table></div>
<div>{month_bars}</div></div>
</section>

<section><h2>支出分类 TOP10</h2>{cat_bars or '<div class="empty">暂无分类数据</div>'}</section>

<section><h2>预算执行（{e(s['snapshot_date'][:7])}）</h2>
<table><tr><th>预算</th><th>期间</th><th>额度</th><th>已支出</th><th>剩余</th><th>使用率</th><th>时间进度</th><th>状态</th></tr>
{budget_block}</table>
<div class="hint">使用率 = 已支出/额度；时间进度 = 当月/当年已过比例；使用率明显高于时间进度说明花得偏快。</div>
</section>

<section><h2>提醒</h2>
{rem_items or '<div class="empty">🎉 暂无提醒，一切正常</div>'}
</section>

<section><h2>跨境收支</h2>
<table><tr><th>国家/地区</th><th>笔数</th><th>收入</th><th>支出</th><th>净额</th></tr>
{cross_rows or '<tr><td colspan="5" class="empty">暂无跨境交易</td></tr>'}</table>
</section>

<section><h2>汇率参考 · 数据健康度</h2>
<table><tr><th>币种</th><th>汇率(1外币={e(b)})</th><th>来源</th></tr>{fx_rows}</table>
<div class="hint">已确认 {h['confirmed']} · 待确认 {h['pending']} · 跨账户转账 {h.get('transfer',0)} · 疑似重复 {h['duplicate']} · 转账组 {h.get('align_transfers',0)} · 重复合并组 {h['align_groups']} · 未匹配 {h['align_unmatched']}</div>
</section>

<div class="foot">由 personal-finance-consolidator Skill 生成 · 金额单位：{e(b)}</div>
</div></body></html>"""
