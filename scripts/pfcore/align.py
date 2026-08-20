"""自动对齐零散账单：跨账本转账识别 + 模糊匹配去重。

两类匹配（互斥，一笔交易只属于一类）：

**跨账户转账 (transfer)**
  场景：银行提现到微信、微信转支付宝、信用卡还款等。
  规则（全部满足）：
  0. 跨账本 + 反向：a.kind != b.kind（一边 income 一边 expense）
  1. 日期相近：|d1 - d2| <= max_day_gap
  2. 金额相近：原币等值或基准币种相差 <= 1%
  3. 描述信号：任一方含转账关键词（转账/转入/提现/充值/还款…），
     或描述相似度 >= min_sim，或精确金额匹配且日期差 <= 1 天
  → 组内全部标 `transfer` 状态，收支统计排除，账户余额仍计入

**跨账本重复 (duplicate)**
  场景：同一笔消费出现在信用卡账单 + 银行流水（同向）。
  规则：跨账本 + 同向 + 日期相近 + 金额相近 + 描述相似 >= min_sim
  → 组内首条保留 `confirmed`，其余标 `duplicate`（收支统计排除）

**同账本疑似重复**
  同账本同账户同日同额描述相似 >= 0.9 → 标 `duplicate`
"""
from __future__ import annotations

import re
from itertools import combinations

from .db import FinanceDB

STOP_TOKENS = {
    "交易", "支付", "付款", "消费", "收入", "支出", "转账", "退款", "入账", "出账",
    "待确认", "pos", "payment", "purchase", "debit", "credit", "transfer",
}

# 转账关键词：描述中含这些词时，跨账本反向匹配更可能是转账而非无关碰撞
# 注意：裸"还款"不算（"朋友还款"是借贷结清，非账户间转账）；保留"还款入账/信用卡还款"等账户流表达
TRANSFER_KEYWORDS = {
    "转账", "转入", "转出", "提现", "充值", "代付", "代收", "还款入账",
    "银行卡", "零钱", "余额宝", "微信转账", "支付宝转账", "信用卡还款",
    "转入微信", "转出微信", "转入支付宝", "转出支付宝",
    "transfer", "withdraw", "deposit", "topup", "recharge", "repayment",
    "atm", "取款", "存款", "现金存入", "现金取款", "跨行转账", "同行转账",
    "银行转入", "银行转出", "卡转出", "卡转入", "余额转入", "余额转出",
}

# 借贷方向词：含这些词的交易是债权债务往来（借出/借入/欠款），
# 即使与另一账本反向同额（如"借给朋友A" ↔ "朋友还款"），也不得判为转账
LOAN_DIRECTION_WORDS = ("借给", "借款", "借出", "借入", "欠")


def _tokens(s: str) -> set[str]:
    s = re.sub(r"[^\w\u4e00-\u9fff]", " ", s.lower())
    return {t for t in s.split() if t and t not in STOP_TOKENS}


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def _desc_sim(d1: str, d2: str) -> float:
    """描述相似度：Jaccard + 包含度取最大。"""
    t1, t2 = _tokens(d1), _tokens(d2)
    if not t1 or not t2:
        return 0.0
    j = _jaccard(t1, t2)
    cover = max(len(t1 & t2) / len(t1), len(t1 & t2) / len(t2))
    return max(j, cover)


def _has_transfer_keyword(desc: str) -> bool:
    """描述是否包含转账关键词。"""
    dl = desc.lower()
    return any(kw.lower() in dl for kw in TRANSFER_KEYWORDS)


def _date_gap(a: str, b: str) -> int:
    from datetime import date

    da = date.fromisoformat(a)
    db = date.fromisoformat(b)
    return abs((da - db).days)


def _amount_close(t1: dict, t2: dict, tol_ratio: float = 0.01) -> bool:
    """金额相近：原币相同则等值；不同币种则基准币种相差 <= tol_ratio 或 0.02 绝对。"""
    if t1["currency"] == t2["currency"]:
        return abs(t1["amount"] - t2["amount"]) <= 0.02
    if t1["amount_base"] is not None and t2["amount_base"] is not None:
        diff = abs(abs(t1["amount_base"]) - abs(t2["amount_base"]))
        base = max(abs(t1["amount_base"]), abs(t2["amount_base"]), 1e-9)
        return diff <= base * tol_ratio
    return False


def _amount_exact(t1: dict, t2: dict) -> bool:
    """精确金额匹配：原币相同且等值。"""
    if t1["currency"] == t2["currency"]:
        return abs(t1["amount"] - t2["amount"]) <= 0.01
    if t1["amount_base"] is not None and t2["amount_base"] is not None:
        return abs(abs(t1["amount_base"]) - abs(t2["amount_base"])) <= 0.01
    return False


def _is_transfer_pair(a: dict, b: dict, max_day_gap: int, min_sim: float) -> bool:
    """判断一对交易是否为跨账户转账。

    必要条件：跨账本 + 反向 + 金额相近 + 日期相近
    充分条件（满足任一）：
    - 任一方描述含转账关键词
    - 描述相似度 >= min_sim
    - 精确金额匹配且日期差 <= 1 天
    """
    # 借贷往来排除：含"借给/借款/借出/借入/欠"的交易属债权债务，不参与转账判定
    if any(w in a["description"] for w in LOAN_DIRECTION_WORDS) or \
       any(w in b["description"] for w in LOAN_DIRECTION_WORDS):
        return False
    # 跨账本
    if a["ledger_id"] == b["ledger_id"]:
        return False
    # 反向（income ↔ expense）
    if a["kind"] == b["kind"]:
        return False
    # 日期相近
    if _date_gap(a["date"], b["date"]) > max_day_gap:
        return False
    # 金额相近
    if not _amount_close(a, b):
        return False
    # 充分条件
    if _has_transfer_keyword(a["description"]) or _has_transfer_keyword(b["description"]):
        return True
    if _desc_sim(a["description"], b["description"]) >= min_sim:
        return True
    if _amount_exact(a, b) and _date_gap(a["date"], b["date"]) <= 1:
        return True
    return False


def align(db: FinanceDB, max_day_gap: int = 3, min_sim: float = 0.6,
          include_pending: bool = True) -> dict:
    """执行对账。返回 {
        transfers:  [(gid, [tx...]), ...]  跨账户转账组（≥2 条，全部 transfer 状态）
        groups:     [(gid, [tx...]), ...]  跨账本重复组（首条 confirmed，其余 duplicate）
        duplicates: [tx_id...]              同账本内疑似重复
        unmatched:  [tx...]                未匹配的待确认/已确认交易
        stats: {...}
    }
    """
    statuses = ("confirmed", "pending") if include_pending else ("confirmed",)
    txs = db.list_txs()
    txs = [dict(t) for t in txs if t["status"] in statuses]  # Row→dict，写库后同步状态

    matched: set[int] = set()
    transfer_groups: list[list] = []
    dup_groups: list[list] = []

    # ========== Pass 1: 跨账户转账检测（优先） ==========
    # 找反向跨账本匹配对，按日期差升序排列（最近的优先匹配）
    transfer_pairs = []
    for a, b in combinations(txs, 2):
        if a["id"] == b["id"] or a["ledger_id"] == b["ledger_id"]:
            continue
        if _is_transfer_pair(a, b, max_day_gap, min_sim):
            gap = _date_gap(a["date"], b["date"])
            transfer_pairs.append((gap, a, b))
    transfer_pairs.sort(key=lambda x: x[0])  # 日期最近的优先

    for _, a, b in transfer_pairs:
        if a["id"] in matched or b["id"] in matched:
            # 尝试扩展已有组（转账链：bank→wechat→alipay）
            for g in transfer_groups:
                if a["id"] in matched and b["id"] in matched:
                    break
                tx_to_add = b if a["id"] in matched else (a if b["id"] in matched else None)
                if tx_to_add and tx_to_add["id"] not in matched:
                    # 检查是否能扩展组（与组内任一成员构成转账对，且不同账本）
                    for m in g:
                        if m["ledger_id"] == tx_to_add["ledger_id"]:
                            break
                        if _is_transfer_pair(m, tx_to_add, max_day_gap, min_sim):
                            g.append(tx_to_add)
                            matched.add(tx_to_add["id"])
                            break
            continue
        group = [a, b]
        matched.update({a["id"], b["id"]})
        transfer_groups.append(group)

    # 扩展转账组：把未匹配但和组内任一成员构成转账对的并入（第三账户链式转账）
    expanded = True
    while expanded:
        expanded = False
        for tx in txs:
            if tx["id"] in matched:
                continue
            for g in transfer_groups:
                if any(m["ledger_id"] == tx["ledger_id"] for m in g):
                    continue
                for m in g:
                    if _is_transfer_pair(m, tx, max_day_gap, min_sim):
                        g.append(tx)
                        matched.add(tx["id"])
                        expanded = True
                        break
                if tx["id"] in matched:
                    break

    # ========== Pass 2: 跨账本重复检测（同向，需描述相似） ==========
    remaining = [t for t in txs if t["id"] not in matched]
    dup_pairs = []
    for a, b in combinations(remaining, 2):
        if a["id"] == b["id"] or a["ledger_id"] == b["ledger_id"]:
            continue
        if a["kind"] != b["kind"]:  # 同向才算重复
            continue
        if _date_gap(a["date"], b["date"]) > max_day_gap:
            continue
        if not _amount_close(a, b):
            continue
        if _desc_sim(a["description"], b["description"]) < min_sim:
            continue
        dup_pairs.append((a, b))

    for a, b in dup_pairs:
        if a["id"] in matched and b["id"] in matched:
            continue
        group = [a, b]
        matched.update({a["id"], b["id"]})
        dup_groups.append(group)

    # 扩展重复组（同向 + 跨账本 + 日期相近 + 金额相近 + 描述相似）
    expanded = True
    while expanded:
        expanded = False
        for tx in remaining:
            if tx["id"] in matched:
                continue
            for g in dup_groups:
                if any(m["ledger_id"] == tx["ledger_id"] for m in g):
                    continue
                for m in g:
                    if (tx["kind"] == m["kind"]                       # 同向，防"借出↔还款"误并
                            and _date_gap(tx["date"], m["date"]) <= max_day_gap
                            and _amount_close(tx, m)
                            and _desc_sim(tx["description"], m["description"]) >= min_sim):
                        g.append(tx)
                        matched.add(tx["id"])
                        expanded = True
                        break
                if tx["id"] in matched:
                    break

    unmatched = [t for t in txs if t["id"] not in matched]

    # 同账本疑似重复：同账本同账户同日同额描述相似 >= 0.9
    dup_suspects = []
    for a, b in combinations(unmatched + [t for g in dup_groups for t in g], 2):
        if (a["ledger_id"] == b["ledger_id"] and a["account_id"] == b["account_id"]
                and a["date"] == b["date"]
                and abs(a["amount"] - b["amount"]) <= 0.02
                and _desc_sim(a["description"], b["description"]) >= 0.9):
            dup_suspects.append(b)

    # ========== 写库 ==========
    gid = 0
    # 转账组：全部标 transfer
    for g in transfer_groups:
        gid += 1
        g.sort(key=lambda t: t["id"])
        for t in g:
            t["status"] = "transfer"  # 同步内存状态，返回结果即最新
            t["tx_group_id"] = gid
            db.update_tx_status(t["id"], "transfer", tx_group_id=gid)

    # 重复组：首条 confirmed，其余 duplicate
    for g in dup_groups:
        gid += 1
        g.sort(key=lambda t: t["id"])
        keep = g[0]
        keep["status"] = "confirmed"
        keep["tx_group_id"] = gid
        db.update_tx_status(keep["id"], "confirmed", tx_group_id=gid)
        for t in g[1:]:
            t["status"] = "duplicate"
            t["tx_group_id"] = gid
            db.update_tx_status(t["id"], "duplicate", tx_group_id=gid)

    return {
        "transfers": [(i + 1, g) for i, g in enumerate(transfer_groups)],
        "groups": [(i + 1, g) for i, g in enumerate(dup_groups)],
        "duplicates": list(dict.fromkeys(d["id"] for d in dup_suspects)),
        "unmatched": unmatched,
        "stats": {
            "total": len(txs),
            "transfers": len(transfer_groups),
            "transfer_txs": sum(len(g) for g in transfer_groups),
            "matched_in_groups": sum(len(g) for g in dup_groups),
            "groups": len(dup_groups),
            "unmatched": len(unmatched),
            "dup_suspects": len(set(dup_suspects)),
        },
    }
