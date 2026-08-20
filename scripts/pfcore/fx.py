"""汇率模块：多币种归一基准币种。

- 内置默认汇率（EUR 基准，来自 ECB 参考价，供离线兜底）
- pf fx update 从 frankfurter.app（免费、无 key、ECB 数据）抓取当日汇率并缓存
- 汇率语义统一为：1 quote_currency = rate base_currency
"""
from __future__ import annotations

import json
import urllib.request
from datetime import date

from .db import FinanceDB

# EUR 基准默认汇率（1 EUR = X），ECB 参考价，离线兜底用
DEFAULT_EUR_RATES = {
    "EUR": 1.0, "USD": 1.085, "CNY": 7.80, "HKD": 8.49, "JPY": 162.0,
    "GBP": 0.855, "CHF": 0.955, "AUD": 1.65, "CAD": 1.49, "SGD": 1.455,
    "NZD": 1.795, "KRW": 1480.0, "INR": 90.5, "AED": 3.985, "SAR": 4.07,
    "THB": 38.5, "MYR": 5.12, "IDR": 17400.0, "PHP": 62.0, "VND": 27000.0,
    "RUB": 95.0, "TRY": 35.0, "PLN": 4.32, "CZK": 24.8, "SEK": 11.4,
    "NOK": 11.6, "DKK": 7.46, "MXN": 18.4, "BRL": 5.5, "ZAR": 19.8,
    "UZS": 13700.0, "PKR": 305.0, "IRR": 45500.0, "KGS": 94.0, "KZT": 500.0,
}

_FRANKFURTER = "https://api.frankfurter.app"


def _eur_to_base(base: str) -> float:
    """1 EUR = X base。"""
    return DEFAULT_EUR_RATES.get(base, 1.0)


def default_rate(base: str, quote: str) -> float:
    """内置兜底：1 quote = rate base。"""
    if base == quote:
        return 1.0
    return _eur_to_base(base) / _eur_to_base(quote)


def fetch_rates(base: str, quotes: list[str], date_: str | None = None) -> dict[str, float]:
    """从 frankfurter.app 抓取当日汇率（返回 1 quote = X base）。

    frankfurter 以 EUR 为基准：GET /{date}?base=EUR&symbols=...
    再换算到目标 base。失败抛异常由调用方兜底。
    """
    symbols = ",".join(quotes)
    url = f"{_FRANKFURTER}/{date_ or 'latest'}?base=EUR&symbols={symbols}"
    with urllib.request.urlopen(url, timeout=15) as resp:
        data = json.loads(resp.read().decode())
    eur_rates: dict[str, float] = data["rates"]
    eur_rates["EUR"] = 1.0
    base_rate = eur_rates.get(base)
    if not base_rate:
        raise ValueError(f"frankfurter 不支持基准币种 {base}")
    return {q: eur_rates.get(q, 1.0) / base_rate for q in quotes}


def update_fx(db: FinanceDB, date_: str | None = None, quotes: list[str] | None = None,
              silent: bool = False) -> dict[str, float]:
    """更新并缓存汇率。返回 {quote: rate}。

    整批抓取失败时按块重试：frankfurter 只覆盖 ECB 参考货币，
    小众币种（UZS/IRR/PKR 等）会导致整批 400，分块后主流币种仍取实时值。
    """
    base = db.base_currency
    if not quotes:
        quotes = sorted(DEFAULT_EUR_RATES.keys())
    rates: dict[str, float] = {}
    source = "frankfurter.app"
    try:
        rates = fetch_rates(base, quotes, date_)
    except Exception:
        source = "frankfurter.app+fallback"
        chunk = 8
        for i in range(0, len(quotes), chunk):
            part = quotes[i:i + chunk]
            try:
                rates.update(fetch_rates(base, part, date_))
            except Exception:
                for q in part:
                    rates[q] = default_rate(base, q)
    for q, r in rates.items():
        db.save_fx(base, q, r, date_ or "", source)
    if not silent:
        print(f"汇率已更新: 基准 {base}, {len(rates)} 个币种, 来源 {source}")
        if source != "frankfurter.app":
            print("  提示: 部分币种使用了内置默认汇率（frankfurter/ECB 不覆盖），可接受或手动校准")
    return rates


def rate_for(db: FinanceDB, quote: str, date_: str | None = None) -> tuple[float, str]:
    """取 1 quote = X base 的汇率：优先历史缓存，其次尝试实时抓取，最后内置默认。"""
    base = db.base_currency
    if base == quote:
        return 1.0, "identity"
    row = db.get_fx(base, quote, date_)
    if row:
        return row["rate"], row["source"]
    try:
        rates = fetch_rates(base, [quote], date_)
        db.save_fx(base, quote, rates[quote], date_ or "", "frankfurter.app")
        return rates[quote], "frankfurter.app"
    except Exception:
        r = default_rate(base, quote)
        db.save_fx(base, quote, r, "", "builtin-fallback")
        return r, "builtin-fallback"
