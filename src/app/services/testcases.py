"""
Test Cases service: parse QA test-case CSVs, classify each case
(automatable / needs reference / manual), and generate DQX rules
from the automatable ones using an uploaded User Specification (US).

Classification is keyword-based (deterministic, verified on the company's
50-case suite). Cases that do not match any keyword fall back to 'manual'
and can be mapped individually via the 'Ask AI' button (generation job LLM).
"""
import csv
import io
import json
from typing import Any, Dict, List, Optional, Tuple

# ------------------------------------------------------------
# Keyword classification (first match wins, by Test Case name)
# ------------------------------------------------------------
AUTO_RULES = {
    "pk fields": "is_not_null(PK)",
    "mandatory fields": "is_not_null_and_not_empty(mandatory columns)",
    "duplicate data": "is_unique(PK)",
    "trim value": "sql_expression trim",
    "delete flag": "flag domain check (0/1)",
    "valid flag": "flag domain check (0/1)",
}

REF_RULES = {
    "field name": "Upload User Specification (US) -> auto schema compare",
    "the number of fields": "Upload User Specification (US) -> auto schema compare",
    "data type": "Upload User Specification (US) -> auto schema compare",
    "business logic": "Reference: mapping/transformation rules document",
    "row count reconciliation": "Provide source table -> auto row-count compare",
}

MANUAL_KEYWORDS = [
    "pii", "filters & slicers", "access control", "rls", "folder path",
    "file name", "database and", "target environment", "audit & logging", "audit",
]

# Test-case CSV columns we recognize (junk columns are dropped)
CASE_COLUMNS = ["n", "stage", "test_type", "test_case", "description", "expected"]

# User Specification CSV columns
US_COLUMNS = ["field_name", "data_type", "mandatory", "pk", "description"]

_TYPE_MAP = {
    "int": "integer", "integer": "integer", "bigint": "integer", "long": "integer",
    "smallint": "integer", "tinyint": "integer",
    "string": "string", "varchar": "string", "char": "string", "text": "string",
    "date": "date", "datetime": "timestamp", "timestamp": "timestamp",
    "double": "decimal", "float": "decimal", "decimal": "decimal", "numeric": "decimal",
    "boolean": "boolean", "bool": "boolean",
}


def norm_type(t: str) -> str:
    base = str(t or "").strip().lower().split("(")[0]
    return _TYPE_MAP.get(base, base)


def _clean(v) -> Optional[str]:
    if v is None:
        return None
    s = str(v).strip()
    return s if s else None


# ------------------------------------------------------------
# CSV parsing
# ------------------------------------------------------------
def parse_test_cases_csv(file_storage) -> List[Dict[str, Any]]:
    """Parse an uploaded QA test-cases CSV into normalized case dicts."""
    stream = io.StringIO(file_storage.read().decode("utf-8-sig"), newline="")
    reader = csv.DictReader(stream)

    # Map real header -> normalized key (case-insensitive, strip junk)
    header_map = {}
    for h in (reader.fieldnames or []):
        hl = str(h or "").strip().lower()
        if hl == "related requirement#" or hl == "stage":
            header_map[h] = "stage"
        elif hl == "n" or hl == "no" or hl == "case#":
            header_map[h] = "n"
        elif hl == "test type":
            header_map[h] = "test_type"
        elif hl == "test case":
            header_map[h] = "test_case"
        elif hl == "test description" or hl == "description":
            header_map[h] = "description"
        elif hl == "expected result" or hl == "expected":
            header_map[h] = "expected"

    cases = []
    for row in reader:
        c = {k: _clean(row.get(h)) for h, k in header_map.items()}
        if not c.get("test_case"):
            continue
        c["stage"] = c.get("stage") or "Unknown"
        c["test_type"] = c.get("test_type") or ""
        cases.append(c)
    return cases


def parse_us_csv(file_storage) -> List[Dict[str, Any]]:
    """Parse an uploaded User Specification CSV (field_name,data_type,mandatory,pk,description)."""
    stream = io.StringIO(file_storage.read().decode("utf-8-sig"), newline="")
    reader = csv.DictReader(stream)

    header_map = {}
    for h in (reader.fieldnames or []):
        hl = str(h or "").strip().lower()
        if hl in ("field_name", "field", "column_name", "column"):
            header_map[h] = "field_name"
        elif hl in ("data_type", "type", "datatype"):
            header_map[h] = "data_type"
        elif hl in ("mandatory", "required", "not_null"):
            header_map[h] = "mandatory"
        elif hl in ("pk", "primary_key", "primary key"):
            header_map[h] = "pk"
        elif hl in ("description", "desc"):
            header_map[h] = "description"
        elif hl in ("pii", "pii_flag", "is_pii"):
            header_map[h] = "pii"

    if "field_name" not in header_map.values():
        raise ValueError("US CSV must have a 'field_name' column (got headers: %s)"
                         % list(reader.fieldnames or []))

    fields = []
    for row in reader:
        name = _clean(row.get([h for h, k in header_map.items() if k == "field_name"][0]))
        if not name:
            continue
        get = lambda k: _clean(row.get([h for h, kk in header_map.items() if kk == k][0]))
        fields.append({
            "field_name": name,
            "data_type": norm_type(get("data_type") or "string"),
            "mandatory": (get("mandatory") or "n").strip().upper() in ("Y", "YES", "TRUE", "1"),
            "pk": (get("pk") or "n").strip().upper() in ("Y", "YES", "TRUE", "1"),
            "pii": (get("pii") or "n").strip().upper() in ("Y", "YES", "TRUE", "1"),
            "description": get("description") or "",
        })
    return fields


def _unwrap(v):
    """ai_extract v2.1 wraps each property as {"value": ...} - unwrap it."""
    if isinstance(v, dict) and "value" in v:
        return v.get("value")
    return v


def normalize_us_fields(raw_fields: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Normalize a list of raw field dicts (e.g. from AI extraction of a PDF US)
    into the same 5-column shape as parse_us_csv."""
    fields = []
    for raw in raw_fields or []:
        if not isinstance(raw, dict):
            continue
        name = _clean(_unwrap(raw.get("field_name")) or _unwrap(raw.get("name")))
        if not name:
            continue
        mand = str(_unwrap(raw.get("mandatory")) or _unwrap(raw.get("required")) or "n").strip().upper()
        pk = str(_unwrap(raw.get("pk")) or _unwrap(raw.get("primary_key")) or "n").strip().upper()
        pii = str(_unwrap(raw.get("pii")) or _unwrap(raw.get("is_pii")) or "n").strip().upper()
        fields.append({
            "field_name": name,
            "data_type": norm_type(_clean(_unwrap(raw.get("data_type"))) or "string"),
            "mandatory": mand in ("Y", "YES", "TRUE", "1"),
            "pk": pk in ("Y", "YES", "TRUE", "1"),
            "pii": pii in ("Y", "YES", "TRUE", "1"),
            "description": _clean(_unwrap(raw.get("description"))) or "",
        })
    return fields


# ------------------------------------------------------------
# Classification
# ------------------------------------------------------------
def classify_case(test_case: str, description: str = "") -> Dict[str, str]:
    """Classify one test case: category + action + dqx hint."""
    c = str(test_case or "").strip().lower()
    d = str(description or "").lower()

    for k, action in AUTO_RULES.items():
        if k in c:
            return {"category": "auto", "action": action}
    for k, action in REF_RULES.items():
        if k in c:
            return {"category": "needs_reference", "action": action}
    for k in MANUAL_KEYWORDS:
        if k in c or k in d:
            return {"category": "manual", "action": "Manual test (outside DQX)"}
    # No keyword matched -> candidate for 'Ask AI'
    return {"category": "unmatched", "action": "No keyword matched - use Ask AI"}


def classify_cases(cases: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    for c in cases:
        result = classify_case(c.get("test_case", ""), c.get("description", ""))
        c.update(result)
    return cases


# ------------------------------------------------------------
# Rule generation from classified cases + US + table schema
# ------------------------------------------------------------
def schema_findings(us_fields: List[Dict], table_schema: Dict[str, str]) -> List[Dict]:
    """Field name / count / data type findings: US vs actual table."""
    findings = []
    us_names = {f["field_name"] for f in us_fields}
    actual_names = set(table_schema)
    for f in us_fields:
        if f["field_name"] not in actual_names:
            findings.append({"case": "Field Name / Field count", "severity": "error",
                             "message": "Column '%s' is in the US but MISSING in the table" % f["field_name"]})
    for col in sorted(actual_names - us_names):
        findings.append({"case": "Field Name / Field count", "severity": "warn",
                         "message": "Column '%s' exists in the table but NOT in the US" % col})
    for f in us_fields:
        actual = table_schema.get(f["field_name"])
        if actual and norm_type(actual) != f["data_type"]:
            findings.append({"case": "Data type", "severity": "error",
                             "message": "Column '%s': US=%s vs table=%s" % (f["field_name"], f["data_type"], actual)})
    return findings


def generate_rules(cases: List[Dict], us_fields: List[Dict],
                   table_schema: Dict[str, str], table_name: str,
                   source_table: str = "", trim_check: bool = True,
                   pii_columns: str = "", pii_cipher_regex: str = "") -> Dict[str, Any]:
    """Generate DQX rules from automatable cases.

    Returns {rules, findings, unresolved}.
    """
    rules = []
    unresolved = []

    def _case_in(c, *names):
        tc = str(c.get("test_case", "")).strip().lower()
        return any(n in tc for n in names)

    cases_by_type = {}
    for c in cases:
        cases_by_type.setdefault(c.get("test_case", "").strip().lower(), []).append(c)

    # --- PK not null + unique (needs US pk flags, or flag columns present in table) ---
    pk_cols = [f["field_name"] for f in us_fields if f.get("pk") and f["field_name"] in table_schema] \
        if us_fields else []
    if any(_case_in(c, "pk fields") for c in cases) or any(_case_in(c, "duplicate data") for c in cases):
        if pk_cols:
            for col in pk_cols:
                rules.append({"criticality": "error", "check": {"function": "is_not_null", "arguments": {"column": col}}})
                rules.append({"criticality": "error", "check": {"function": "is_unique", "arguments": {"columns": [col]}}})
        else:
            unresolved.append({"issue": "PK columns unknown", "need": "Upload US with pk=Y flags"})

    # --- Mandatory fields ---
    mand_cols = [f["field_name"] for f in us_fields if f.get("mandatory") and f["field_name"] in table_schema] \
        if us_fields else []
    if any(_case_in(c, "mandatory fields") for c in cases):
        if mand_cols:
            for col in mand_cols:
                rules.append({"criticality": "error", "check": {"function": "is_not_null_and_not_empty", "arguments": {"column": col}}})
        else:
            unresolved.append({"issue": "Mandatory columns unknown", "need": "Upload US with mandatory=Y flags"})

    # --- Trim check ---
    if trim_check and any(_case_in(c, "trim value") for c in cases):
        string_cols = [c for c, t in table_schema.items() if norm_type(t) == "string"]
        for col in string_cols:
            rules.append({"criticality": "warn", "check": {"function": "sql_expression",
                        "arguments": {"expression": "%s = trim(%s)" % (col, col),
                                       "msg": "Column %s has leading/trailing spaces" % col}}})

    # --- Delete/Valid flag domain ---
    if any(_case_in(c, "delete flag", "valid flag") for c in cases):
        flag_cols = [c for c in table_schema if c.lower() in ("delete_flag", "valid_flag", "is_deleted", "is_active")]
        for col in flag_cols:
            rules.append({"criticality": "warn", "check": {"function": "sql_expression",
                        "arguments": {"expression": "%s IN ('0','1')" % col,
                                       "msg": "Flag %s must be 0 or 1" % col}}})
        if not flag_cols:
            unresolved.append({"issue": "No flag column found", "need": "Table must have delete_flag/valid_flag/is_deleted/is_active"})

    # --- Row count reconciliation ---
    if any(_case_in(c, "row count reconciliation") for c in cases):
        if source_table:
            rules.append({"criticality": "error", "check": {"function": "sql_expression",
                        "arguments": {
                            "expression": "(SELECT COUNT(*) FROM %s) = (SELECT COUNT(*) FROM %s)" % (source_table, table_name),
                            "msg": "Row count mismatch between %s and %s" % (source_table, table_name)}}})
        else:
            unresolved.append({"issue": "Row count reconciliation needs source table", "need": "Provide source_table"})

    findings = schema_findings(us_fields, table_schema) if us_fields else []

    # --- PII encryption rules: struct-encrypted cols are auto-checkable;
    #     string cols (modeling layer, decrypted by design) need a cipher regex or manual RLS test ---
    manual_pii = [c.strip() for c in str(pii_columns or "").split(",") if c.strip()]
    us_pii_cols = [str(f.get("field_name")) for f in (us_fields or []) if f.get("pii")]
    pii_requested = list(dict.fromkeys(manual_pii + us_pii_cols))
    pii_cols = [c for c in pii_requested if c in table_schema]
    pii_bad = [c for c in pii_requested if c not in table_schema]
    pii_struct_cols, pii_string_cols = [], []
    pii_rules = []
    safe_regex = str(pii_cipher_regex or "").replace("'", "")
    for col in pii_cols:
        t = str(table_schema[col]).lower()
        if "struct" in t or "cipher" in t:
            pii_struct_cols.append(col)
            expr = ("typeof(%s) = 'struct<version:int,keyid:string,ciphertext:string,iv:string>'"
                    " AND %s.keyId IS NOT NULL AND length(%s.cipherText) >= 20") % (col, col, col)
            pii_rules.append({"criticality": "error",
                              "check": {"function": "sql_expression",
                                        "arguments": {"expression": expr,
                                                      "msg": "PII column '%s' must be an encrypted struct with keyId + cipherText (US PII requirement)" % col}}})
        elif safe_regex:
            pii_string_cols.append(col)
            pii_rules.append({"criticality": "error",
                              "check": {"function": "sql_expression",
                                        "arguments": {"expression": "%s RLIKE '%s'" % (col, safe_regex),
                                                      "msg": "PII column '%s' must contain cipherText matching the encryption format" % col}}})
        else:
            pii_string_cols.append(col)
    rules.extend(pii_rules)

    # --- Per-case status: what happened to EVERY test case (not just rules) ---
    findings_by_case = {}
    for f in findings:
        findings_by_case.setdefault(f["case"], []).append(
            ("%s: %s" % (f["severity"].upper(), f["message"]))
        )

    flag_cols_all = [c for c in table_schema
                     if c.lower() in ("delete_flag", "valid_flag", "is_deleted", "is_active")]

    def _case_status(c: Dict[str, Any]) -> Dict[str, Any]:
        tc = str(c.get("test_case", "")).strip().lower()
        cat = c.get("category", "unmatched")
        if "pii" in tc:
            if not pii_requested:
                return {"disposition": "MANUAL",
                        "detail": "Thêm cột PII (Y/N) vào US CSV hoặc nhập PII columns ở form để tự sinh rule kiểm mã hóa"}
            parts, ok = [], True
            if pii_struct_cols:
                parts.append("RULE struct mã hóa: %s" % ", ".join(pii_struct_cols))
            if pii_string_cols:
                if safe_regex:
                    parts.append("RULE cipher-string (RLIKE): %s" % ", ".join(pii_string_cols))
                else:
                    ok = False
                    parts.append("string (modeling giải mã theo thiết kế?): %s — test RLS/decrypt tay, hoặc điền cipher regex" % ", ".join(pii_string_cols))
            if pii_bad:
                ok = False
                parts.append("không có trong bảng: %s" % ", ".join(pii_bad))
            return {"disposition": "RULE" if ok else "NEEDS_REFERENCE", "detail": "; ".join(parts)}
        if cat == "manual":
            return {"disposition": "MANUAL", "detail": "Kiểm tra thủ công (ngoài DQX)"}
        if cat == "unmatched":
            return {"disposition": "ASK_AI", "detail": "Không khớp từ khóa - dùng Ask AI"}
        if cat == "needs_reference":
            if any(k in tc for k in ("field name", "the number of fields")):
                msgs = findings_by_case.get("Field Name / Field count") or []
                return {"disposition": "SCHEMA_CHECK",
                        "detail": "; ".join(msgs) if msgs else "Khớp US - không lệch schema"}
            if "data type" in tc:
                msgs = findings_by_case.get("Data type") or []
                return {"disposition": "SCHEMA_CHECK",
                        "detail": "; ".join(msgs) if msgs else "Khớp US - không lệch schema"}
            if "business logic" in tc:
                return {"disposition": "NEEDS_REFERENCE",
                        "detail": "Cần tài liệu mapping/transformation rules"}
            if "row count reconciliation" in tc:
                if source_table:
                    return {"disposition": "RULE",
                            "detail": "So sánh COUNT(*) với %s" % source_table}
                return {"disposition": "UNRESOLVED", "detail": "Cần cung cấp source_table"}
        # auto
        if "pk fields" in tc or "duplicate data" in tc:
            if pk_cols:
                return {"disposition": "RULE",
                        "detail": "is_not_null + is_unique trên: %s" % ", ".join(pk_cols)}
            return {"disposition": "UNRESOLVED", "detail": "Không biết cột PK - cần US có pk=Y"}
        if "mandatory fields" in tc:
            if mand_cols:
                return {"disposition": "RULE",
                        "detail": "is_not_null_and_not_empty trên: %s" % ", ".join(mand_cols)}
            return {"disposition": "UNRESOLVED", "detail": "Không biết cột bắt buộc - cần US có mandatory=Y"}
        if "trim value" in tc:
            return {"disposition": "RULE", "detail": "Kiểm tra trim() trên các cột string"}
        if "delete flag" in tc or "valid flag" in tc:
            if flag_cols_all:
                return {"disposition": "RULE",
                        "detail": "Domain check 0/1 trên: %s" % ", ".join(flag_cols_all)}
            return {"disposition": "UNRESOLVED",
                    "detail": "Bảng không có cột delete_flag/valid_flag/is_deleted/is_active"}
        return {"disposition": "UNMATCHED", "detail": "Không khớp từ khóa"}

    case_statuses = []
    for c in cases:
        st = _case_status(c)
        st.update({"n": c.get("n"), "test_case": c.get("test_case"),
                   "category": c.get("category")})
        case_statuses.append(st)

    # --- Unified Result Table: mọi loại check (RULE / SCHEMA CHECK / NEEDS REFERENCE /
    #     UNRESOLVED / MANUAL) chuẩn hóa về cùng một cấu trúc dòng, bung chi tiết từng cột.
    #     Dòng RULE mang rule_index để client merge kết quả Validate (PASS/FAIL/WARN + violations). ---
    unified: List[Dict[str, Any]] = []

    def _urow(n, test_case, check_type, column, status, violations, detail,
              suggestion="", rule_index=None):
        unified.append({"n": n, "test_case": test_case, "check_type": check_type,
                        "column": column, "status": status, "violations": violations,
                        "detail": detail, "suggestion": suggestion,
                        "rule_index": rule_index})

    def _rule_meta(r):
        """Map 1 DQX rule về (test case, cột, mô tả) để đổ vào unified table."""
        chk = (r or {}).get("check") or {}
        fn = chk.get("function", "")
        arg = chk.get("arguments") or {}
        expr = str(arg.get("expression") or "")
        if fn == "is_not_null":
            return ("PK Fields", arg.get("column"), "is_not_null")
        if fn == "is_unique":
            cols = arg.get("columns") or []
            return ("Duplicate data", cols[0] if cols else None, "is_unique")
        if fn == "is_not_null_and_not_empty":
            return ("Mandatory Fields", arg.get("column"), "is_not_null_and_not_empty")
        if fn == "sql_expression":
            if "trim(" in expr:
                return ("Trim value", expr.split(" =")[0].strip(), "trim")
            if " IN ('0','1')" in expr:
                col = expr.split(" IN")[0].strip()
                return ("Delete flag" if col.lower() in ("delete_flag", "is_deleted")
                        else "Valid flag", col, "domain 0/1")
            if "SELECT COUNT(*)" in expr:
                return ("Row count reconciliation", "ALL TABLE", "COUNT(*) so sánh source vs target")
            if "typeof(" in expr or "RLIKE" in expr:
                col = expr.split(" typeof")[0].split(" RLIKE")[0].strip()
                return ("PII fields", col, "kiểm tra mã hóa PII")
        return ("Rule", arg.get("column"), fn)

    for idx, r in enumerate(rules):
        lbl, col, fn_desc = _rule_meta(r)
        arg = ((r.get("check") or {}).get("arguments") or {})
        detail = str(arg.get("expression") or fn_desc)
        _urow(None, lbl, "RULE", col, "RULE", None, detail,
              "Chạy Validate để lấy kết quả", rule_index=idx)

    rule_labels = {str(u["test_case"]).strip().lower()
                   for u in unified if u["check_type"] == "RULE"}

    for c in cases:
        n = c.get("n")
        tcase = str(c.get("test_case") or "")
        tc = tcase.strip().lower()
        if "pii" in tc:
            for col in pii_bad:
                _urow(n, tcase, "NEEDS REFERENCE", col, "NEEDS REFERENCE", None,
                      "Cột PII (US) không có trong bảng",
                      "Bổ sung cột vào bảng hoặc bỏ khỏi US")
            if not safe_regex:
                for col in pii_string_cols:
                    _urow(n, tcase, "NEEDS REFERENCE", col, "NEEDS REFERENCE", None,
                          "Cột string (modeling giải mã theo thiết kế) - chưa có cipher regex",
                          "Điền cipher regex để sinh rule, hoặc test RLS/decrypt tay")
            if not pii_requested:
                _urow(n, tcase, "MANUAL", "ALL TABLE", "MANUAL", None,
                      "Chưa có nguồn PII",
                      "Thêm cột PII (Y/N) vào US hoặc nhập PII columns")
            continue
        if tc in rule_labels:
            continue  # đã được đại diện bởi các dòng RULE ở trên
        if "field name" in tc:
            if us_fields:
                us_names = [f["field_name"] for f in us_fields]
                for fname in us_names:
                    ok = fname in table_schema
                    _urow(n, tcase, "SCHEMA CHECK", fname,
                          "PASS" if ok else "FAIL", 0 if ok else 1,
                          "Expected: cột có trong bảng | Actual: %s" % ("có" if ok else "MISSING"),
                          "" if ok else "Thêm cột vào bảng hoặc bỏ khỏi US")
                for col in sorted(set(table_schema) - set(us_names)):
                    _urow(n, tcase, "SCHEMA CHECK", col, "WARN", 1,
                          "Cột có trong bảng nhưng không có trong US",
                          "Cập nhật US hoặc bỏ cột thừa")
            else:
                _urow(n, tcase, "NEEDS REFERENCE", "ALL TABLE", "NEEDS REFERENCE", None,
                      "Chưa có US cho bảng này", "Upload US CSV/PDF cho bảng")
            continue
        if "the number of fields" in tc:
            if us_fields:
                exp, act = len(us_fields), len(table_schema)
                _urow(n, tcase, "SCHEMA CHECK", "ALL TABLE",
                      "PASS" if exp == act else "FAIL", abs(exp - act),
                      "Expected: %d cột (US) | Actual: %d cột (bảng)" % (exp, act),
                      "Đối chiếu danh sách cột giữa US và bảng")
            else:
                _urow(n, tcase, "NEEDS REFERENCE", "ALL TABLE", "NEEDS REFERENCE", None,
                      "Chưa có US cho bảng này", "Upload US CSV/PDF cho bảng")
            continue
        if "data type" in tc:
            if us_fields:
                for f in us_fields:
                    fname = f["field_name"]
                    if fname not in table_schema:
                        continue  # đã FAIL ở phần Field Name
                    exp = f.get("data_type") or "string"
                    act = norm_type(table_schema[fname])
                    ok = exp == act
                    _urow(n, tcase, "SCHEMA CHECK", fname,
                          "PASS" if ok else "FAIL", 0 if ok else 1,
                          "Expected: %s | Actual: %s" % (exp, act),
                          "" if ok else "ALTER TABLE đổi kiểu cột hoặc sửa US")
            else:
                _urow(n, tcase, "NEEDS REFERENCE", "ALL TABLE", "NEEDS REFERENCE", None,
                      "Chưa có US cho bảng này", "Upload US CSV/PDF cho bảng")
            continue
        st = _case_status(c)
        disp = st["disposition"].replace("_", " ")
        sug = {"UNRESOLVED": "Bổ sung thông tin: US flags (pk/mandatory), source_table, hoặc cột cần thiết",
               "NEEDS REFERENCE": "Cung cấp tài liệu tham chiếu (mapping doc, US, source table)",
               "MANUAL": "Test thủ công ngoài DQX",
               "ASK AI": "Dùng nút Ask AI để AI sinh rule cho case này",
               "UNMATCHED": "Dùng Ask AI"}
        _urow(n, tcase, disp, "ALL TABLE", disp, None, st["detail"],
              sug.get(st["disposition"], ""))

    return {"rules": rules, "findings": findings, "unresolved": unresolved,
            "case_statuses": case_statuses, "unified_results": unified,
            "table_name": table_name}


def build_ai_prompt(case: Dict[str, Any], table_name: str) -> str:
    """Build the generation-job prompt for a single unmatched test case (Ask AI)."""
    return (
        "Generate Databricks DQX data quality rules for ONE QA test case.\n"
        "Table: %s\n"
        "Test case: %s\n"
        "Test description: %s\n"
        "Expected result: %s\n"
        "Return rules in DQX metadata format like: "
        '{"criticality": "error", "check": {"function": "...", "arguments": {...}}}'
        "If the case cannot be expressed as a data quality rule on this table, return an empty list."
    ) % (
        table_name,
        case.get("test_case") or "",
        case.get("description") or "",
        case.get("expected") or "",
    )
