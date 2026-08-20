# Personal Finance Consolidator（个人资产收支多账本归一解析）

将零散的个人账单归一到单一 SQLite 账本：多账本（银行/支付宝/微信/信用卡/现金）、多币种自动换算、跨境收支打国家标签、固定资产直线法折旧、往来债权债务（应收/应付）跟踪、图片截图 OCR 识别，自动对账去重并生成资产快照。

> 既可作为 **AI Agent Skill**（WorkBuddy / Claude 等支持 SKILL.md 的 Agent）使用，也可作为 **纯命令行工具** 独立运行。

## 功能特性

- 📚 **多账本归一**：银行 / 支付宝 / 微信 / 信用卡 / 现金等任意账本合并进单一 SQLite
- 💱 **多币种**：USD/EUR/THB 等外币自动按当日汇率（frankfurter.app，离线兜底内置汇率）换算基准币种
- 🌍 **跨境收支**：交易打国家标签，快照输出跨境收支统计
- 🏦 **固定资产折旧**：直线法 + 残值率，整月计提（当月购入不计），自动计算累计折旧与净值
- 🤝 **债权债务**：应收（借出）/ 应付（借入）台账，纳入净资产，支持到期提醒
- 📄 **多格式导入**：CSV / Excel / PDF / JSON / 图片截图（macOS Vision OCR）
- 🔗 **自动对账**：跨账本转账识别（银行→微信→支付宝链式）与重复合并，收支不重复计算
- 💰 **预算 & 提醒**：月度/年度预算执行报告，超支、债务逾期、待复核提醒（附关联数据）
- 📊 **资产快照**：净资产 / 账户余额 / 折旧净值 / 收支统计 / 健康度，输出 Markdown 与自包含 HTML

## 快速开始

```bash
git clone https://github.com/yeran788-rgb/personal-finance-consolidator.git
cd personal-finance-consolidator/scripts

# 可选：虚拟环境 + 依赖（Excel 导入需 openpyxl，PDF 需 pdfplumber，OCR 需 ocrmac）
python3 -m venv ~/.finance/venv && ~/.finance/venv/bin/pip install -r requirements.txt

# 数据目录（默认 ~/.finance，可用环境变量覆盖）
export PF_DIR=~/finance

# 1. 初始化账本与账户
python3 pf.py init --base CNY
python3 pf.py ledger --add 招行信用卡 --currency CNY
python3 pf.py account --add 招行储蓄 --ledger 个人 --type bank --opening 50000

# 2. 导入账单（CSV/Excel/PDF/图片 自动识别格式）
python3 pf.py import 账单.csv --ledger 个人 --account 招行储蓄
python3 pf.py import 对账单.xlsx --ledger 支付宝 --account 余额 --kind expense
python3 pf.py import 截图.png --ledger 现金 --status pending --country US

# 3. 手动记账（交易 / 固定资产 / 债权债务）
python3 pf.py add --desc 工资 --amount 15000 --kind income --date 2026-08-01 --account 招行 --category 工资
python3 pf.py add --asset "MacBook Pro" 2025-01-15 --amount 19999 --years 3 --category electronics
python3 pf.py add --debt receivable 张三 --amount 5000 --date 2026-06-01 --due 2026-12-31 --desc 借款

# 4. 自动对账 + 生成资产快照 + 预算/提醒
python3 pf.py align
python3 pf.py snapshot --out 资产快照 --format both
python3 pf.py budget set 餐饮 2026-08 2000
python3 pf.py remind
python3 pf.py export --out 归一全流水.csv
```

## CLI 命令

| 命令 | 说明 |
|---|---|
| `pf.py init` | 初始化账本（基准币种） |
| `pf.py status` | 数据概览（账本/交易/汇率） |
| `pf.py ledger` | 管理账本（增删改查） |
| `pf.py account` | 管理账户（增删改查、期初余额） |
| `pf.py import` | 导入账单文件（CSV/Excel/PDF/JSON/图片自动识别） |
| `pf.py add` | 手动记账：交易 / 固定资产 / 债权债务 |
| `pf.py fx` | 更新汇率（frankfurter.app，离线自动兜底） |
| `pf.py align` | 自动对账：跨账本转账识别 + 重复合并 |
| `pf.py snapshot` | 生成资产快照（Markdown / HTML） |
| `pf.py budget` | 预算：set / list / report / del / update |
| `pf.py remind` | 提醒：预算超支 / 债务逾期 / 待复核 |
| `pf.py export` | 导出全部交易 CSV（UTF-8 BOM，兼容 Excel） |

运行 `python3 pf.py <命令> --help` 查看完整参数。

## 核心算法

### 自动对账（align）——两阶段

**Pass 1 · 跨账户转账识别**（钱在自己账户间流动，不产生真实收支）：
- 跨账本 + 反向（一边 income 一边 expense）+ 日期 ≤3 天 + 金额匹配（±1%）
- 信号：任一方描述含转账关键词（转账/转入/提现/充值/还款入账/信用卡还款…），或描述相似度 ≥0.6，或精确金额匹配且日期差 ≤1 天
- **借贷排除**：描述含「借给/借款/借出/借入/欠」的交易属债权债务往来（如「借给朋友A」↔「朋友还款」），即使反向同额也**不判转账**
- 组内全部标 `transfer` → 收支统计排除（不重复计算），但账户余额仍计入
- 支持转账链：银行→微信→支付宝，多笔自动归入同一组

**Pass 2 · 跨账本重复合并**（同一笔消费在两个账本重复记录）：
- 跨账本 + 同向 + 日期相近 + 金额匹配 + 描述相似 ≥0.6
- 首条 `confirmed`，其余 `duplicate`（收支统计只计首条）

### 固定资产折旧

直线法整月计提：`月折旧 = 原值 × (1 - 残值率) / 使用年限(月)`，当月购入不计提，自动计算累计折旧与账面净值。

## 项目结构

```
personal-finance-consolidator/
├── SKILL.md                 # Agent Skill 定义（WorkBuddy 等自动加载）
├── references/
│   └── schema.md            # SQLite 数据模型说明
└── scripts/
    ├── pf.py                # CLI 入口
    ├── requirements.txt     # 可选依赖
    └── pfcore/
        ├── db.py            # SQLite 存储层（账本/账户/交易/汇率）
        ├── importers.py     # 多格式导入 + 表头别名映射
        ├── fx.py            # 汇率更新（frankfurter.app + 离线兜底）
        ├── align.py         # 自动对账（转账识别 + 重复合并）
        ├── depreciation.py  # 固定资产折旧
        ├── budget.py        # 预算 & 提醒
        ├── snapshot.py      # 资产快照渲染（MD/HTML）
        └── ocr.py           # macOS Vision OCR
```

## 数据模型

- **ledgers** 账本（如：个人、支付宝、招行信用卡）
- **accounts** 账户（类型：bank/credit/cash/wallet/investment，含币种与期初余额）
- **transactions** 交易（收支方向、金额、币种、汇率、分类、国家、对方、状态：confirmed/pending/duplicate/transfer、转账组 id）
- **assets** 固定资产（原值、残值率、使用年限、购置日 → 月折旧）
- **debts** 债权债务（应收/应付、到期日、状态）
- **fx_rates** 汇率表（基准币种 ↔ 外币，按日）
- **budgets / reminders** 预算与提醒

详见 `references/schema.md`。

## 状态流转

```
confirmed ──align──▶ transfer（转账：收支排除，余额计入）
confirmed ──align──▶ duplicate（重复：收支排除）
pending   ──人工复核──▶ confirmed
```

## 测试与验证

算法经过 16 项自动化核验（9 功能校验点 + 7 算法专项），覆盖：多币种换算、折旧、债权债务、转账链识别、借贷不误判、align 幂等性、跨账本重复合并。

## 许可

[MIT License](LICENSE)

---

**提示**：作为 AI Agent Skill 使用时，将本目录放入 `~/.workbuddy/skills/`（用户级）或 `<项目>/.workbuddy/skills/`（项目级），Agent 会在需要整理个人财务时自动加载 `SKILL.md`。
