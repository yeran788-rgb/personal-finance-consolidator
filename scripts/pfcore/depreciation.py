"""固定资产折旧：直线法（默认）+ 双倍余额递减法（备选）。

- straight_line: 月折旧 = (原值 - 残值) / (年限 * 12)，残值 = 原值 * 残值率
- 累计折旧按购入日起算至指定快照日，超过使用年限后净值 = 残值
"""
from __future__ import annotations

from datetime import date


def monthly_depreciation(cost: float, useful_life_years: float, residual_rate: float,
                         method: str = "straight_line") -> float:
    if cost <= 0 or useful_life_years <= 0:
        return 0.0
    residual = cost * residual_rate
    months = max(1, round(useful_life_years * 12))
    if method == "double_declining":
        # 双倍余额递减：首月折旧 = 2 * cost / months；后续按净值递减。
        # 这里仅给出首月简化公式，报表用累计法另行处理。
        return round(2 * cost / months, 2)
    return round((cost - residual) / months, 2)


def elapsed_months(purchase_date: str, snapshot_date: str) -> int:
    p = date.fromisoformat(purchase_date)
    s = date.fromisoformat(snapshot_date)
    if s <= p:
        return 0
    months = (s.year - p.year) * 12 + (s.month - p.month)
    if s.day < p.day:
        months -= 1
    return max(0, months)


def depreciation_schedule(asset: dict, snapshot_date: str) -> dict:
    """单资产折旧计算。返回累计折旧、净值、月折旧等。"""
    cost = asset["amount_base"] or asset["purchase_amount"]
    if asset["status"] == "disposed" and asset["dispose_date"]:
        snapshot_date = min(snapshot_date, asset["dispose_date"])
    months = elapsed_months(asset["purchase_date"], snapshot_date)
    life_months = max(1, round(asset["useful_life_years"] * 12))
    residual = cost * asset["residual_rate"]
    if asset["method"] == "double_declining":
        # 累计法：d = cost * 2/life；每期净值递减；不低于残值；后期转直线（简化：不转直线）
        acc = 0.0
        remaining = cost
        for _ in range(min(months, life_months * 3)):
            dep = min(remaining * 2 / life_months, remaining - residual)
            if dep <= 0:
                break
            acc += dep
            remaining -= dep
        accumulated = min(acc, cost - residual)
    else:
        dep_per_month = (cost - residual) / life_months
        accumulated = min(months * dep_per_month, cost - residual)
    accumulated = round(accumulated, 2)
    net = round(cost - accumulated, 2)
    return {
        **asset,
        "cost": round(cost, 2),
        "residual": round(residual, 2),
        "monthly": monthly_depreciation(cost, asset["useful_life_years"],
                                        asset["residual_rate"], asset["method"]),
        "elapsed_months": months,
        "accumulated": accumulated,
        "net_value": net,
        "depreciation_rate": round(accumulated / cost * 100, 1) if cost else 0.0,
    }


def all_depreciations(assets: list[dict], snapshot_date: str) -> list[dict]:
    return [depreciation_schedule(a, snapshot_date) for a in assets]
