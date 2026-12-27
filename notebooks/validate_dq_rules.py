# Databricks notebook source
# MAGIC %md
# MAGIC # DQ Rule Validation
# MAGIC Validate data quality rules against a table and return summary results.
# MAGIC
# MAGIC **Note:** The `databricks-labs-dqx` library is installed via job environment dependencies.

# COMMAND ----------

# Get parameters
dbutils.widgets.text("table_name", "", "Table Name")
dbutils.widgets.text("rules", "[]", "Rules JSON")

table_name = dbutils.widgets.get("table_name")
rules_json = dbutils.widgets.get("rules")

# COMMAND ----------

import json
from datetime import datetime
from databricks.sdk import WorkspaceClient
from databricks.labs.dqx.engine import DQEngine

# Parse rules from JSON
try:
    rules = json.loads(rules_json)
except json.JSONDecodeError as e:
    dbutils.notebook.exit(json.dumps({
        "success": False,
        "error": f"Invalid rules JSON: {str(e)}"
    }))

if not rules:
    dbutils.notebook.exit(json.dumps({
        "success": False,
        "error": "No rules provided"
    }))

print(f"Validating {len(rules)} rules against table: {table_name}")

# COMMAND ----------

# Load the table data
try:
    df = spark.table(table_name)
    total_rows = df.count()
    print(f"Loaded {total_rows} rows from {table_name}")
except Exception as e:
    dbutils.notebook.exit(json.dumps({
        "success": False,
        "error": f"Failed to load table: {str(e)}"
    }))

# COMMAND ----------

# Initialize DQ Engine and apply checks
ws = WorkspaceClient()
dq_engine = DQEngine(ws)

# Apply checks and split into valid/invalid DataFrames
try:
    valid_df, invalid_df = dq_engine.apply_checks_by_metadata_and_split(df, rules)

    valid_count = valid_df.count()
    invalid_count = invalid_df.count()

    print(f"Valid rows: {valid_count}")
    print(f"Invalid rows: {invalid_count}")
except Exception as e:
    dbutils.notebook.exit(json.dumps({
        "success": False,
        "error": f"Failed to apply checks: {str(e)}"
    }))

# COMMAND ----------

# Analyze rule-by-rule results
# DQX does not reliably name _error/_warning entries by the check function name,
# so we apply EACH rule individually to count its violations accurately.
from pyspark.sql import functions as F

rule_results = []

for idx, rule in enumerate(rules):
    check_info = rule.get("check", {})
    func_name = check_info.get("function", "unknown")
    args = check_info.get("arguments", {})
    criticality = rule.get("criticality", "error")

    # Get column name from various possible field names
    column = args.get("column") or args.get("col_name") or \
             (args.get("columns", [None])[0] if args.get("columns") else None) or \
             (args.get("col_names", [None])[0] if args.get("col_names") else None) or "-"

    violation_count = 0
    status = "pass"
    sample_failed = []

    try:
        # Apply this single rule to get its annotated DataFrame
        single_df = dq_engine.apply_checks_by_metadata(df, [rule])

        if criticality.lower() == "error":
            if "_errors" in single_df.columns:
                violation_count = single_df.filter(F.size("_errors") > 0).count()
        else:
            if "_warnings" in single_df.columns:
                violation_count = single_df.filter(F.size("_warnings") > 0).count()

        if violation_count > 0:
            status = "fail" if criticality.lower() == "error" else "warn"

        # Collect up to 5 sample violating rows for evidence / debugging
        if violation_count > 0:
            flag_col = "_errors" if criticality.lower() == "error" else "_warnings"
            if flag_col in single_df.columns:
                for row in single_df.filter(F.size(flag_col) > 0).limit(5).collect():
                    d = {k: v for k, v in row.asDict().items() if k not in ("_errors", "_warnings")}
                    row_data = json.dumps({k: str(v)[:120] for k, v in list(d.items())[:10]}, ensure_ascii=False, default=str)
                    key_val = str(d.get(str(column), "-")) if column != "-" else "-"
                    sample_failed.append({"row_key": key_val, "row_data": row_data})

    except Exception as e:
        print(f"Warning: Could not count violations for {func_name}: {e}")

    # Human-readable explanation: what this rule checks and why it failed
    args_expr = args.get("expression") or ""
    rule_msg = args.get("msg") or ""
    if func_name == "sql_expression":
        rule_desc = rule_msg or args_expr
    else:
        col_disp = str(column)
        rule_desc = {
            "is_not_null": f"cột '{col_disp}' không được NULL",
            "is_unique": f"cột '{col_disp}' không được trùng giá trị",
            "is_not_null_and_not_empty": f"cột '{col_disp}' không được rỗng/NULL",
        }.get(func_name, func_name)

    if status == "pass":
        reason = f"OK - 0/{total_rows} rows vi phạm ({rule_desc})"
    else:
        label = "rows vi phạm cảnh báo" if criticality.lower() != "error" else "rows vi phạm"
        reason = f"{violation_count}/{total_rows} {label}: {rule_desc}"
        if args_expr:
            reason += f" | biểu thức: {args_expr}"

    if status == "pass":
        suggestion = ""
    else:
        suggestion = {
            "is_not_null": f"Kiểm tra nguồn: cột '{column}' đang nhận NULL từ bước ingest/mapping; thêm giá trị mặc định hoặc loại các row này khỏi phạm vi check nếu hợp lệ.",
            "is_unique": f"Có giá trị trùng ở cột '{column}': kiểm tra logic sinh id/dedup ở bước trước, hoặc xác nhận lại cột PK đúng chưa.",
            "is_not_null_and_not_empty": f"Cột '{column}' có giá trị rỗng: kiểm tra trim khi ingest, nguồn thiếu dữ liệu, hoặc ràng buộc bắt buộc nhập.",
            "is_in_range": f"Giá trị ngoài khoảng cho phép: kiểm tra đơn vị/đầu vào của cột '{column}' hoặc cập nhật lại khoảng trong rule.",
            "is_in_list": "Giá trị không thuộc danh sách cho phép: kiểm tra mapping value hoặc cập nhật danh sách trong rule.",
            "matches_regex": "Định dạng sai: kiểm tra chuẩn hóa dữ liệu (phone/email/date) trước khi nạp.",
        }.get(func_name, "Xem các row vi phạm (bảng failed_records) để xác định lỗi dữ liệu hay lỗi logic.")

    rule_results.append({
        "rule_name": func_name,
        "column": str(column),
        "criticality": criticality,
        "status": status,
        "violation_count": violation_count,
        "expression": args_expr,
        "details": f"Checked {func_name} on column '{column}'",
        "reason": reason,
        "suggestion": suggestion,
        "sample_failed": sample_failed
    })

# COMMAND ----------

# Calculate summary statistics
passed = sum(1 for r in rule_results if r["status"] == "pass")
failed = sum(1 for r in rule_results if r["status"] == "fail")
warnings = sum(1 for r in rule_results if r["status"] == "warn")

# Build output
output = {
    "success": True,
    "table_name": table_name,
    "validated_at": datetime.now().isoformat(),
    "total_rules": len(rules),
    "passed": passed,
    "failed": failed,
    "warnings": warnings,
    "total_rows": total_rows,
    "valid_rows": valid_count,
    "invalid_rows": invalid_count,
    "pass_rate": round((valid_count / total_rows * 100), 2) if total_rows > 0 else 0,
    "rule_results": rule_results
}

# Persist evidence: CSV files in Volume + rows in UC tables (best-effort, never fail the run)
run_id = ""
try:
    ctx = json.loads(dbutils.notebook.entry_point.getDbutils().notebook().getContext().toJson())
    tags = ctx.get("tags", {})
    run_id = tags.get("jobRunId") or tags.get("idInJob") or ""
except Exception:
    pass
run_id = run_id or f"val_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
run_time = datetime.now()

REPORT_VOLUME = "/Volumes/workspace/demo/us_specs/validate_reports"
evidence_base = f"{REPORT_VOLUME}/{table_name.replace('.', '_')}_{run_id}"
csv_rules_path = ""
csv_failed_path = ""
saved_to_table = False
save_errors = []

# Flatten failed rows for table/CSV
failed_flat = []
for r in rule_results:
    for s in r.get("sample_failed", []):
        failed_flat.append({
            "run_id": run_id, "run_time": run_time, "table_name": table_name,
            "rule_name": r["rule_name"], "column_name": r["column"],
            "criticality": r["criticality"], "row_key": s["row_key"],
            "row_data": s["row_data"], "suggestion": r.get("suggestion", "")
        })

# Option 1: CSV evidence in UC Volume (single-file CSVs via pandas)
try:
    import pandas as pd
    import os
    os.makedirs(REPORT_VOLUME, exist_ok=True)
    cols = ["rule_name", "column", "criticality", "status", "violation_count", "reason", "suggestion"]
    pd.DataFrame([{c: str(r.get(c, "")) for c in cols} for r in rule_results]).to_csv(evidence_base + "_rules.csv", index=False, encoding="utf-8-sig")
    csv_rules_path = evidence_base + "_rules.csv"
    if failed_flat:
        pd.DataFrame(failed_flat).to_csv(evidence_base + "_failed_rows.csv", index=False, encoding="utf-8-sig")
        csv_failed_path = evidence_base + "_failed_rows.csv"
    print(f"Evidence CSV: {csv_rules_path}")
except Exception as e:
    save_errors.append(f"CSV: {e}")

# Option 2: UC tables
try:
    summary_row = [{
        "run_id": run_id, "run_time": run_time, "table_name": table_name,
        "total_rules": len(rules), "passed": passed, "failed": failed,
        "warnings": warnings, "total_rows": total_rows, "valid_rows": valid_count,
        "invalid_rows": invalid_count,
        "pass_rate": round((valid_count / total_rows * 100), 2) if total_rows > 0 else 0,
        "csv_evidence_path": csv_rules_path
    }]
    spark.createDataFrame(summary_row).write.mode("append").saveAsTable("workspace.dqx_reports.validation_runs")
    if failed_flat:
        spark.createDataFrame(failed_flat).write.mode("append").saveAsTable("workspace.dqx_reports.failed_records")
    saved_to_table = True
    print("Saved to workspace.dqx_reports.validation_runs / failed_records")
except Exception as e:
    save_errors.append(f"UC table: {e}")

output["run_id"] = run_id
output["csv_evidence"] = {"rules_csv": csv_rules_path, "failed_rows_csv": csv_failed_path}
output["saved_to_table"] = saved_to_table
output["save_errors"] = save_errors

print(f"\n=== Validation Summary ===")
print(f"Total Rules: {len(rules)}")
print(f"Passed: {passed}, Failed: {failed}, Warnings: {warnings}")
print(f"Valid Rows: {valid_count}/{total_rows} ({output['pass_rate']}%)")

# COMMAND ----------

# Return result
dbutils.notebook.exit(json.dumps(output, default=str))