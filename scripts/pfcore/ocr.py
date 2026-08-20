"""OCR 与账单文本解析：图片/截图 → 文本 → 候选交易。

- recognize(path): 用 macOS Vision framework（经 ocrmac 库）识别，支持中英文。
  ocrmac 为可选依赖；不可用时自动回退 tesseract（若有）或抛提示。
- parse_bill_text(text): 启发式规则解析账单文本 → 候选交易列表
  [{date, amount, currency, description, raw_line}, ...]
- parse_bill_file(path): 组合入口，返回候选交易。
"""
from __future__ import annotations

import re
from datetime import date, timedelta

# ---------- 文本识别 ----------

def _try_ocrmac(path: str) -> str | None:
    try:
        from ocrmac import ocrmac  # type: ignore
    except ImportError:
        return None
    try:
        res = ocrmac.OCR(path, language_preference=["zh-Hans", "en-US"]).recognize()
        return "\n".join(t[0] for t in res)
    except Exception:
        return None


def _try_tesseract(path: str) -> str | None:
    import shutil
    import subprocess

    if not shutil.which("tesseract"):
        return None
    try:
        out = subprocess.run(
            ["tesseract", path, "stdout", "-l", "chi_sim+eng"],
            capture_output=True, text=True, timeout=120,
        )
        if out.returncode == 0:
            return out.stdout
    except Exception:
        pass
    return None


def recognize(path: str) -> str:
    """识别图片/截图文本。优先 macOS Vision（ocrmac），回退 tesseract。"""
    text = _try_ocrmac(path)
    if text is None:
        text = _try_tesseract(path)
    if text is None:
        raise RuntimeError(
            "未找到 OCR 引擎：请先安装 ocrmac（macOS Vision，推荐）或 tesseract。\n"
            "  pip install ocrmac\n"
            "  或 brew install tesseract tesseract-lang"
        )
    return text.strip()


# ---------- 文本规则解析 ----------

_DATE_PATTERNS = [
    re.compile(r"(20\d{2})[年./-](\d{1,2})[月./-](\d{1,2})日?"),
    re.compile(r"(\d{1,2})/(\d{1,2})/(20\d{2})"),          # MM/DD/YYYY
    re.compile(r"(\d{1,2})[./-](\d{1,2})[./-](20\d{2})"),   # DD/MM/YYYY
]

_CURRENCIES = {
    "¥": "CNY", "￥": "CNY", "$": "USD", "€": "EUR", "£": "GBP",
    "HK$": "HKD", "HK＄": "HKD", "S$": "SGD", "A$": "AUD", "C$": "CAD",
    "JP¥": "JPY", "CHF": "CHF", "₩": "KRW", "₹": "INR", "R$": "BRL",
    "AED": "AED", "SAR": "SAR", "THB": "THB", "MYR": "MYR", "RUB": "RUB",
    "TRY": "TRY", "PLN": "PLN", "SEK": "SEK", "NOK": "NOK", "DKK": "DKK",
    "MXN": "MXN", "ZAR": "ZAR", "PHP": "PHP", "VND": "VND", "IDR": "IDR",
    "CNY": "CNY", "USD": "USD", "EUR": "EUR", "GBP": "GBP", "HKD": "HKD",
    "JPY": "JPY", "SGD": "SGD", "AUD": "AUD", "CAD": "CAD", "KRW": "KRW",
    "INR": "INR", "NZD": "NZD", "UZS": "UZS", "PKR": "PKR", "KGS": "KGS",
    "KZT": "KZT", "IRR": "IRR",
}

# 金额：可选符号/币种 + 千分位数字 + 两位小数
_AMOUNT_RE = re.compile(
    r"(?P<cur>(?:HK|JP|S|A|C|R|AU)?[¥￥$€£₩₹]|"
    r"[A-Z]{3})?\s*(?P<sign>[-−+＋])?\s*"
    r"(?P<num>\d{1,3}(?:,\d{3})+(?:\.\d{1,2})?|\d+(?:\.\d{1,2})?)"
)

_STOP_WORDS = {
    "金额", "日期", "时间", "date", "time", "交易", "流水", "单号", "订单号",
    "amount", "payment", "change", "cash",
}

# 强汇总词：命中即视为汇总行，跳过（避免与具体交易行重复计入）
_SUMMARY_WORDS = {
    "合计", "总计", "小计", "余额", "本期合计", "还款额", "应还", "实收", "应收合计",
    "total", "subtotal", "balance", "grand total",
}


def parse_amount(text: str) -> tuple[float, str, int] | None:
    """解析金额 → (数值, 币种, 原文结束位置)。返回 None 表示非金额行。"""
    m = _AMOUNT_RE.search(text)
    if not m:
        return None
    num = float(m.group("num").replace(",", ""))
    sign = m.group("sign")
    if sign in ("-", "−"):
        num = -num
    # 排除年份误判：4 位整数且在合理年份区间
    if m.group("num").isdigit() and 1900 <= abs(num) <= 2100:
        return None
    cur = m.group("cur") or ""
    cur = _CURRENCIES.get(cur, cur)
    return num, cur, m.end()


def parse_date(text: str) -> str | None:
    """解析日期 → YYYY-MM-DD。无年份时回退当年/上年。"""
    for pat in _DATE_PATTERNS:
        m = pat.search(text)
        if not m:
            continue
        g = m.groups()
        if pat.pattern.startswith(r"(\d{1,2})/(\d{1,2})"):
            y, mo, d = g[2], g[0], g[1]      # MM/DD/YYYY
        elif pat.pattern.startswith(r"(\d{1,2})[./-]"):
            d, mo, y = g[0], g[1], g[2]      # DD/MM/YYYY
        else:
            y, mo, d = g
        return f"{y}-{int(mo):02d}-{int(d):02d}"
    return None


def _clean(text: str) -> str:
    text = text.replace("|", " ").replace("—", " ").replace("-", " ")
    return re.sub(r"\s+", " ", text).strip()


def parse_bill_text(text: str) -> list[dict]:
    """账单文本 → 候选交易列表（启发式，未命中规则的行跳过）。

    返回 [{date, amount, currency, description, raw_line}]
    """
    candidates: list[dict] = []
    current_date: str | None = None
    last_desc = ""
    for raw in text.splitlines():
        line = _clean(raw)
        if not line:
            continue
        lowered = line.lower()
        # 日期行：更新上下文日期，不作为描述也不作为金额
        d = parse_date(line)
        if d:
            current_date = d
            continue
        # 汇总行（合计/余额等）直接跳过
        if any(w in line or w in lowered for w in _SUMMARY_WORDS):
            continue
        # 找金额
        amt = parse_amount(line)
        if not amt:
            # 无金额且非纯停止词 → 记为潜在描述，供下一行金额使用
            if not any(w in line or w in lowered for w in _STOP_WORDS):
                last_desc = line
            continue
        amount, currency, _ = amt
        # 跳过仅含停止词的模糊行（如只有"金额"二字）
        if any(w in line or w in lowered for w in _STOP_WORDS) and len(line) <= 12:
            continue
        # 描述 = 去掉金额和日期后的剩余文本；为空则回填上一行描述
        desc = _AMOUNT_RE.sub(" ", line)
        desc = re.sub(
            r"(20\d{2})[年./-](\d{1,2})[月./-](\d{1,2})日?|\d{1,2}/\d{1,2}/(20\d{2})|\d{1,2}[./-]\d{1,2}[./-](20\d{2})",
            " ", desc)
        desc = _clean(desc)
        desc = desc.rstrip("元人民币").strip()
        if not desc:
            desc = last_desc or "（未识别描述，请人工补充）"
        else:
            last_desc = desc
        candidates.append({
            "date": current_date or date.today().isoformat(),
            "amount": amount,
            "currency": currency or "CNY",
            "description": desc,
            "raw_line": raw,
        })
    return candidates


def parse_bill_file(path: str) -> list[dict]:
    """图片/截图 → OCR → 候选交易。"""
    text = recognize(path)
    return parse_bill_text(text)
