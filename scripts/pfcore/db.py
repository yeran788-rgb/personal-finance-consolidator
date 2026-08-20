"""多账本归一核心数据层：SQLite schema + CRUD。

数据模型（所有金额原币保存 + 归一基准币种 amount_base）：
- ledgers      账本（来源，如"招行信用卡"、"支付宝"、"现金"）
- accounts     账户（挂账本下，现金/银行/信用卡/钱包/投资）
- transactions 交易（收支/转账，status: confirmed/pending/duplicate）
- assets       固定资产（直线法折旧）
- debts        往来债权债务（receivable 应收 / payable 应付）
- fx_rates     汇率缓存（1 quote_currency = rate base_currency）
- settings     设置（base_currency 基准币种等）
"""
from __future__ import annotations

import os
import sqlite3
from datetime import date, datetime

SCHEMA = """
CREATE TABLE IF NOT EXISTS ledgers (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT NOT NULL UNIQUE,
    type        TEXT NOT NULL DEFAULT 'personal',   -- personal / business
    currency    TEXT NOT NULL DEFAULT 'CNY',        -- 账本主要币种
    note        TEXT DEFAULT '',
    created_at  TEXT DEFAULT (datetime('now','localtime'))
);

CREATE TABLE IF NOT EXISTS accounts (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    ledger_id           INTEGER NOT NULL REFERENCES ledgers(id),
    name                TEXT NOT NULL,
    type                TEXT NOT NULL DEFAULT 'bank',  -- cash/bank/credit/wallet/investment
    currency            TEXT NOT NULL DEFAULT 'CNY',
    opening_balance     REAL DEFAULT 0,               -- 期初余额（原币）
    note                TEXT DEFAULT '',
    UNIQUE(ledger_id, name)
);

CREATE TABLE IF NOT EXISTS transactions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ledger_id   INTEGER REFERENCES ledgers(id),
    account_id  INTEGER REFERENCES accounts(id),
    date        TEXT NOT NULL,                -- YYYY-MM-DD
    description TEXT NOT NULL,
    amount      REAL NOT NULL,                -- 原币金额（正数；kind 决定方向）
    currency    TEXT NOT NULL DEFAULT 'CNY',
    kind        TEXT NOT NULL DEFAULT 'expense',  -- income / expense / transfer
    amount_base REAL,                         -- 归一基准币种金额（带符号，收入正/支出负）
    fx_rate     REAL,                         -- 1 currency = fx_rate base_currency
    category    TEXT DEFAULT '',
    counterparty TEXT DEFAULT '',             -- 对方/商户/往来方
    country     TEXT DEFAULT '',              -- 跨境交易国家
    status      TEXT NOT NULL DEFAULT 'pending',  -- confirmed / pending / duplicate
    tx_group_id INTEGER,                      -- 对账组（多账本同笔交易合并）
    source_file TEXT DEFAULT '',
    source_row  TEXT DEFAULT '',
    raw_text    TEXT DEFAULT '',              -- OCR/导入原文，供复核
    created_at  TEXT DEFAULT (datetime('now','localtime'))
);
CREATE INDEX IF NOT EXISTS idx_tx_date   ON transactions(date);
CREATE INDEX IF NOT EXISTS idx_tx_amount ON transactions(amount);
CREATE INDEX IF NOT EXISTS idx_tx_desc   ON transactions(description);
CREATE INDEX IF NOT EXISTS idx_tx_group  ON transactions(tx_group_id);

CREATE TABLE IF NOT EXISTS assets (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    name             TEXT NOT NULL,
    category         TEXT DEFAULT '',        -- 如 electronics / furniture / vehicle / property
    purchase_date    TEXT NOT NULL,
    purchase_amount  REAL NOT NULL,          -- 原币
    currency         TEXT NOT NULL DEFAULT 'CNY',
    amount_base      REAL,                   -- 归一基准币种原值
    useful_life_years REAL NOT NULL DEFAULT 3,
    residual_rate    REAL NOT NULL DEFAULT 0.05,  -- 残值率
    method           TEXT NOT NULL DEFAULT 'straight_line',
    status           TEXT NOT NULL DEFAULT 'in_use',  -- in_use / disposed
    dispose_date     TEXT DEFAULT '',
    note             TEXT DEFAULT ''
);

CREATE TABLE IF NOT EXISTS debts (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    kind           TEXT NOT NULL,            -- receivable 应收(借出) / payable 应付(欠款)
    counterparty   TEXT NOT NULL,
    description    TEXT DEFAULT '',
    amount         REAL NOT NULL,            -- 原币
    currency       TEXT NOT NULL DEFAULT 'CNY',
    amount_base    REAL,                     -- 归一基准币种
    start_date     TEXT NOT NULL,
    due_date       TEXT DEFAULT '',
    status         TEXT NOT NULL DEFAULT 'open',  -- open / partial / settled
    settled_amount REAL DEFAULT 0,           -- 已结算金额（原币）
    note           TEXT DEFAULT ''
);

CREATE TABLE IF NOT EXISTS fx_rates (
    base_currency   TEXT NOT NULL,
    quote_currency  TEXT NOT NULL,
    rate            REAL NOT NULL,           -- 1 quote_currency = rate base_currency
    date            TEXT NOT NULL,           -- YYYY-MM-DD（date='' 表示默认兜底汇率）
    source          TEXT DEFAULT '',
    PRIMARY KEY (base_currency, quote_currency, date)
);

CREATE TABLE IF NOT EXISTS budgets (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    scope       TEXT NOT NULL DEFAULT 'overall',  -- overall / category / account / ledger
    target      TEXT DEFAULT '',                  -- scope 目标名（overall 时留空）
    period      TEXT NOT NULL DEFAULT 'monthly',  -- monthly / yearly
    amount      REAL NOT NULL,                    -- 预算额度（基准币种）
    note        TEXT DEFAULT '',
    created_at  TEXT DEFAULT (datetime('now','localtime'))
);

CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


def default_data_dir() -> str:
    """数据目录优先级：环境变量 PF_DIR > 用户级 ~/.finance。"""
    env = os.environ.get("PF_DIR")
    if env:
        return os.path.abspath(os.path.expanduser(env))
    return os.path.join(os.path.expanduser("~"), ".finance")


class FinanceDB:
    def __init__(self, data_dir: str | None = None):
        self.data_dir = data_dir or default_data_dir()
        os.makedirs(self.data_dir, exist_ok=True)
        self.path = os.path.join(self.data_dir, "ledger.db")
        self.conn = sqlite3.connect(self.path)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    def close(self):
        self.conn.close()

    # ---------- settings ----------
    def get_setting(self, key: str, default: str | None = None) -> str | None:
        row = self.conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default

    def set_setting(self, key: str, value: str):
        self.conn.execute(
            "INSERT INTO settings(key,value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )
        self.conn.commit()

    @property
    def base_currency(self) -> str:
        return self.get_setting("base_currency", "CNY")

    # ---------- ledgers ----------
    def add_ledger(self, name: str, type_: str = "personal", currency: str = "CNY", note: str = "") -> int:
        cur = self.conn.execute(
            "INSERT INTO ledgers(name,type,currency,note) VALUES(?,?,?,?)",
            (name, type_, currency, note),
        )
        self.conn.commit()
        return cur.lastrowid

    def list_ledgers(self):
        return self.conn.execute(
            "SELECT l.*, (SELECT COUNT(*) FROM transactions t WHERE t.ledger_id=l.id) AS tx_count "
            "FROM ledgers l ORDER BY l.id"
        ).fetchall()

    def get_ledger(self, name_or_id) -> sqlite3.Row | None:
        if str(name_or_id).isdigit():
            return self.conn.execute("SELECT * FROM ledgers WHERE id=?", (int(name_or_id),)).fetchone()
        return self.conn.execute("SELECT * FROM ledgers WHERE name=?", (name_or_id,)).fetchone()

    def ensure_ledger(self, name: str, currency: str = "CNY") -> int:
        row = self.get_ledger(name)
        if row:
            return row["id"]
        return self.add_ledger(name, currency=currency)

    # ---------- accounts ----------
    def add_account(self, ledger_id: int, name: str, type_: str = "bank",
                    currency: str = "CNY", opening_balance: float = 0.0, note: str = "") -> int:
        cur = self.conn.execute(
            "INSERT INTO accounts(ledger_id,name,type,currency,opening_balance,note) "
            "VALUES(?,?,?,?,?,?)",
            (ledger_id, name, type_, currency, opening_balance, note),
        )
        self.conn.commit()
        return cur.lastrowid

    def list_accounts(self, ledger_id: int | None = None):
        if ledger_id is not None:
            return self.conn.execute(
                "SELECT a.*, l.name AS ledger_name FROM accounts a JOIN ledgers l ON l.id=a.ledger_id "
                "WHERE a.ledger_id=? ORDER BY a.id", (ledger_id,)).fetchall()
        return self.conn.execute(
            "SELECT a.*, l.name AS ledger_name FROM accounts a JOIN ledgers l ON l.id=a.ledger_id "
            "ORDER BY a.id").fetchall()

    def get_account(self, ledger_id: int, name: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM accounts WHERE ledger_id=? AND name=?", (ledger_id, name)).fetchone()

    def ensure_account(self, ledger_id: int, name: str, type_: str = "bank",
                       currency: str = "CNY") -> int:
        row = self.get_account(ledger_id, name)
        if row:
            return row["id"]
        return self.add_account(ledger_id, name, type_=type_, currency=currency)

    # ---------- transactions ----------
    def add_tx(self, date_: str, description: str, amount: float, currency: str,
               kind: str, amount_base: float, fx_rate: float | None,
               ledger_id: int | None = None, account_id: int | None = None,
               category: str = "", counterparty: str = "", country: str = "",
               status: str = "confirmed", source_file: str = "", source_row: str = "",
               raw_text: str = "") -> int:
        cur = self.conn.execute(
            "INSERT INTO transactions(ledger_id,account_id,date,description,amount,currency,kind,"
            "amount_base,fx_rate,category,counterparty,country,status,source_file,source_row,raw_text) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (ledger_id, account_id, date_, description, amount, currency, kind,
             amount_base, fx_rate, category, counterparty, country, status,
             source_file, source_row, raw_text),
        )
        self.conn.commit()
        return cur.lastrowid

    def update_tx_status(self, tx_id: int, status: str, tx_group_id: int | None = None):
        if tx_group_id is not None:
            self.conn.execute("UPDATE transactions SET status=?, tx_group_id=? WHERE id=?",
                              (status, tx_group_id, tx_id))
        else:
            self.conn.execute("UPDATE transactions SET status=? WHERE id=?", (status, tx_id))
        self.conn.commit()

    def list_txs(self, ledger_id: int | None = None, status: str | None = None,
                 date_from: str | None = None, date_to: str | None = None):
        sql = ("SELECT t.*, l.name AS ledger_name, a.name AS account_name "
               "FROM transactions t "
               "LEFT JOIN ledgers l ON l.id=t.ledger_id "
               "LEFT JOIN accounts a ON a.id=t.account_id WHERE 1=1")
        args = []
        if ledger_id is not None:
            sql += " AND t.ledger_id=?"
            args.append(ledger_id)
        if status:
            sql += " AND t.status=?"
            args.append(status)
        if date_from:
            sql += " AND t.date>=?"
            args.append(date_from)
        if date_to:
            sql += " AND t.date<=?"
            args.append(date_to)
        sql += " ORDER BY t.date, t.id"
        return self.conn.execute(sql, args).fetchall()

    # ---------- assets ----------
    def add_asset(self, name: str, purchase_date: str, purchase_amount: float,
                  currency: str, amount_base: float, useful_life_years: float = 3,
                  residual_rate: float = 0.05, category: str = "", note: str = "") -> int:
        cur = self.conn.execute(
            "INSERT INTO assets(name,category,purchase_date,purchase_amount,currency,amount_base,"
            "useful_life_years,residual_rate,note) VALUES(?,?,?,?,?,?,?,?,?)",
            (name, category, purchase_date, purchase_amount, currency, amount_base,
             useful_life_years, residual_rate, note),
        )
        self.conn.commit()
        return cur.lastrowid

    def list_assets(self):
        return self.conn.execute(
            "SELECT * FROM assets ORDER BY purchase_date DESC").fetchall()

    # ---------- debts ----------
    def add_debt(self, kind: str, counterparty: str, amount: float, currency: str,
                 amount_base: float, start_date: str, due_date: str = "",
                 description: str = "", note: str = "") -> int:
        cur = self.conn.execute(
            "INSERT INTO debts(kind,counterparty,description,amount,currency,amount_base,"
            "start_date,due_date,note) VALUES(?,?,?,?,?,?,?,?,?)",
            (kind, counterparty, description, amount, currency, amount_base,
             start_date, due_date, note),
        )
        self.conn.commit()
        return cur.lastrowid

    def list_debts(self, status: str | None = None):
        sql = "SELECT * FROM debts"
        args = []
        if status:
            sql += " WHERE status=?"
            args.append(status)
        sql += " ORDER BY start_date"
        return self.conn.execute(sql, args).fetchall()

    # ---------- budgets ----------
    def add_budget(self, scope: str, target: str, period: str, amount: float,
                   note: str = "") -> int:
        cur = self.conn.execute(
            "INSERT INTO budgets(scope,target,period,amount,note) VALUES(?,?,?,?,?)",
            (scope, target, period, amount, note),
        )
        self.conn.commit()
        return cur.lastrowid

    def list_budgets(self) -> list:
        return self.conn.execute("SELECT * FROM budgets ORDER BY id").fetchall()

    def get_budget(self, budget_id: int) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM budgets WHERE id=?", (budget_id,)).fetchone()

    def update_budget(self, budget_id: int, scope: str | None = None,
                      target: str | None = None, period: str | None = None,
                      amount: float | None = None, note: str | None = None):
        sets, args = [], []
        if scope is not None:
            sets.append("scope=?"); args.append(scope)
        if target is not None:
            sets.append("target=?"); args.append(target)
        if period is not None:
            sets.append("period=?"); args.append(period)
        if amount is not None:
            sets.append("amount=?"); args.append(amount)
        if note is not None:
            sets.append("note=?"); args.append(note)
        if sets:
            args.append(budget_id)
            self.conn.execute(f"UPDATE budgets SET {', '.join(sets)} WHERE id=?", args)
            self.conn.commit()

    def del_budget(self, budget_id: int) -> bool:
        cur = self.conn.execute("DELETE FROM budgets WHERE id=?", (budget_id,))
        self.conn.commit()
        return cur.rowcount > 0

    # ---------- fx ----------
    def save_fx(self, base: str, quote: str, rate: float, date_: str = "", source: str = ""):
        self.conn.execute(
            "INSERT INTO fx_rates(base_currency,quote_currency,rate,date,source) VALUES(?,?,?,?,?) "
            "ON CONFLICT(base_currency,quote_currency,date) "
            "DO UPDATE SET rate=excluded.rate, source=excluded.source",
            (base, quote, rate, date_, source),
        )
        self.conn.commit()

    def get_fx(self, base: str, quote: str, date_: str | None = None) -> sqlite3.Row | None:
        """按日期取汇率：优先 <=date 的最新一条，其次 date='' 兜底。"""
        if date_:
            row = self.conn.execute(
                "SELECT * FROM fx_rates WHERE base_currency=? AND quote_currency=? AND date<>'' "
                "AND date<=? ORDER BY date DESC LIMIT 1", (base, quote, date_)).fetchone()
            if row:
                return row
        return self.conn.execute(
            "SELECT * FROM fx_rates WHERE base_currency=? AND quote_currency=? AND date=''",
            (base, quote)).fetchone()

    # ---------- helpers ----------
    def tx_counts_by_status(self) -> dict:
        rows = self.conn.execute(
            "SELECT status, COUNT(*) AS n FROM transactions GROUP BY status").fetchall()
        return {r["status"]: r["n"] for r in rows}

    def income_expense(self, date_from: str | None = None, date_to: str | None = None):
        """按基准币种汇总收入/支出（不含 transfer、duplicate、pending）。"""
        sql = ("SELECT kind, SUM(amount_base) AS total, COUNT(*) AS n "
               "FROM transactions WHERE status='confirmed' AND kind IN ('income','expense')")
        args = []
        if date_from:
            sql += " AND date>=?"
            args.append(date_from)
        if date_to:
            sql += " AND date<=?"
            args.append(date_to)
        sql += " GROUP BY kind"
        return self.conn.execute(sql, args).fetchall()

    def account_balances(self) -> list:
        """各账户基准币种余额 = 期初 + 交易求和。

        包含 confirmed / pending / transfer 三种状态：
        - confirmed/pending: 正常收支
        - transfer: 跨账户转账——钱确实在账户间流动了，需计入余额
          （income 侧余额增加，expense 侧余额减少，总额净零）
        duplicate 状态排除（重复交易不计入）。
        """
        return self.conn.execute(
            """
            SELECT a.id, a.name, a.type, a.currency AS acct_currency, a.ledger_id,
                   l.name AS ledger_name,
                   a.opening_balance AS opening,
                   COALESCE(SUM(CASE
                       WHEN t.kind IN ('income','expense') THEN t.amount_base
                       ELSE 0 END), 0) AS tx_delta
            FROM accounts a
            JOIN ledgers l ON l.id=a.ledger_id
            LEFT JOIN transactions t ON t.account_id=a.id
                AND t.status IN ('confirmed','pending','transfer')
            GROUP BY a.id
            ORDER BY a.id
            """,
        ).fetchall()


def today() -> str:
    return date.today().isoformat()
