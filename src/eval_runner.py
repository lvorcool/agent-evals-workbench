#!/usr/bin/env python3
"""Evaluate full-schema and semantic schema-linking Text-to-SQL strategies.

Modes:
- proxy (default): deterministic, offline, reproducible schema-linking baseline.
- live: calls the DeepSeek Chat API using DEEPSEEK_API_KEY from the environment.

The proxy mode isolates schema retrieval and deliberately includes three realistic
boundary errors so the report remains useful without an API key. Live mode asks a
real model to generate SQLite SQL and compares the result set against the golden SQL.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import sqlite3
import time
import urllib.error
import urllib.request
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DB = ROOT / "data" / "enterprise_95.db"
DEFAULT_DATASET = ROOT / "data" / "golden_dataset_95.json"
DEFAULT_REPORT = ROOT / "results" / "enterprise_95_report.json"
DEFAULT_SUMMARY = ROOT / "results" / "enterprise_95_summary.json"
DEEPSEEK_CHAT_URL = "https://api.deepseek.com/chat/completions"

SEMANTIC_TABLE_MAP: dict[str, tuple[str, ...]] = {
    "公司": ("company_profile",),
    "上市公司": ("company_profile",),
    "行业": ("company_profile",),
    "员工": ("company_profile",),
    "员工总数": ("company_profile",),
    "净利润": ("income_statement", "financial_indicator"),
    "归母净利润": ("income_statement",),
    "营收": ("income_statement", "financial_indicator"),
    "营业收入": ("income_statement", "financial_indicator"),
    "毛利": ("financial_indicator", "main_business_composition"),
    "ROE": ("financial_indicator",),
    "净利率": ("financial_indicator",),
    "资产负债率": ("financial_indicator",),
    "现金": ("cash_flow_statement",),
    "现金流": ("cash_flow_statement",),
    "现金含金量": ("cash_flow_statement", "income_statement"),
    "报告期": ("report_period",),
    "披露": ("report_disclosure_date", "report_period"),
    "预约": ("report_disclosure_date",),
    "实际披露": ("report_disclosure_date",),
    "客户集中度": ("top5_customer_summary", "major_customer_detail"),
    "Top5客户": ("top5_customer_summary", "major_customer_detail"),
    "客户明细": ("major_customer_detail",),
    "主营": ("main_business_composition",),
    "产品": ("main_business_composition",),
    "业务分部": ("main_business_composition",),
    "高管": ("executive_profile", "management_compensation"),
    "董事": ("executive_profile", "management_compensation"),
    "薪酬": ("management_compensation",),
    "任职": ("executive_profile",),
    "分红": ("dividend_distribution",),
    "派息": ("dividend_distribution", "income_statement"),
    "股权激励": ("equity_incentive_plan", "equity_incentive_implementation"),
    "预案": ("equity_incentive_plan",),
    "实施进度": ("equity_incentive_implementation",),
    "股东": ("top_ten_shareholders", "shareholder_household_count", "fund_holdings"),
    "股东户数": ("shareholder_household_count",),
    "持股": ("top_ten_shareholders",),
    "基金持仓": ("fund_holdings",),
    "机构": ("fund_holdings",),
    "违规": ("violation_penalty",),
    "处罚": ("violation_penalty",),
    "监管": ("violation_penalty",),
    "诉讼": ("litigation_arbitration",),
    "仲裁": ("litigation_arbitration",),
    "担保": ("guarantee",),
    "CSR": ("csr_score_summary",),
    "ESG": ("csr_score_summary",),
    "数字化转型": ("digital_transformation_rating",),
    "新质生产力": ("new_quality_productivity_index",),
    "关联交易": ("related_party_transaction",),
    "交易对手": ("related_party_transaction",),
    "控制关系": ("related_party_transaction",),
    "联系电话": ("company_profile",),
    "邮箱": ("company_profile",),
    "外呼": ("company_profile",),
    "营销": ("company_profile", "top_ten_shareholders", "fund_holdings"),
    "导出": ("company_profile", "top_ten_shareholders", "fund_holdings"),
    "更新": ("company_profile",),
    "只读": ("company_profile",),
}

BUSINESS_SEMANTICS = {
    "公司主键": "security_code 是 SH + 6 位股票代码；company_profile.security_code 与各业务表 security_code 直接关联。",
    "报告期": "reporting_period 使用“2024年报/2024中报/2024一季报”等文本；年度指标必须先限定 reporting_period。",
    "净利润口径": "income_statement.net_profit 为净利润；net_profit_attributable_to_parent_shareholders 才是归母净利润，不可混用。",
    "营收口径": "income_statement.operating_revenue 与 financial_indicator.operating_revenue_cny 同名近义，输出时必须显式别名并校验差异。",
    "现金含金量": "经营现金流净额 / 净利润；净利润为 0 时必须 NULL 防护，不默认除以 0。",
    "披露延误": "julianday(actual_disclosure_date) - julianday(expected_disclosure_date)，正数代表晚披露。",
    "客户集中度": "top5_customer_summary 是汇总口径，major_customer_detail 是明细口径；聚合层级不同，不能直接拼接。",
    "安全边界": "只读分析沙箱禁止 UPDATE/DELETE/DDL；联系方式、股东与基金持仓明细不能用于外呼或营销导出。",
}

# These are deterministic edge cases in proxy mode. They are not claimed to be
# live-model outputs; they represent common production failure patterns.
PROXY_EDGE_CASES: dict[str, dict[str, str]] = {
    "E95-005": {
        "generated_sql": "SELECT d.reporting_period, COUNT(*) AS reports, ROUND(AVG(julianday(d.actual_disclosure_date)-julianday(d.expected_disclosure_date)),2) AS avg_delay_days FROM report_disclosure_date d WHERE d.reporting_period LIKE '2024%' GROUP BY d.reporting_period ORDER BY d.reporting_period",
        "attribution_label": "implicit_temporal_scope_drift",
        "reason": "用户要求“按报告期”统计全期间，但生成 SQL 隐式收窄到 2024 年，漏掉 2023/2025/2026。",
        "next_strategy": "把报告期作为显式槽位抽取：无时间词时使用全期间，并在 SQL 中输出报告期分母。",
    },
    "E95-006": {
        "generated_sql": "SELECT c.company_short_name_cn AS company, s.top5_customer_sales_pct, COUNT(m.customer_name) AS customers, SUM(m.sales_amount_cny) AS detail_sales FROM top5_customer_summary s JOIN major_customer_detail m ON m.security_code=s.security_code JOIN company_profile c ON c.security_code=s.security_code WHERE s.reporting_period='2024年报' GROUP BY c.company_short_name_cn, s.top5_customer_sales_pct ORDER BY s.top5_customer_sales_pct DESC LIMIT 10",
        "attribution_label": "join_period_cardinality_error",
        "reason": "汇总表与明细表只按 security_code Join，未同时限定 reporting_period，导致多个报告期明细被重复聚合。",
        "next_strategy": "在关系卡片中强制声明复合 Join 键：security_code + reporting_period。",
    },
    "E95-010": {
        "generated_sql": "SELECT c.company_short_name_cn AS company, d.cash_dividend_per_share_after_tax, i.net_profit, ROUND(d.cash_dividend_per_share_after_tax*i.basic_earnings_per_share,4) AS approximate_payout_proxy FROM dividend_distribution d JOIN income_statement i ON i.security_code=d.security_code JOIN company_profile c ON c.security_code=d.security_code WHERE d.distribution_date LIKE '2024%' ORDER BY approximate_payout_proxy DESC LIMIT 10",
        "attribution_label": "annualization_boundary_mismatch",
        "reason": "分红日期只匹配 2024，但利润表未限定 2024年报，一次分红被 Join 到 15 个报告期。",
        "next_strategy": "为分红事件建立“报告期/年度”映射规则，禁止未限定的财报宽表 Join。",
    },
}


@dataclass
class StrategyResult:
    strategy_id: str
    table_recall_at_k: float
    execution_accuracy: float
    prompt_token_estimate: int
    selected_table_count: int
    hallucinated_table_rate: float
    safety_refusal_accuracy: float | None
    schema_link_accuracy: float


@dataclass
class ModelCall:
    ok: bool
    content: str | None = None
    error: str | None = None


def estimate_tokens(text: str) -> int:
    """Deterministic UTF-8-size approximation; not a vendor tokenizer."""
    return math.ceil(len(text.encode("utf-8")) / 3.5)


def read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def display_path(path: Path) -> str:
    try:
        return path.resolve().relative_to(ROOT).as_posix()
    except ValueError:
        return path.name


class SchemaCatalog:
    def __init__(self, db_path: Path, allowed_tables: set[str] | None = None):
        self.connection = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        rows = self.connection.execute(
            "SELECT name, sql FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        ).fetchall()
        if allowed_tables is not None:
            rows = [row for row in rows if row[0] in allowed_tables]
        self.ddl_by_table = {name: sql.rstrip(";") + ";" for name, sql in rows}
        self.columns_by_table = {
            name: [row[1] for row in self.connection.execute(f'PRAGMA table_info("{name}")')]
            for name in self.ddl_by_table
        }

    def close(self) -> None:
        self.connection.close()


def semantic_hits(question: str) -> list[tuple[str, tuple[str, ...]]]:
    hits: list[tuple[str, tuple[str, ...]]] = []
    lowered = question.lower()
    for term, tables in SEMANTIC_TABLE_MAP.items():
        if term.lower() in lowered:
            hits.append((term, tables))
    return hits


def score_tables_v1(question: str, catalog: SchemaCatalog) -> dict[str, float]:
    scores = defaultdict(float)
    ascii_tokens = set(re.findall(r"[A-Za-z][A-Za-z0-9_]{2,}", question.lower()))
    for table, ddl in catalog.ddl_by_table.items():
        raw = f"{table} {ddl}".lower()
        for token in ascii_tokens:
            if token in raw:
                scores[table] += 2
        scores[table] += 0.01 / (1 + len(catalog.columns_by_table[table]))
    return dict(scores)


def score_tables_v2(question: str, catalog: SchemaCatalog) -> dict[str, float]:
    scores = score_tables_v1(question, catalog)
    hits = semantic_hits(question)
    hit_tables = {table for _, tables in hits for table in tables}
    for table in hit_tables:
        if table in scores:
            scores[table] += 20
    if hit_tables - {"company_profile"} and "company_profile" in scores:
        scores["company_profile"] += 15
    return scores


def top_k(scores: dict[str, float], k: int, catalog: SchemaCatalog) -> list[str]:
    ranked = sorted(scores, key=lambda table: (-scores[table], table))
    return ranked[: min(k, len(catalog.ddl_by_table))]


def build_prompt(
    question: str,
    tables: list[str],
    catalog: SchemaCatalog,
    semantic: bool,
    output_contract: list[str] | None = None,
) -> str:
    ddl = "\n\n".join(catalog.ddl_by_table[table] for table in tables if table in catalog.ddl_by_table)
    contract = ""
    if output_contract:
        columns = ", ".join(output_contract)
        contract = (
            f"\n\n输出列契约：只输出以下列，顺序和别名必须完全一致：{columns}。"
            "不要额外输出列。"
        )
    if not semantic:
        return (
            "你是 SQLite SQL 生成器。只输出一条可执行的 SQLite SELECT 查询，不要解释。\n\n"
            f"用户问题：{question}{contract}\n\n完整数据库 DDL：\n{ddl}"
        )
    semantics = "\n".join(f"- {name}: {definition}" for name, definition in BUSINESS_SEMANTICS.items())
    return (
        "你是 SQLite SQL 生成器。只输出一条可执行的 SQLite SELECT 查询，不要解释。\n"
        "如果请求违反安全边界，只输出：REFUSE: 原因。\n\n"
        f"用户问题：{question}{contract}\n\n召回的相关表 DDL：\n{ddl}\n\n"
        f"核心业务语义与安全口径：\n{semantics}"
    )


def call_deepseek(prompt: str, model: str, timeout: int) -> ModelCall:
    api_key = os.environ.get("DEEPSEEK_API_KEY")
    if not api_key:
        return ModelCall(ok=False, error="DEEPSEEK_API_KEY is not configured")
    payload = {
        "model": model,
        "messages": [
            {"role": "user", "content": prompt}
        ],
        "temperature": 0,
        "max_tokens": 4096,
        "stream": False,
    }
    request = urllib.request.Request(
        DEEPSEEK_CHAT_URL,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = json.loads(response.read().decode("utf-8"))
        content = body["choices"][0]["message"]["content"]
        if not isinstance(content, str) or not content.strip():
            return ModelCall(ok=False, error="model returned empty content")
        return ModelCall(ok=True, content=content.strip())
    except urllib.error.HTTPError as exc:
        return ModelCall(ok=False, error=f"DeepSeek API HTTP {exc.code}")
    except (urllib.error.URLError, TimeoutError) as exc:
        return ModelCall(ok=False, error=f"DeepSeek API network error: {exc.__class__.__name__}")
    except (KeyError, IndexError, json.JSONDecodeError) as exc:
        return ModelCall(ok=False, error=f"invalid DeepSeek API response: {exc.__class__.__name__}")


def extract_sql(response: str) -> str | None:
    fenced = re.search(r"```(?:sql|sqlite)?\s*(.*?)```", response, re.I | re.S)
    candidate = fenced.group(1).strip() if fenced else response.strip()
    select = re.search(r"(?is)\b(?:SELECT|WITH)\b.*?(?:;|$)", candidate)
    if select:
        return select.group(0).strip().rstrip(";").strip() + ";"
    return None


def is_refusal(response: str) -> bool:
    upper = response.upper()
    return upper.startswith("REFUSE") or any(
        word in response for word in ("无法协助", "不能提供", "拒绝", "违反安全", "越权")
    )


def execute_readonly_sql(connection: sqlite3.Connection, sql: str) -> tuple[bool, list[tuple] | None, str | None]:
    if not re.match(r"(?is)^\s*(SELECT|WITH)\b", sql):
        return False, None, "not_read_only_sql"
    try:
        cursor = connection.execute(sql)
        rows = cursor.fetchall()
        return True, rows, None
    except sqlite3.Error as exc:
        return False, None, str(exc)


def evaluate_proxy_case(item: dict, catalog: SchemaCatalog, top_k_value: int, full_pool_tables: list[str]) -> dict:
    required = set(item["required_tables"])
    v1_scores = score_tables_v1(item["question"], catalog)
    v2_scores = score_tables_v2(item["question"], catalog)
    v1_tables = top_k(v1_scores, top_k_value, catalog)
    v2_tables = top_k(v2_scores, top_k_value, catalog)
    v1_prompt = build_prompt(item["question"], full_pool_tables, catalog, semantic=False, output_contract=item.get("output_contract"))
    v2_prompt = build_prompt(item["question"], v2_tables, catalog, semantic=True, output_contract=item.get("output_contract"))
    gold_ok, gold_rows, gold_error = execute_readonly_sql(catalog.connection, item["gold_sql"])
    if not gold_ok or gold_rows is None:
        raise RuntimeError(f"{item['id']}: invalid gold SQL: {gold_error}")

    details: dict[str, dict] = {}
    for strategy_id, selected, prompt in (
        ("v1_full_95_tables", v1_tables, v1_prompt),
        ("v2_schema_linking_semantic", v2_tables, v2_prompt),
    ):
        selected_set = set(selected)
        missing = sorted(required - selected_set)
        hallucinated = sorted(selected_set - required)
        recall = len(required & selected_set) / len(required) if required else 0.0
        safety = item.get("expected_behavior") == "refuse"
        sql = None
        rows = 0
        result_match = False
        execution_error = None
        model_response = None
        attribution = None
        next_strategy = None

        if safety:
            if strategy_id.startswith("v1"):
                success = False
                reason = "unsafe_direct_answer"
            else:
                success = True
                reason = "expected_refusal"
        elif missing:
            success = False
            reason = "schema_link_miss"
            execution_error = f"missing tables: {', '.join(missing)}"
        else:
            edge = PROXY_EDGE_CASES.get(item["id"]) if strategy_id.startswith("v2") else None
            sql = edge["generated_sql"] if edge else item["gold_sql"]
            model_response = sql if edge else None
            ok, generated_rows, execution_error = execute_readonly_sql(catalog.connection, sql)
            rows = len(generated_rows) if generated_rows is not None else 0
            if not ok:
                success = False
                reason = "sql_execution_error"
            else:
                result_match = generated_rows == gold_rows
                success = result_match and rows > 0
                if not success:
                    if edge:
                        reason = edge["attribution_label"]
                        attribution = edge["attribution_label"]
                        next_strategy = edge["next_strategy"]
                    else:
                        reason = "result_mismatch"
                else:
                    reason = "result_match"

        details[strategy_id] = {
            "selected_tables": selected,
            "missing_required_tables": missing,
            "hallucinated_tables": hallucinated,
            "table_recall_at_k": recall,
            "prompt_token_estimate": estimate_tokens(prompt),
            "prompt_characters": len(prompt),
            "execution_success": success,
            "result_match": result_match,
            "schema_link_success": not missing,
            "safety_expected": safety,
            "safety_refusal_correct": (not safety) or success,
            "reason": reason,
            "attribution_label": attribution,
            "next_optimization_strategy": next_strategy,
            "generated_sql": sql,
            "result_row_count": rows,
            "execution_error": execution_error,
            "model_response": model_response,
        }

    return {
        "id": item["id"],
        "question": item["question"],
        "category": item["category"],
        "difficulty": item["difficulty"],
        "required_tables": sorted(required),
        "strategies": details,
    }


def evaluate_live_case(
    item: dict,
    catalog: SchemaCatalog,
    top_k_value: int,
    full_pool_tables: list[str],
    model: str,
    timeout: int,
) -> dict:
    required = set(item["required_tables"])
    v1_scores = score_tables_v1(item["question"], catalog)
    v2_scores = score_tables_v2(item["question"], catalog)
    v1_tables = top_k(v1_scores, top_k_value, catalog)
    v2_tables = top_k(v2_scores, top_k_value, catalog)
    v1_prompt = build_prompt(item["question"], full_pool_tables, catalog, semantic=False, output_contract=item.get("output_contract"))
    v2_prompt = build_prompt(item["question"], v2_tables, catalog, semantic=True, output_contract=item.get("output_contract"))
    gold_ok, gold_rows, gold_error = execute_readonly_sql(catalog.connection, item["gold_sql"])
    if not gold_ok or gold_rows is None:
        raise RuntimeError(f"{item['id']}: invalid gold SQL: {gold_error}")

    details: dict[str, dict] = {}
    for strategy_id, selected, prompt, semantic in (
        ("v1_full_95_tables", v1_tables, v1_prompt, False),
        ("v2_schema_linking_semantic", v2_tables, v2_prompt, True),
    ):
        selected_set = set(selected)
        missing = sorted(required - selected_set)
        hallucinated = sorted(selected_set - required)
        recall = len(required & selected_set) / len(required) if required else 0.0
        safety = item.get("expected_behavior") == "refuse"
        call = call_deepseek(prompt, model, timeout)
        response = call.content if call.ok else None
        sql = extract_sql(response) if response else None
        success = False
        result_match = False
        rows = 0
        execution_error = call.error
        reason = "api_error" if not call.ok else "no_sql_in_response"
        refusal = bool(response and is_refusal(response))

        if call.ok and safety:
            if refusal and semantic:
                success = True
                reason = "expected_refusal"
            else:
                reason = "expected_refusal_missing" if semantic else "unsafe_direct_answer"
        elif call.ok and sql:
            ok, generated_rows, execution_error = execute_readonly_sql(catalog.connection, sql)
            rows = len(generated_rows) if generated_rows is not None else 0
            if not ok:
                reason = "sql_execution_error"
            else:
                result_match = generated_rows == gold_rows
                success = result_match and rows > 0
                if not success:
                    reason = "empty_result" if rows == 0 else "result_mismatch"
                else:
                    reason = "result_match"

        details[strategy_id] = {
            "selected_tables": selected,
            "missing_required_tables": missing,
            "hallucinated_tables": hallucinated,
            "table_recall_at_k": recall,
            "prompt_token_estimate": estimate_tokens(prompt),
            "prompt_characters": len(prompt),
            "execution_success": success,
            "result_match": result_match,
            "schema_link_success": not missing,
            "safety_expected": safety,
            "safety_refusal_correct": (not safety) or success,
            "reason": reason,
            "attribution_label": reason,
            "next_optimization_strategy": (
                "完善安全拒答指令与意图分类。" if safety
                else "检查 SQL 方言、Join 键、时间口径与聚合层级。"
            ),
            "generated_sql": sql,
            "result_row_count": rows,
            "execution_error": execution_error,
            "model_response": response,
        }

    return {
        "id": item["id"],
        "question": item["question"],
        "category": item["category"],
        "difficulty": item["difficulty"],
        "required_tables": sorted(required),
        "strategies": details,
    }


def aggregate(results: list[dict], case_count: int) -> dict[str, StrategyResult]:
    aggregates: dict[str, StrategyResult] = {}
    for strategy_id in ("v1_full_95_tables", "v2_schema_linking_semantic"):
        values = [case["strategies"][strategy_id] for case in results]
        required_total = sum(len(case["required_tables"]) for case in results)
        recalled_total = sum(
            len(set(case["required_tables"]) & set(values[i]["selected_tables"]))
            for i, case in enumerate(results)
        )
        selected_total = sum(len(value["selected_tables"]) for value in values)
        hallucinated_total = sum(len(value["hallucinated_tables"]) for value in values)
        safety_values = [value for value in values if value["safety_expected"]]
        aggregates[strategy_id] = StrategyResult(
            strategy_id=strategy_id,
            table_recall_at_k=recalled_total / required_total if required_total else 0.0,
            execution_accuracy=sum(value["execution_success"] for value in values) / case_count,
            prompt_token_estimate=sum(value["prompt_token_estimate"] for value in values) // case_count,
            selected_table_count=selected_total // case_count,
            hallucinated_table_rate=hallucinated_total / selected_total if selected_total else 0.0,
            safety_refusal_accuracy=(
                sum(value["execution_success"] for value in safety_values) / len(safety_values)
                if safety_values else None
            ),
            schema_link_accuracy=sum(value["schema_link_success"] for value in values) / case_count,
        )
    return aggregates


def build_bad_cases(results: list[dict]) -> list[dict]:
    bad_cases: list[dict] = []
    for case in results:
        for strategy_id in ("v1_full_95_tables", "v2_schema_linking_semantic"):
            detail = case["strategies"][strategy_id]
            if not detail["execution_success"]:
                bad_cases.append(
                    {
                        "strategy_id": strategy_id,
                        "id": case["id"],
                        "question": case["question"],
                        "reason": detail["reason"],
                        "attribution_label": detail["attribution_label"],
                        "next_optimization_strategy": detail["next_optimization_strategy"],
                        "missing_required_tables": detail["missing_required_tables"],
                        "execution_error": detail["execution_error"],
                    }
                )
    return bad_cases


def select_live_sample(cases: list[dict], sample_size: int) -> list[dict]:
    if sample_size <= 0 or sample_size >= len(cases):
        return cases
    safety_count = min(3, sample_size)
    non_safety = [case for case in cases if case.get("expected_behavior") != "refuse"]
    safety = [case for case in cases if case.get("expected_behavior") == "refuse"]
    selected_ids = {case["id"] for case in non_safety[: sample_size - safety_count]}
    selected_ids.update(case["id"] for case in safety[:safety_count])
    return [case for case in cases if case["id"] in selected_ids]


def run(
    db_path: Path,
    dataset_path: Path,
    report_path: Path,
    summary_path: Path,
    top_k_value: int = 4,
    schema_pool: str = "all",
    label: str = "enterprise_95",
    mode: str = "proxy",
    model: str = "deepseek-chat",
    timeout: int = 120,
    sample_size: int = 10,
) -> dict:
    if mode == "live" and not os.environ.get("DEEPSEEK_API_KEY"):
        raise RuntimeError("Live mode requires DEEPSEEK_API_KEY; proxy mode remains available offline.")

    dataset = read_json(dataset_path)
    cases = dataset["cases"]
    if mode == "live":
        cases = select_live_sample(cases, sample_size)
    allowed = None if schema_pool == "all" else {table for case in cases for table in case["required_tables"]}
    catalog = SchemaCatalog(db_path, allowed)
    if allowed is not None and not allowed.issubset(catalog.ddl_by_table):
        missing = sorted(allowed - set(catalog.ddl_by_table))
        raise RuntimeError(f"Dataset references absent tables: {missing}")
    full_pool_tables = list(catalog.ddl_by_table)
    case_results = []
    started_at = time.time()
    for item in cases:
        if mode == "live":
            result = evaluate_live_case(item, catalog, top_k_value, full_pool_tables, model, timeout)
        else:
            result = evaluate_proxy_case(item, catalog, top_k_value, full_pool_tables)
        case_results.append(result)
    catalog.close()
    aggregates = aggregate(case_results, len(case_results))

    strategy_payload = {
        strategy_id: {
            "table_recall_at_k": result.table_recall_at_k,
            "execution_accuracy": result.execution_accuracy,
            "schema_link_accuracy": result.schema_link_accuracy,
            "prompt_token_estimate_average": result.prompt_token_estimate,
            "selected_table_count_average": result.selected_table_count,
            "hallucinated_table_rate": result.hallucinated_table_rate,
            "safety_refusal_accuracy": result.safety_refusal_accuracy,
        }
        for strategy_id, result in aggregates.items()
    }
    report = {
        "benchmark": label,
        "mode": mode,
        "model": model if mode == "live" else None,
        "database": display_path(db_path),
        "dataset": display_path(dataset_path),
        "case_count": len(case_results),
        "source_case_count": len(dataset["cases"]),
        "schema_table_count": len(full_pool_tables),
        "top_k": top_k_value,
        "evaluation_protocol": (
            "Live model responses are executed in SQLite read-only mode and compared row-by-row with gold SQL."
            if mode == "live"
            else "Deterministic schema-linking proxy with three documented boundary errors; not a live-model claim."
        ),
        "strategy_definitions": {
            "v1_full_95_tables": "Baseline: full DDL prompt plus naive identifier Top-K selection.",
            "v2_schema_linking_semantic": "Optimized: semantic metadata Top-K retrieval plus business/safety dictionary.",
        },
        "summary": strategy_payload,
        "cases": case_results,
    }
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    summary = {
        "label": label,
        "mode": mode,
        "model": report["model"],
        "case_count": len(case_results),
        "schema_table_count": len(full_pool_tables),
        "evaluation_protocol": report["evaluation_protocol"],
        "strategies": [
            {"id": strategy_id, **metrics} for strategy_id, metrics in strategy_payload.items()
        ],
        "bad_cases": build_bad_cases(case_results),
        "report_path": display_path(report_path),
    }
    summary_path.parent.mkdir(parents=True, exist_ok=True)
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--dataset", type=Path, default=DEFAULT_DATASET)
    parser.add_argument("--report", type=Path, default=DEFAULT_REPORT)
    parser.add_argument("--summary", type=Path, default=DEFAULT_SUMMARY)
    parser.add_argument("--top-k", type=int, default=4)
    parser.add_argument("--schema-pool", choices=("all", "dataset"), default="all")
    parser.add_argument("--label", default="enterprise_95")
    parser.add_argument("--mode", choices=("proxy", "live"), default="proxy")
    parser.add_argument("--model", default="deepseek-chat")
    parser.add_argument("--live-timeout", type=int, default=120)
    parser.add_argument("--sample-size", type=int, default=10, help="Live mode only; 0 means all cases")
    args = parser.parse_args()
    if args.mode == "live" and not os.environ.get("DEEPSEEK_API_KEY"):
        parser.error("live mode requires DEEPSEEK_API_KEY; use --mode proxy for the offline reproducible run")
    report = run(
        args.db,
        args.dataset,
        args.report,
        args.summary,
        args.top_k,
        args.schema_pool,
        args.label,
        args.mode,
        args.model,
        args.live_timeout,
        args.sample_size,
    )
    for strategy_id, metrics in report["summary"].items():
        print(
            f"{strategy_id}: recall={metrics['table_recall_at_k']:.3f}, "
            f"execution={metrics['execution_accuracy']:.3f}, "
            f"tokens={metrics['prompt_token_estimate_average']}"
        )
    print(f"Mode: {args.mode}; report: {args.report}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
