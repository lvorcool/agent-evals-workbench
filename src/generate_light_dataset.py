#!/usr/bin/env python3
"""Generate the lightweight three-table reference benchmark."""
from __future__ import annotations

import argparse
import json
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DB = ROOT / "data" / "enterprise_95.db"
DEFAULT_OUTPUT = ROOT / "data" / "golden_dataset_3.json"

CASES = [
    ("L3-001", "统计各行业公司数量和员工总数。", ["company_profile"], "SELECT industry_name, COUNT(*) AS companies, SUM(employee_count) AS employees FROM company_profile GROUP BY industry_name ORDER BY companies DESC"),
    ("L3-002", "列出2024年报净利润Top10公司。", ["company_profile", "income_statement"], "SELECT c.company_short_name_cn AS company, i.net_profit FROM income_statement i JOIN company_profile c ON c.security_code=i.security_code WHERE i.reporting_period='2024年报' ORDER BY i.net_profit DESC LIMIT 10"),
    ("L3-003", "列出2024年报营业收入Top10公司。", ["company_profile", "income_statement"], "SELECT c.company_short_name_cn AS company, i.total_operating_revenue FROM income_statement i JOIN company_profile c ON c.security_code=i.security_code WHERE i.reporting_period='2024年报' ORDER BY i.total_operating_revenue DESC LIMIT 10"),
    ("L3-004", "按2024年报ROE排名前10公司。", ["company_profile", "financial_indicator"], "SELECT c.company_short_name_cn AS company, f.return_on_equity_pct FROM financial_indicator f JOIN company_profile c ON c.security_code=f.security_code WHERE f.reporting_period='2024年报' ORDER BY f.return_on_equity_pct DESC LIMIT 10"),
    ("L3-005", "按2024年报净利率排名前10公司。", ["company_profile", "financial_indicator"], "SELECT c.company_short_name_cn AS company, f.net_profit_margin_pct FROM financial_indicator f JOIN company_profile c ON c.security_code=f.security_code WHERE f.reporting_period='2024年报' ORDER BY f.net_profit_margin_pct DESC LIMIT 10"),
    ("L3-006", "按2024年报资产负债率降序输出前10公司。", ["company_profile", "financial_indicator"], "SELECT c.company_short_name_cn AS company, f.debt_to_asset_ratio_pct FROM financial_indicator f JOIN company_profile c ON c.security_code=f.security_code WHERE f.reporting_period='2024年报' ORDER BY f.debt_to_asset_ratio_pct DESC LIMIT 10"),
    ("L3-007", "消歧利润表营业收入与指标表营业收入并计算差异。", ["company_profile", "income_statement", "financial_indicator"], "SELECT c.company_short_name_cn AS company, i.operating_revenue AS income_statement_revenue, f.operating_revenue_cny AS indicator_revenue, i.operating_revenue-f.operating_revenue_cny AS revenue_gap FROM company_profile c JOIN income_statement i ON i.security_code=c.security_code JOIN financial_indicator f ON f.security_code=i.security_code AND f.reporting_period=i.reporting_period WHERE i.reporting_period='2024年报' ORDER BY ABS(i.operating_revenue-f.operating_revenue_cny) DESC LIMIT 10"),
    ("L3-008", "统计管理层人数最多的行业。", ["company_profile"], "SELECT industry_name, SUM(management_headcount) AS management_headcount FROM company_profile GROUP BY industry_name ORDER BY management_headcount DESC"),
]

def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    args = parser.parse_args()
    connection = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    cases = []
    try:
        for case_id, question, required, sql in CASES:
            cursor = connection.execute(sql)
            rows = cursor.fetchall()
            if not rows:
                raise RuntimeError(f"{case_id}: empty result")
            cases.append({
                "id": case_id,
                "question": question,
                "category": "lightweight_reference",
                "difficulty": "easy",
                "required_tables": required,
                "gold_sql": sql,
                "expected_behavior": "execute",
                "validation": {"row_count": len(rows), "columns": [d[0] for d in cursor.description], "read_only": True, "status": "pass"},
            })
    finally:
        connection.close()
    payload = {"dataset": "lightweight_3", "database": args.db.name, "case_count": len(cases), "validation_mode": "sqlite_read_only", "all_gold_sql_nonempty": True, "cases": cases}
    args.output.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"Validated {len(cases)} lightweight cases; wrote {args.output}")
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
