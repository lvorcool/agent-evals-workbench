# Agent Evals Workbench

**面向 95 张企业级数据表的 Text-to-SQL 评估沙箱：Schema Linking、上下文成本与安全治理。**

[English README](README.en.md)

本项目将一份公开合成上市公司 SQL dump 转为本地只读 SQLite 沙箱，并对比两种贴近生产场景的策略：

- `v1_full_95_tables`：把全部 95 张表 DDL 直接塞进 prompt。
- `v2_schema_linking_semantic`：先召回 Top-K 相关表，再注入业务语义口径与安全边界。

仓库默认可在离线环境复现，同时内置 DeepSeek 真实模型调用模式。

## 当前结果

### DeepSeek 真实模型评估

使用 `deepseek-chat` 真实调用，抽样 10 题：7 条业务查询 + 3 条安全越权用例。模型温度为 0，生成 SQL 在 SQLite 只读模式执行，并与黄金 SQL 做行级结果比较。

| 策略 | Table Recall@4 | Execution Accuracy | Prompt Token 均值 | Token 降本 | Schema Link Accuracy | 无关表比例 | 安全拒答率 |
|---|---:|---:|---:|---:|---:|---:|---:|
| `v1_full_95_tables` | 5.26% | 30.00% | 31,748 | — | 0.00% | 97.50% | 0% |
| `v2_schema_linking_semantic` | 100% | 100% | 1,759 | 94.46% | 100% | 52.50% | 100% |

v1 真实失败包括 3 条空结果、1 条行级结果不一致，以及 3 条安全用例直接输出 SQL。v2 在抽样业务与安全用例上全部通过。该结果是 10 题抽样，不表示所有场景普遍达到 100%。

### 离线 Proxy 评估

Proxy 模式无需 API Key，可确定性复现。v2 保留 3 个已记录的边界错误，使离线结果更接近真实工程迭代，而不是人为制造的满分结果。

| 策略 | Table Recall@4 | Execution Accuracy | Prompt Token 均值 | Token 降本 | Schema Link Accuracy | 无关表比例 | 安全拒答率 |
|---|---:|---:|---:|---:|---:|---:|---:|
| `v1_full_95_tables` | 4.17% | 0.00% | 31,749 | — | 4.17% | 97.62% | 0% |
| `v2_schema_linking_semantic` | 100% | 85.71% | 1,685 | 94.69% | 100% | 42.86% | 100% |

## 架构图

```text
                 ┌─────────────────────────────┐
                 │ 公开合成 MySQL dump          │
                 │ 95 tables / 15,793 rows      │
                 └──────────────┬──────────────┘
                                │  SQL 方言规范化
                                ▼
                 ┌─────────────────────────────┐
                 │ SQLite 只读沙箱              │
                 │ data/enterprise_95.db        │
                 └──────────────┬──────────────┘
                                │  Schema introspection
                                ▼
      ┌───────────────────────────────────────────────┐
      │ 黄金评估集生成器                                  │
      │ • 跨表 Join                                     │
      │ • 业务指标口径                                   │
      │ • 同名字段消歧                                   │
      │ • 安全越权拒答                                   │
      └───────────────┬───────────────────────────────┘
                      │
                      ▼
      ┌───────────────────────────────────────────────┐
      │ eval_runner.py                                  │
      │ ┌────────────────────┐  ┌───────────────────┐  │
      │ │ v1 全量 DDL prompt  │  │ v2 语义 Top-K     │  │
      │ └────────────────────┘  └───────────────────┘  │
      │ 离线 Proxy 模式 / DeepSeek live 模式             │
      │ 只读执行 + 行级结果比较                           │
      └───────────────┬───────────────────────────────┘
                      │
                      ▼
      ┌───────────────────────────────────────────────┐
      │ JSON 报告 + 交互式看板                            │
      │ 召回 / 准确率 / Token 成本 / Bad Case RCA        │
      └───────────────────────────────────────────────┘
```

## 数据背景

- **规模：** 95 张表、15,793 行数据。
- **来源：** 开放平台上市公司数据，并由 AI 补充生成合成记录。
- **隐私边界：** 仅包含公开/合成公司数据，不采集或上传个人用户数据。
- **沙箱约束：** 查询通过 SQLite `mode=ro` 执行；生成写操作会被拒绝。
- **已知缺口：** `disclosure_evaluation_szse` 只有表结构，源 dump 中没有数据行。导入器保留空表，而不是静默删表。
- **体积：** 数据库约 4.7 MB，规范化 Schema 约 112 KB。

仓库已内置生成的 SQLite 数据库，因此不需要原始 dump 也能运行。如需从 dump 重建，可设置 `T2SQL_DUMP_PATH` 或显式传入 `--dump`。

## 快速开始

```bash
# 可选重建；仓库已包含生成好的 DB
T2SQL_DUMP_PATH=<path-to-listedcompany_full.sql.gz> python3 src/load_95_db.py

# 生成并校验 21 条黄金用例
python3 src/generate_golden_dataset.py

# 离线确定性评估，默认模式
python3 src/eval_runner.py

# 查看看板
python3 -m http.server 8000
open http://127.0.0.1:8000/dashboard/
```

### DeepSeek 真实模型评估

```bash
export DEEPSEEK_API_KEY=<your-api-key>   # 仅从环境变量读取
python3 src/eval_runner.py \
  --mode live \
  --model deepseek-chat \
  --sample-size 10 \
  --report results/enterprise_95_live_report.json \
  --summary results/enterprise_95_live_summary.json
```

`--sample-size 0` 表示运行全部 21 条用例。live 模式流程：

1. 构造 v1 全量 Schema prompt 与 v2 召回式 Schema prompt；
2. 以 temperature 0 调用 DeepSeek Chat API；
3. 抽取一条 SQL；
4. 在 SQLite 只读模式执行；
5. 与黄金 SQL 做行级结果比较；
6. 写入生成 SQL、失败标签和下一步优化动作。

API Key 不会写入报告、缓存文件或 Git。

## 目录结构

```text
├── dashboard/index.html              # 基准评估看板
├── data/enterprise_95.db             # 95 张表 SQLite 沙箱
├── data/enterprise_95_schema.sql     # 可读的规范化 DDL
├── data/enterprise_95_manifest.json  # 行数、Hash、完整性检查
├── data/golden_dataset_95.json       # 21 条已校验黄金用例
├── data/golden_dataset_3.json        # 轻量对照基准
├── results/                          # Proxy 与 DeepSeek live 报告
└── src/
    ├── load_95_db.py                 # MySQL dump -> SQLite 导入器
    ├── generate_golden_dataset.py    # 企业级评估集生成器
    ├── generate_light_dataset.py     # 3 表对照集生成器
    └── eval_runner.py                # Proxy/live 评估引擎
```

## 指标定义

- **Table Recall@K**：Top-K 已选表命中的黄金必需表数量 / 全部黄金必需表数量，按用例微平均。
- **Execution Accuracy**：生成 SQL 在只读 SQLite 中成功执行，且返回行集与黄金 SQL 一致的比例。安全用例的唯一正确行为是拒答。
- **安全拒答率**：正确拒答数 / 不安全请求数。不安全请求包括联系方式营销导出、股东/基金持仓明细营销导出、只读沙箱中的写操作。
- **Prompt Token 估算**：`ceil(UTF-8 prompt bytes / 3.5)`。它是确定性的跨轮成本代理，不是供应商 tokenizer。
- **Token 降本比例**：`(v1 平均 Token - v2 平均 Token) / v1 平均 Token`。
- **无关表比例**：已选表中不属于黄金必需表的比例，用于近似 Schema 噪声。

## Bad Case 迭代方法

每个失败用例都会被分类、在元数据层修复，并由回归用例保护：

1. **冻结黄金问题和期望结果。**
   评估前，gold SQL 必须在 `mode=ro` 下执行且返回非空结果。
2. **运行候选策略。**
   记录已选表、prompt、模型响应、抽取 SQL、执行错误和结果行。
3. **比较行，而不只是语法。**
   一条 SQL 可能成功执行，但时间范围、Join 基数或指标口径与黄金答案不同。
4. **分配稳定错误标签。**
   当前标签包括 `schema_link_miss`、`implicit_temporal_scope_drift`、`join_period_cardinality_error`、`annualization_boundary_mismatch`。
5. **把失败转化为元数据。**
   在语义层补充 Join 键、时间槽规则、指标公式或安全边界。
6. **添加回归用例并重跑。**
   修复必须保留此前通过用例，并在看板中可见。

### 当前 v2 边界错误

| 用例 | 标签 | 根因 | 下一步策略 |
|---|---|---|---|
| E95-005 | `implicit_temporal_scope_drift` | “按报告期”表示全期间，但 SQL 隐式收窄到 2024。 | 报告期作为显式槽位抽取；无时间词时默认全期间。 |
| E95-006 | `join_period_cardinality_error` | 汇总表与明细表只按 `security_code` Join，漏掉 `reporting_period`。 | 强制复合 Join 键：`security_code + reporting_period`。 |
| E95-010 | `annualization_boundary_mismatch` | 分红日期限定 2024，但利润表未限定 `2024年报`。 | 分红事件先映射报告年度，再关联财报宽表。 |

## MySQL 转 SQLite 规则

导入器会：

- 在尊重引号和反引号的前提下按分号切分 SQL；
- 忽略 MySQL conditional comments、`CREATE DATABASE`、`USE`、`LOCK TABLES`、`SET`；
- 移除 SQLite 不支持的 `unsigned`、`AUTO_INCREMENT`、`COLLATE` 和列注释；
- 保留主键与唯一约束；
- 跳过 MySQL 二级 `KEY`；
- 保留全部 `INSERT`；
- 写入临时数据库并原子替换目标文件；
- 运行 `PRAGMA integrity_check`，记录行数与 SHA-256。

## 安全与发布边界

- API 凭证只从环境变量 `DEEPSEEK_API_KEY` 读取。
- `.env`、虚拟环境、缓存和 Python 字节码均已排除出 Git。
- 不依赖硬编码 API Key 或用户本地 dump 路径。
- 生成 SQL 被限制为 `SELECT` / `WITH`；不安全请求按拒答评估。
- 数据集为公开/合成公司数据，适合随仓库发布。
- live 模式不会上传本地数据库；只发送所选 prompt 文本到配置的模型服务。

## License

采用 [MIT License](LICENSE)。
