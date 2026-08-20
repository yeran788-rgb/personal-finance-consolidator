#!/usr/bin/env python3
"""pf — 个人资产收支多账本归一解析 CLI。

用法示例：
  pf init --base CNY                         初始化账本（默认 ~/.finance/ledger.db）
  pf ledger --add 招行信用卡 --currency CNY            建账本
  pf account add 招行 --ledger 招行信用卡 --type credit --opening 0
  pf import 账单.csv --ledger 招行信用卡      导入文件（CSV/Excel/PDF/JSON/图片自动识别）
  pf add --desc "工资" --amount 15000 --kind income --date 2026-08-01 --account 招行  手动记交易
  pf add asset "MacBook Pro" 2025-01-15 19999 --years 3
  pf add debt receivable "张三" 5000 --due 2026-12-31
  pf fx                                    更新汇率（frankfurter.app，离线自动兜底）
  pf align                                 自动对账（跨账本合并去重）
  pf budget set --scope category --target 餐饮 --amount 2000   设置预算
  pf budget report [--month 2026-08]       预算执行报告
  pf remind [--due-in 7]                   提醒：超支/逾期/待复核
  pf snapshot --format html --out 快照.html  生成资产快照
  pf status                                 数据概览
  pf export                                 导出全部交易 CSV
"""
from __future__ import annotations

import argparse
import csv
import sys
from datetime import date

from pfcore import align, budget, depreciation, fx, importers, snapshot
from pfcore.db import FinanceDB, today


def cmd_init(args):
    db = FinanceDB(args.dir)
    db.set_setting("base_currency", args.base)
    print(f"✅ 已初始化: {db.path}")
    print(f"   基准币种: {args.base}（所有外币交易将归一为 {args.base}）")
    print(f"   数据目录: {db.data_dir}")
    if args.ledger:
        lid = db.ensure_ledger(args.ledger, args.base)
        print(f"   已创建账本: {args.ledger} (id={lid})")
    db.close()


def cmd_status(args):
    db = FinanceDB(args.dir)
    print(f"数据目录: {db.data_dir}")
    print(f"基准币种: {db.base_currency}")
    ledgers = db.list_ledgers()
    print(f"\n账本 ({len(ledgers)}):")
    for l in ledgers:
        print(f"  [{l['id']}] {l['name']} ({l['type']}, {l['currency']}) - {l['tx_count']} 笔交易")
    counts = db.tx_counts_by_status()
    print(f"\n交易: 已确认 {counts.get('confirmed',0)} / 待确认 {counts.get('pending',0)} / "
          f"跨账户转账 {counts.get('transfer',0)} / 重复 {counts.get('duplicate',0)}")
    print(f"固定资产: {len(db.list_assets())} 项")
    open_debts = [d for d in db.list_debts() if d['status'] != 'settled']
    print(f"往来债权债务(未结): {len(open_debts)} 笔")
    db.close()


def cmd_ledger(args):
    db = FinanceDB(args.dir)
    if args.add:
        lid = db.add_ledger(args.add, type_=args.type, currency=args.currency, note=args.note)
        print(f"✅ 账本已创建: {args.add} (id={lid})")
    else:
        print(f"{'ID':<4}{'名称':<20}{'类型':<12}{'币种':<8}{'交易数':<8}")
        for l in db.list_ledgers():
            print(f"{l['id']:<4}{l['name']:<20}{l['type']:<12}{l['currency']:<8}{l['tx_count']:<8}")
    db.close()


def cmd_account(args):
    db = FinanceDB(args.dir)
    if args.add:
        lid = db.ensure_ledger(args.ledger)
        aid = db.add_account(lid, args.add, type_=args.type, currency=args.currency,
                             opening_balance=args.opening, note=args.note)
        print(f"✅ 账户已创建: {args.add} (id={aid}, 账本={args.ledger}, 期初={args.opening} {args.currency})")
    else:
        print(f"{'ID':<4}{'账本':<18}{'账户':<18}{'类型':<10}{'币种':<8}{'期初':<10}")
        for a in db.list_accounts():
            print(f"{a['id']:<4}{a['ledger_name']:<18}{a['name']:<18}{a['type']:<10}"
                  f"{a['currency']:<8}{a['opening_balance']:<10}")
    db.close()


def cmd_import(args):
    db = FinanceDB(args.dir)
    lid = db.ensure_ledger(args.ledger, db.base_currency)
    account_id = None
    if args.account:
        account_id = db.ensure_account(lid, args.account, type_=args.type, currency=db.base_currency)
    total = 0
    for path in args.files:
        try:
            cands = importers.import_file(db, path, lid, account_id,
                                          status=args.status,
                                          encoding=args.encoding,
                                          kind_override=args.kind,
                                          country_override=args.country)
        except Exception as e:
            print(f"❌ {path}: {e}")
            continue
        ok = len(cands)
        skipped = ok - sum(1 for c in cands if c.get("date"))
        total += ok
        print(f"  ✅ {path}: 解析 {ok} 条候选交易（跳过无效日期 {skipped}）")
    print(f"\n导入完成，共 {total} 条。状态: {args.status}。")
    print("提示: 运行 `pf align` 自动对账去重（跨账本同笔消费合并），或 `pf snapshot` 生成资产快照。")
    db.close()


def cmd_add(args):
    db = FinanceDB(args.dir)
    if args.asset:
        name, pur_date = args.asset
        cost = float(args.amount)
        rate, src = fx.rate_for(db, args.currency, pur_date)
        aid = db.add_asset(name=name, purchase_date=pur_date,
                           purchase_amount=cost, currency=args.currency,
                           amount_base=round(cost * rate, 2),
                           useful_life_years=args.years, residual_rate=args.residual,
                           category=args.category, note=args.note)
        print(f"✅ 固定资产已登记: {name} 原值 {cost} {args.currency} "
              f"≈ {cost * rate:.2f} {db.base_currency}（汇率 {rate:.4f} {src}）")
        db.close()
        return
    if args.debt:
        kind, counterparty = args.debt
        amt = float(args.amount)
        rate, src = fx.rate_for(db, args.currency, args.date)
        did = db.add_debt(kind=kind, counterparty=counterparty, amount=amt,
                          currency=args.currency, amount_base=round(amt * rate, 2),
                          start_date=args.date, due_date=args.due,
                          description=args.desc or "", note=args.note)
        print(f"✅ 债权债务已登记: {kind} {counterparty} {amt} {args.currency} "
              f"≈ {amt * rate:.2f} {db.base_currency}")
        db.close()
        return
    # 交易
    if not (args.desc and args.amount):
        print("错误: 需要 --desc 和 --amount", file=sys.stderr)
        sys.exit(2)
    lid = db.ensure_ledger(args.ledger, db.base_currency)
    account_id = None
    if args.account:
        account_id = db.ensure_account(lid, args.account, type_=args.type, currency=db.base_currency)
    rate, src = fx.rate_for(db, args.currency, args.date)
    sign = 1 if args.kind == "income" else -1
    tid = db.add_tx(date_=args.date, description=args.desc, amount=abs(float(args.amount)),
                    currency=args.currency, kind=args.kind,
                    amount_base=round(sign * abs(float(args.amount)) * rate, 2),
                    fx_rate=rate, ledger_id=lid, account_id=account_id,
                    category=args.category or "", counterparty=args.counterparty or "",
                    country=args.country or "", status="confirmed")
    print(f"✅ 交易已记录 #{tid}: {args.date} [{args.kind}] {args.desc} "
          f"{abs(float(args.amount))} {args.currency} ≈ "
          f"{sign * abs(float(args.amount)) * rate:.2f} {db.base_currency}")
    db.close()


def cmd_fx(args):
    db = FinanceDB(args.dir)
    rates = fx.update_fx(db, date_=args.date, silent=False)
    db.close()


def cmd_align(args):
    db = FinanceDB(args.dir)
    result = align.align(db, max_day_gap=args.day_gap, min_sim=args.sim)
    st = result["stats"]
    print(f"对账完成: 共 {st['total']} 笔")
    if st["transfers"]:
        print(f"\n📥 跨账户转账 {st['transfers']} 组（{st['transfer_txs']} 笔，已标 transfer，"
              f"收支统计排除，账户余额仍计入）:")
        for gid, g in result["transfers"][:args.limit]:
            exp = next((t for t in g if t["kind"] == "expense"), g[0])
            inc = next((t for t in g if t["kind"] == "income"), g[-1])
            flow = f"{exp['ledger_name']}·{exp['account_name']} → {inc['ledger_name']}·{inc['account_name']}"
            amt = abs(exp["amount"])
            print(f"  转账#{gid}: {exp['date']} {flow}  {amt:,.2f} {exp['currency']}  「{exp['description']}」"
                  + (f" + {len(g)-2} 笔链式" if len(g) > 2 else ""))
    if st["groups"]:
        print(f"\n📎 跨账本重复 {st['groups']} 组（{st['matched_in_groups']} 笔，首条保留 confirmed，其余标 duplicate）:")
        for gid, g in result["groups"][:args.limit]:
            desc = g[0]["description"]
            d = ", ".join(f"{t['ledger_name']}({t['amount']} {t['currency']})" for t in g)
            print(f"  组#{gid}: {desc} — {d}")
    print(f"\n未匹配 {st['unmatched']} 笔，疑似同账本重复 {st['dup_suspects']} 条")
    if result["duplicates"]:
        print(f"（可用 pf export --status duplicate 导出复核）")
    db.close()


def cmd_snapshot(args):
    db = FinanceDB(args.dir)
    s = snapshot.build_snapshot(db, args.date or today())
    md = snapshot.render_markdown(s)
    base = s["base_currency"]
    base_out = args.out or f"资产快照_{s['snapshot_date']}"
    if args.format in ("md", "both"):
        out = base_out if base_out.lower().endswith(".md") else base_out + ".md"
        with open(out, "w", encoding="utf-8") as f:
            f.write(md)
        print(f"✅ Markdown 快照: {out}")
    if args.format in ("html", "both"):
        out = base_out if base_out.lower().endswith(".html") else base_out + ".html"
        with open(out, "w", encoding="utf-8") as f:
            f.write(snapshot.render_html(s))
        print(f"✅ HTML 快照: {out}")
    print(f"\n净资产: {s['net_worth']:,.2f} {base} "
          f"(总资产 {s['total_assets']:,.2f} - 负债 {s['total_liabilities']:,.2f})")
    if args.print:
        print("\n" + "=" * 60)
        print(md)
    db.close()


def cmd_budget(args):
    db = FinanceDB(args.dir)
    action = args.action
    if action == "set":
        if not args.scope:
            print("错误: set 需要 --scope overall/category/account/ledger", file=sys.stderr)
            sys.exit(2)
        if not args.amount:
            print("错误: set 需要 --amount", file=sys.stderr)
            sys.exit(2)
        if args.scope == "overall" and args.target:
            print("错误: overall 预算不能指定 --target", file=sys.stderr)
            sys.exit(2)
        if args.scope != "overall" and not args.target:
            print(f"错误: {args.scope} 预算需要 --target", file=sys.stderr)
            sys.exit(2)
        bid = db.add_budget(scope=args.scope, target=args.target or "",
                            period=args.period or "monthly", amount=args.amount,
                            note=args.note or "")
        print(f"✅ 预算已设置 #{bid}: {budget.SCOPE_LABEL.get(args.scope, args.scope)}"
              + (f"·{args.target}" if args.target else "")
              + f" {args.amount:,.2f} {db.base_currency}/{args.period or 'monthly'}")
        db.close()
        return
    if action == "del":
        if not args.ids:
            print("错误: del 需要预算 ID，如 `pf budget del 1 2`", file=sys.stderr)
            sys.exit(2)
        for sid in args.ids:
            ok = db.del_budget(sid)
            print(f"{'✅ 已删除预算 #' + str(sid) if ok else f'⚠️ 预算 #{sid} 不存在'}")
        db.close()
        return
    if action == "update":
        if not args.ids:
            print("错误: update 需要预算 ID，如 `pf budget update 1 --amount 50000`", file=sys.stderr)
            sys.exit(2)
        sid = args.ids[0]
        if not db.get_budget(sid):
            print(f"❌ 预算 #{sid} 不存在", file=sys.stderr)
            sys.exit(2)
        if not (args.scope or args.target or args.period or args.amount or args.note):
            print("错误: update 至少需要一个修改项（--scope/--target/--period/--amount/--note）",
                  file=sys.stderr)
            sys.exit(2)
        db.update_budget(sid, scope=args.scope, target=args.target,
                         period=args.period, amount=args.amount, note=args.note)
        print(f"✅ 预算 #{sid} 已更新")
        db.close()
        return
    if action == "list":
        rows = db.list_budgets()
        if not rows:
            print("（暂无预算，可用 `pf budget set` 设置）")
        else:
            print(f"{'ID':<4}{'范围':<20}{'期间':<10}{'额度':>14}  备注")
            for b in rows:
                label = budget.SCOPE_LABEL.get(b["scope"], b["scope"])
                if b["target"]:
                    label += f"·{b['target']}"
                print(f"{b['id']:<4}{label:<20}{b['period']:<10}{b['amount']:>14,.2f}  {b['note']}")
        db.close()
        return
    # report（默认）
    month = args.month or date.today().strftime("%Y-%m")
    rows = budget.budget_report(db, month)
    if not rows:
        print(f"（{month} 无预算，可用 `pf budget set` 设置）")
        db.close()
        return
    print(f"📊 预算执行报告 · {month}（基准 {db.base_currency}）\n")
    print(f"{'范围':<20}{'期间':<8}{'预算':>14}{'已支出':>14}{'剩余':>14}{'使用率':>8}{'进度':>7}  状态")
    for r in rows:
        icon = {"over": "🔴 超支", "warn": "🟠 警告", "ok": "✅ 正常"}[r["status"]]
        pace = r["pace"] if r["pace"] != "正常" else ""
        print(f"{r['label']:<20}{r['period']:<8}{r['amount']:>14,.2f}{r['spent']:>14,.2f}"
              f"{r['remaining']:>14,.2f}{r['ratio'] * 100:>7.0f}%"
              f"{r['time_ratio'] * 100:>6.0f}%  {pace} {icon}")
    print("\n进度 = 时间已过比例（月/年）；使用率高于时间进度即花得偏快。")
    db.close()


def cmd_remind(args):
    db = FinanceDB(args.dir)
    reminders = budget.build_reminders(db, due_in=args.due_in, month=args.month)
    print(budget.render_reminders_text(reminders))
    print(f"\n共 {len(reminders)} 条提醒（--due-in {args.due_in} 天）")
    db.close()


def cmd_export(args):
    db = FinanceDB(args.dir)
    out = args.out or "transactions.csv"
    with open(out, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["id", "date", "description", "amount", "currency", "kind",
                    "amount_base", "fx_rate", "category", "counterparty", "country",
                    "status", "ledger", "account"])
        for t in db.list_txs(status=args.status):
            w.writerow([t["id"], t["date"], t["description"], t["amount"], t["currency"],
                        t["kind"], t["amount_base"], t["fx_rate"], t["category"],
                        t["counterparty"], t["country"], t["status"],
                        t["ledger_name"], t["account_name"]])
    print(f"✅ 已导出 {out} (UTF-8 BOM, Excel 可直接打开)")
    db.close()


def main(argv=None):
    p = argparse.ArgumentParser(prog="pf", description="个人资产收支多账本归一解析")
    p.add_argument("--dir", default=None, help="数据目录（默认 $PF_DIR 或 ~/.finance）")
    sub = p.add_subparsers(dest="cmd")

    sp = sub.add_parser("init", help="初始化账本")
    sp.add_argument("--base", default="CNY", help="基准币种（默认 CNY）")
    sp.add_argument("--ledger", default=None, help="同时创建首个账本名")
    sp.set_defaults(fn=cmd_init)

    sp = sub.add_parser("status", help="数据概览")
    sp.set_defaults(fn=cmd_status)

    sp = sub.add_parser("ledger", help="管理账本")
    sp.add_argument("--add", help="新建账本名")
    sp.add_argument("--type", default="personal", help="personal/business")
    sp.add_argument("--currency", default="CNY")
    sp.add_argument("--note", default="")
    sp.set_defaults(fn=cmd_ledger)

    sp = sub.add_parser("account", help="管理账户")
    sp.add_argument("--add", help="新建账户名")
    sp.add_argument("--ledger", default="个人", help="所属账本")
    sp.add_argument("--type", default="bank", help="cash/bank/credit/wallet/investment")
    sp.add_argument("--currency", default="CNY")
    sp.add_argument("--opening", type=float, default=0.0, help="期初余额(原币)")
    sp.add_argument("--note", default="")
    sp.set_defaults(fn=cmd_account)

    sp = sub.add_parser("import", help="导入账单文件（CSV/Excel/PDF/JSON/图片自动识别）")
    sp.add_argument("files", nargs="+", help="文件路径")
    sp.add_argument("--ledger", default="个人", help="归入账本")
    sp.add_argument("--account", default=None, help="归入账户（不存在则自动创建）")
    sp.add_argument("--type", default="bank", help="自动创建账户时的类型")
    sp.add_argument("--status", default="confirmed",
                    help="confirmed/pending（默认 confirmed 直接入账；OCR 图片建议 --status pending 人工复核）")
    sp.add_argument("--kind", default=None, choices=["income", "expense"],
                    help="整文件强制收支类型（如全部是支出）")
    sp.add_argument("--country", default=None, help="整文件跨境国家标签（如 US）")
    sp.add_argument("--encoding", default=None, help="CSV 编码（默认自动 UTF-8/GBK）")
    sp.set_defaults(fn=cmd_import)

    sp = sub.add_parser("add", help="手动记账：交易 / 固定资产 / 债权债务")
    sp.add_argument("--asset", nargs=2, metavar=("名称", "日期"),
                    help="登记固定资产: 名称 日期（金额用 --amount）")
    sp.add_argument("--debt", nargs=2, metavar=("kind", "往来方"),
                    help="登记债权债务: receivable/payable 往来方（金额用 --amount）")
    sp.add_argument("--amount", type=float, help="金额（原币）")
    sp.add_argument("--currency", default="CNY")
    sp.add_argument("--date", default=None, help="日期 YYYY-MM-DD（默认今天）")
    sp.add_argument("--desc", default=None, help="交易描述")
    sp.add_argument("--kind", default="expense", choices=["income", "expense", "transfer"])
    sp.add_argument("--category", default="", help="分类")
    sp.add_argument("--counterparty", default="", help="对方/商户")
    sp.add_argument("--country", default="", help="跨境国家")
    sp.add_argument("--ledger", default="个人")
    sp.add_argument("--account", default=None)
    sp.add_argument("--type", default="bank")
    sp.add_argument("--years", type=float, default=3.0, help="资产使用年限（年）")
    sp.add_argument("--residual", type=float, default=0.05, help="残值率")
    sp.add_argument("--due", default="", help="债权债务到期日")
    sp.add_argument("--note", default="")
    sp.set_defaults(fn=cmd_add)

    sp = sub.add_parser("fx", help="更新汇率（frankfurter.app，离线自动兜底）")
    sp.add_argument("--date", default=None, help="指定汇率日期 YYYY-MM-DD")
    sp.set_defaults(fn=cmd_fx)

    sp = sub.add_parser("align", help="自动对账：跨账本合并去重")
    sp.add_argument("--day-gap", type=int, default=3, help="日期容差天数（默认 3）")
    sp.add_argument("--sim", type=float, default=0.6, help="描述相似度阈值（默认 0.6）")
    sp.add_argument("--limit", type=int, default=20, help="展示条数上限")
    sp.set_defaults(fn=cmd_align)

    sp = sub.add_parser("snapshot", help="生成资产快照")
    sp.add_argument("--format", default="both", choices=["md", "html", "both"])
    sp.add_argument("--out", default=None, help="输出文件（md/html 各自默认文件名）")
    sp.add_argument("--date", default=None, help="快照日期 YYYY-MM-DD（默认今天）")
    sp.add_argument("--print", action="store_true", help="同时打印 Markdown 到终端")
    sp.set_defaults(fn=cmd_snapshot)

    sp = sub.add_parser("budget", help="预算：set/list/report/del/update")
    sp.add_argument("action", nargs="?", default="report",
                    choices=["set", "list", "report", "del", "update"],
                    help="操作（默认 report）")
    sp.add_argument("ids", nargs="*", type=int, help="del/update 目标预算 ID")
    sp.add_argument("--scope", default=None, choices=["overall", "category", "account", "ledger"],
                    help="范围：总/分类/账户/账本")
    sp.add_argument("--target", default=None, help="范围目标名（分类名/账户名/账本名）")
    sp.add_argument("--amount", type=float, default=None, help="预算额度（基准币种）")
    sp.add_argument("--period", default=None, choices=["monthly", "yearly"],
                    help="期间：月度/年度（默认 monthly）")
    sp.add_argument("--note", default=None, help="备注")
    sp.add_argument("--month", default=None, help="报告月份 YYYY-MM（默认当前月）")
    sp.set_defaults(fn=cmd_budget)

    sp = sub.add_parser("remind", help="提醒：预算超支/债务逾期/待复核")
    sp.add_argument("--due-in", type=int, default=7, help="临近到期预警天数（默认 7）")
    sp.add_argument("--month", default=None, help="预算口径月份 YYYY-MM（默认当前月）")
    sp.set_defaults(fn=cmd_remind)

    sp = sub.add_parser("export", help="导出全部交易 CSV（UTF-8 BOM）")
    sp.add_argument("--out", default="transactions.csv")
    sp.add_argument("--status", default=None,
                    help="按状态过滤（confirmed/pending/transfer/duplicate）")
    sp.set_defaults(fn=cmd_export)

    args = p.parse_args(argv)
    if not hasattr(args, "fn"):
        p.print_help()
        sys.exit(1)
    args.fn(args)


if __name__ == "__main__":
    main()
