# pf 数据模型与规格（references）

本文档为 `personal-finance-consolidator` 技能的数据模型、计算规则与导入规格。修改前必读。

## 1. 数据目录与连接

- 数据目录：`$PF_DIR` 环境变量 > `~/.finance` 默认值
- SQLite 文件：`{data_dir}/ledger.db`
- CLI 统一用 `python3 pf.py <cmd>` 调用，`--dir` 可临时覆盖数据目录

## 2. 表结构

### ledgers（账本 = 来源）
| 字段 | 说明 |
|---|---|
| id / name | 主键 / 唯一名称（如"招行信用卡""支付宝"） |
| type | personal / business |
| currency | 账本主要币种（仅展示用，不参与换算） |

### accounts（账户）
| 字段 | 说明 |
|---|---|
| ledger_id | 所属账本 |
| name | 账户名（账本内唯一） |
| type | cash / bank / credit / wallet / investment |
| currency | 账户币种 |
| opening_balance | 期初余额（原币） |

### transactions（交易）
| 字段 | 说明 |
|---|---|
| date | YYYY-MM-DD |
| description | 摘要/描述 |
| amount | 原币金额（**恒为正**，方向由 kind 决定） |
| currency | 原币种 |
| kind | income 收入 / expense 支出 / transfer 转账 |
| amount_base | 归一基准币种金额（**带符号**：收入 +、支出 -） |
| fx_rate | 1 currency = fx_rate base_currency |
| category / counterparty / country | 分类 / 对方 / 跨境国家（ISO 代码如 US/DE） |
| status | confirmed 已确认 / pending 待确认 / duplicate 重复 |
| tx_group_id | 对账组号（同一笔消费跨账本合并） |
| source_file / source_row / raw_text | 溯源（导入文件、行号、原文） |

### assets（固定资产）
purchase_date、purchase_amount（原币）、amount_base（归一原值）、useful_life_years、residual_rate（残值率默认 0.05）、method（straight_line 直线法 / double_declining 双倍余额递减）、status（in_use / disposed）、dispose_date。

### debts（往来债权债务）
kind（receivable 应收/借出、payable 应付/欠款）、counterparty、amount（原币）、amount_base、start_date、due_date、status（open / partial / settled）、settled_amount。

### budgets（预算）
| 字段 | 说明 |
|---|---|
| scope | overall 总预算 / category 分类 / account 账户 / ledger 账本 |
| target | 范围目标名（分类名/账户名/账本名；overall 留空） |
| period | monthly 月度 / yearly 年度 |
| amount | 预算额度（**基准币种**） |
| note | 备注 |

### fx_rates（汇率缓存）
`PRIMARY KEY(base_currency, quote_currency, date)`，date='' 为默认兜底汇率。查询语义：**优先取 <= 交易日期的最新一条，其次 date='' 兜底**。

### settings
key-value。`base_currency` 为基准币种（默认 CNY）。

## 3. 计算规则

### 汇率换算
```
1 quote_currency = rate base_currency
amount_base = ±(amount × rate)   # income + / expense -
```
取汇率顺序：当日历史缓存 → 实时抓取 frankfurter.app（ECB）→ 内置默认（离线兜底）。
frankfurter 以 EUR 为基准，抓取后用 `eur_rate(base)/eur_rate(quote)` 换算为目标基准。

### 折旧（直线法）
```
残值 = 原值 × residual_rate
月折旧 = (原值 - 残值) / (年限 × 12)
累计折旧 = min(已提月数 × 月折旧, 原值 - 残值)   # 已提月数按自然月差，快照日 < 购入日则该月不计
净值 = 原值 - 累计折旧
```
已处置资产（disposed）：快照日取 min(快照日, 处置日)。

### 对账（align）
两个候选交易构成匹配对需**同时满足**：
1. 日期差 ≤ max_day_gap（默认 3 天）
2. 金额相近：币种相同则 |Δ| ≤ 0.02；币种不同则归一后相差 ≤ 1%
3. 描述相似度 ≥ min_sim（默认 0.6）= max(Jaccard, 包含度)

匹配后贪心合并成组；组内按 id 排序，首条 confirmed，其余 duplicate，统一写入 tx_group_id。
疑似重复：同账本同账户 + 同日 + 同金额 + 相似度 ≥ 0.9（不自动标记，仅报告供人工复核）。

### 账户余额
`余额(基准币种) = 期初 + Σ(income 的 amount_base) - Σ(expense 的 amount_base)`（confirmed + pending 都计入；duplicate 不计入）。

### 资产快照口径
```
现金与存款 = cash/bank/wallet/credit 账户余额合计
总资产 = 现金与存款 + 投资 + 固定资产净值 + 应收未收
总负债 = 应付未付
净资产 = 总资产 - 总负债
```

### 预算执行
```
期间键：monthly → 'YYYY-MM'，yearly → 'YYYY'（默认当前月/年）
实际支出 = Σ confirmed expense 的 -amount_base（按 scope 过滤 category/account/ledger 名）
使用率 = 已支出 / 预算额度
状态：使用率 ≥ 100% 超支 / ≥ 80% 警告 / 其余正常
时间进度 = 当月已过天数/当月总天数（年度 = 当年已过天数/365）；过去期间按 1.0
节奏 = 期间未结束时：使用率 - 时间进度 > 5% 超前（花得偏快），< -5% 偏慢，否则正常；期间已结束显示 '-'
```
注意：`--target 未分类`（或 uncategorized）匹配 `category = ''` 的空分类支出。

### 提醒口径（pf remind / 快照「提醒」区）
| 类型 | 触发条件 | 级别 |
|---|---|---|
| budget_over | 预算使用率 ≥ 100% | danger |
| budget_warn | 预算使用率 ≥ 80% 且 < 100% | warn |
| debt_overdue | 未结清债务且 due_date < 今天 | danger |
| debt_due_soon | 未结清债务且 due_date ∈ [今天, 今天+due_in]（默认 7 天） | warn |
| pending | 存在 pending 状态交易（OCR 待复核） | info |
| duplicate | 存在 duplicate 状态交易（疑似重复） | info |

## 4. 导入规格

### 表头别名（CSV/Excel，大小写/空格/下划线忽略）
| 标准字段 | 常见别名 |
|---|---|
| date | 日期、交易时间、时间、记账日期、date、time、trans_date |
| amount | 金额、交易金额、发生额、amount、amt、money |
| description | 摘要、描述、用途、备注、说明、desc、memo、note |
| kind | 类型、收支、收/支、借贷标志、direction、type |
| category | 分类、类别、科目 |
| counterparty | 对方、商户、交易对方、payee、merchant、beneficiary |
| country | 国家、地区 |
| currency | 币种、货币、原币 |

kind 值映射：收入/收/income/credit/转入 → income；支出/支/expense/debit/转出 → expense。

### CSV 编码
自动按 UTF-8(BOM) → UTF-8 → GBK 顺序探测；`--encoding` 可强制。

### 图片 OCR
- `ocrmac`（macOS Vision）优先，回退 tesseract（chi_sim+eng）
- 启发式解析：日期（`YYYY年M月D日`/`YYYY-MM-DD`/`MM/DD/YYYY`/`DD.MM.YYYY`）、金额（¥/$/€/£ 等符号 + 千分位）、剩余文本为描述
- 跳过"合计/余额/小计"等汇总行；建议导入后 `--status pending` 人工复核

## 5. 导出
`pf export` 输出 UTF-8 BOM CSV（Excel 直接打开），含全部字段与账本/账户名。

## 6. 已知限制
- transfer 不参与收支统计；转账建议记两条（expense 转出 + income 转入）以正确反映账户余额
- 汇率抓取需外网；frankfurter 不覆盖 UZS/IRR/PKR 等小众币种（自动回退内置默认）
- OCR 为启发式，存在误识别风险，人工复核为最终确认手段
