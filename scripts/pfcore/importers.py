"""多格式导入器：CSV / Excel / PDF / JSON / 图片截图 → 候选交易。

- detect_format(path): 按扩展名与内容嗅探格式
- import_file(db, path, ...): 统一入口，返回 (导入条数, 候选列表)
- CSV/Excel 自动表头别名映射（中文/英文常见列名）
- 图片走 OCR（pfcore.ocr.parse_bill_file）
"""
from __future__ import annotations

import csv
import io
import json
import os

from . import fx, ocr
from .db import FinanceDB

IMG_EXTS = {".png", ".jpg", ".jpeg", ".heic", ".webp", ".bmp", ".tif", ".tiff"}

# 表头别名 → 标准字段
HEADER_MAP = {
    "date": {"date", "日期", "交易时间", "时间", "记账日期", "交易日期", "time", "交易日期时间", "occur_date", "trans_date"},
    "amount": {"amount", "金额", "交易金额", "金额(元)", "金额cny", "金额元", "发生额",
               "收支金额", "数额", "money", "amt", "transaction amount"},
    "description": {"description", "摘要", "描述", "交易摘要", "用途", "说明", "备注", "商品说明", "项目", "desc", "memo", "notes", "note", "narration"},
    "kind": {"kind", "类型", "收支类型", "收/支", "收支", "借贷标志", "交易类型", "direction", "type", "income/expense"},
    "category": {"category", "分类", "类别", "消费类型", "科目"},
    "counterparty": {"counterparty", "对方", "对方户名", "对方账户", "商户", "商户名称", "交易对方", "往来单位", "收付款方", "payee", "counter party", "merchant", "beneficiary", "店名"},
    "country": {"country", "国家", "国家/地区", "地区", "交易国家"},
    "currency": {"currency", "币种", "交易币种", "货币", "原币"},
    "balance": {"balance", "余额", "账户余额"},
}

KIND_HINT = {"收入": "income", "收": "income", "支出": "expense", "支": "expense",
             "income": "income", "expense": "expense", "credit": "income", "debit": "expense",
             "转入": "income", "转出": "expense", "存": "income", "取": "expense"}


def detect_format(path: str) -> str:
    ext = os.path.splitext(path)[1].lower()
    if ext in IMG_EXTS:
        return "image"
    if ext in (".csv", ".txt"):
        # txt 可能是账单文本或带表头的 CSV
        return "csv"
    if ext in (".xlsx", ".xls"):
        return "xlsx"
    if ext == ".pdf":
        return "pdf"
    if ext == ".json":
        return "json"
    raise ValueError(f"不支持的格式: {ext}")


def _norm_header(h: str) -> str:
    return (h.strip().lower().replace(" ", "").replace("_", "").replace("-", "")
            .replace("(", "").replace(")", "").replace("（", "").replace("）", ""))


def _build_mapping(headers: list[str]) -> dict[str, str]:
    """表头 → 标准字段映射。返回 {标准字段: 列索引}。

    首个匹配优先（first-match-wins）：避免"备注"等后置列覆盖"摘要"的 description 映射。
    """
    mapping: dict[str, str] = {}
    for i, h in enumerate(headers):
        key = _norm_header(h)
        for field, aliases in HEADER_MAP.items():
            if key in {_norm_header(a) for a in aliases} and field not in mapping:
                mapping[field] = i
                break
    return mapping


def _parse_number(v) -> float | None:
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip().replace(",", "").replace("¥", "").replace("￥", "").replace("$", "").replace("€", "").replace(" ", "")
    if s.startswith("(") and s.endswith(")"):
        s = "-" + s[1:-1]
    try:
        return float(s)
    except ValueError:
        return None


def _parse_kind(v, amount: float | None) -> str:
    if v is None:
        return "expense" if (amount is not None and amount < 0) else "expense"
    s = str(v).strip().lower()
    if s in KIND_HINT:
        return KIND_HINT[s]
    if amount is not None:
        return "expense" if amount < 0 else "income"
    return "expense"


def _read_text(path: str, encoding: str | None = None) -> str:
    """按 UTF-8（含 BOM）/ GBK 顺序读取文本文件。"""
    raw = open(path, "rb").read()
    for enc in ([encoding] if encoding else ["utf-8-sig", "utf-8", "gbk"]):
        if enc is None:
            continue
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _normalize_amount_row(row: list[str], mapping: dict) -> tuple[float, str, str, str, str, str, str]:
    """从映射后的行提取 (amount, currency, kind, category, counterparty, country, description)。"""
    def get(field: str) -> str:
        i = mapping.get(field)
        return row[i].strip() if i is not None and i < len(row) else ""

    amount = _parse_number(get("amount"))
    if amount is None:
        raise ValueError(f"无法解析金额: {row}")
    currency = get("currency") or "CNY"
    if currency.upper() in ("人民币", "CNY", "RMB"):
        currency = "CNY"
    kind = _parse_kind(get("kind"), amount)
    description = get("description") or get("counterparty") or f"导入 {get('date')}"
    return (amount, currency, kind, get("category"), get("counterparty"),
            get("country"), description)


def import_csv(db: FinanceDB, path: str, ledger_id: int, account_id: int | None,
               status: str = "pending", encoding: str | None = None) -> list[dict]:
    """导入 CSV/TXT。返回候选交易列表。"""
    text = _read_text(path, encoding)
    reader = csv.reader(io.StringIO(text))
    rows = [r for r in reader if any(c.strip() for c in r)]
    if not rows:
        return []
    headers = rows[0]
    mapping = _build_mapping(headers)
    if "date" not in mapping or "amount" not in mapping:
        raise ValueError(
            f"无法识别表头（需包含日期/金额列）。实际表头: {headers}\n"
            f"可识别别名见 pfcore/importers.py HEADER_MAP")
    candidates = []
    for i, row in enumerate(rows[1:], start=2):
        if len(row) < 2 or not any(c.strip() for c in row):
            continue
        try:
            amount, currency, kind, category, counterparty, country, desc = _normalize_amount_row(row, mapping)
        except ValueError:
            continue
        candidates.append({
            "date": row[mapping["date"]].strip(), "amount": amount, "currency": currency,
            "kind": kind, "category": category, "counterparty": counterparty,
            "country": country, "description": desc,
            "source_file": path, "source_row": str(i), "raw_text": ",".join(row),
        })
    return candidates


def import_xlsx(db: FinanceDB, path: str, ledger_id: int, account_id: int | None,
                status: str = "pending") -> list[dict]:
    try:
        import openpyxl  # type: ignore
    except ImportError:
        raise RuntimeError("导入 Excel 需要 openpyxl：pip install openpyxl")
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    ws = wb.active
    rows = [[("" if c is None else c) for c in r] for r in ws.iter_rows(values_only=True)]
    if not rows:
        return []
    headers = [str(h) for h in rows[0]]
    mapping = _build_mapping(headers)
    if "date" not in mapping or "amount" not in mapping:
        raise ValueError(f"无法识别表头（需包含日期/金额列）。实际表头: {headers}")
    candidates = []
    for i, row in enumerate(rows[1:], start=2):
        if not any(str(c).strip() for c in row):
            continue
        try:
            amount, currency, kind, category, counterparty, country, desc = _normalize_amount_row(
                [str(c) for c in row], mapping)
        except ValueError:
            continue
        d = row[mapping["date"]]
        if hasattr(d, "strftime"):
            d = d.strftime("%Y-%m-%d")
        candidates.append({
            "date": str(d).strip(), "amount": amount, "currency": currency,
            "kind": kind, "category": category, "counterparty": counterparty,
            "country": country, "description": desc,
            "source_file": path, "source_row": str(i), "raw_text": ",".join(str(c) for c in row),
        })
    return candidates


def import_pdf(db: FinanceDB, path: str, ledger_id: int, account_id: int | None,
               status: str = "pending") -> list[dict]:
    try:
        import pdfplumber  # type: ignore
    except ImportError:
        raise RuntimeError("导入 PDF 需要 pdfplumber：pip install pdfplumber")
    candidates = []
    with pdfplumber.open(path) as pdf:
        for pno, page in enumerate(pdf.pages, start=1):
            text = page.extract_text() or ""
            for c in ocr.parse_bill_text(text):
                c["source_file"] = path
                c["source_row"] = f"p{pno}"
                candidates.append(c)
    return candidates


def import_image(db: FinanceDB, path: str, ledger_id: int, account_id: int | None,
                 status: str = "pending") -> list[dict]:
    candidates = ocr.parse_bill_file(path)
    for c in candidates:
        c["source_file"] = path
        c["source_row"] = "ocr"
    return candidates


def import_json(db: FinanceDB, path: str, ledger_id: int, account_id: int | None,
                status: str = "pending") -> list[dict]:
    data = json.loads(_read_text(path))
    if not isinstance(data, list):
        raise ValueError("JSON 需为交易数组 [{date, amount, ...}, ...]")
    candidates = []
    for i, it in enumerate(data, start=1):
        amount = _parse_number(it.get("amount"))
        if amount is None:
            continue
        candidates.append({
            "date": str(it.get("date", "")).strip(), "amount": amount,
            "currency": str(it.get("currency", "CNY")).strip(),
            "kind": _parse_kind(it.get("kind"), amount),
            "category": str(it.get("category", "")).strip(),
            "counterparty": str(it.get("counterparty", "")).strip(),
            "country": str(it.get("country", "")).strip(),
            "description": str(it.get("description", "")).strip(),
            "source_file": path, "source_row": str(i),
            "raw_text": json.dumps(it, ensure_ascii=False),
        })
    return candidates


def import_file(db: FinanceDB, path: str, ledger_id: int, account_id: int | None,
                status: str = "pending", encoding: str | None = None,
                kind_override: str | None = None,
                country_override: str | None = None) -> list[dict]:
    """统一导入入口。候选交易统一写入库（pending 状态），返回列表。

    - kind_override: 全部强制 income/expense（适用于整文件只有一种收支）
    - country_override: 跨境导入时给整文件打国家标签
    """
    fmt = detect_format(path)
    if fmt == "csv":
        candidates = import_csv(db, path, ledger_id, account_id, status, encoding)
    elif fmt == "xlsx":
        candidates = import_xlsx(db, path, ledger_id, account_id, status)
    elif fmt == "pdf":
        candidates = import_pdf(db, path, ledger_id, account_id, status)
    elif fmt == "image":
        candidates = import_image(db, path, ledger_id, account_id, status)
    elif fmt == "json":
        candidates = import_json(db, path, ledger_id, account_id, status)
    else:
        raise ValueError(f"不支持的格式: {fmt}")

    inserted = 0
    for c in candidates:
        if kind_override:
            c["kind"] = kind_override
        if country_override:
            c["country"] = country_override
        # 日期规范化 YYYY-MM-DD
        d = ocr.parse_date(c["date"]) if c["date"] else None
        c["date"] = d or c["date"]
        if not d:
            continue  # 无有效日期的候选丢弃并提示
        rate, src = fx.rate_for(db, c["currency"], c["date"])
        sign = 1 if c["kind"] == "income" else -1
        db.add_tx(
            date_=c["date"], description=c["description"], amount=abs(c["amount"]),
            currency=c["currency"], kind=c["kind"],
            amount_base=round(sign * abs(c["amount"]) * rate, 2),
            fx_rate=rate, ledger_id=ledger_id, account_id=account_id,
            category=c.get("category", ""), counterparty=c.get("counterparty", ""),
            country=c.get("country", ""), status=status,
            source_file=c.get("source_file", ""), source_row=c.get("source_row", ""),
            raw_text=c.get("raw_text", ""),
        )
        inserted += 1
    return candidates
