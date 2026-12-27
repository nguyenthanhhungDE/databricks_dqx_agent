"""
Test Cases routes: upload QA test-case CSVs + User Specification (US) reference
files (CSV or PDF user story), classify cases by mode, generate DQX rules,
and ask the AI to map unmatched cases.
"""
import io
import json
import os
import re

from flask import Blueprint, jsonify, request

from ..config import Config
from ..services.testcases import (
    parse_test_cases_csv, parse_us_csv, classify_cases,
    generate_rules, build_ai_prompt, normalize_us_fields,
)
from ..services.lakebase import LakebaseService
from ..services.databricks import databricks_service

testcases_bp = Blueprint('testcases', __name__, url_prefix='/api/test-cases')


def _user_email() -> str:
    email, _ = LakebaseService.get_user_oauth_credentials()
    return email


@testcases_bp.route('/upload', methods=['POST'])
def upload_test_cases():
    """Upload a QA test-cases CSV -> classify -> store in Lakebase."""
    if 'file' not in request.files:
        return jsonify({"error": "No file provided"}), 400

    file = request.files['file']
    table_name = (request.form.get('table_name') or '').strip()

    try:
        cases = parse_test_cases_csv(file)
    except Exception as e:
        return jsonify({"error": f"Failed to parse CSV: {e}"}), 400

    if not cases:
        return jsonify({"error": "No test cases found in CSV"}), 400

    cases = classify_cases(cases)

    summary = {"total": len(cases)}
    for c in cases:
        summary[c["category"]] = summary.get(c["category"], 0) + 1

    try:
        email = _user_email()
    except Exception as e:
        return jsonify({"error": str(e)}), 401

    result = LakebaseService.save_test_case_batch(
        file_name=file.filename, table_name=table_name, cases=cases, user_email=email
    )
    if not result.get("success"):
        return jsonify(result), 500

    return jsonify({
        "success": True,
        "batch_id": result["batch_id"],
        "summary": summary,
        "cases": cases,
    })


# Fixed built-in test case list (no CSV upload needed)
_DEFAULT_CASES_PATH = os.path.join(os.path.dirname(__file__), '..', 'default_test_cases.json')


@testcases_bp.route('/default', methods=['GET'])
def default_test_cases():
    """Return the built-in default test cases, classified like uploads, and
    save them as a batch so Generate Rules works without a CSV upload."""
    try:
        with open(_DEFAULT_CASES_PATH, encoding='utf-8') as f:
            base_cases = json.load(f)
    except Exception as e:
        return jsonify({"error": f"Failed to load default test cases: {e}"}), 500

    cases = classify_cases([dict(c) for c in base_cases])
    summary = {"total": len(cases)}
    for c in cases:
        summary[c["category"]] = summary.get(c["category"], 0) + 1

    batch_id = None
    try:
        email = _user_email()
        result = LakebaseService.save_test_case_batch(
            file_name="default_test_cases.json", table_name="", cases=cases, user_email=email
        )
        if result.get("success"):
            batch_id = result.get("batch_id")
    except Exception:
        batch_id = None

    return jsonify({"success": True, "batch_id": batch_id, "summary": summary, "cases": cases})


@testcases_bp.route('/batches', methods=['GET'])
def list_batches():
    """List recent test-case batches."""
    return jsonify(LakebaseService.list_test_case_batches())


@testcases_bp.route('/<batch_id>', methods=['GET'])
def get_batch(batch_id):
    """Get all cases of a batch."""
    return jsonify(LakebaseService.get_test_cases(batch_id))


@testcases_bp.route('/us', methods=['POST'])
def upload_us():
    """Upload a User Specification (US) reference CSV for a table."""
    if 'file' not in request.files:
        return jsonify({"error": "No file provided"}), 400

    file = request.files['file']
    table_name = (request.form.get('table_name') or '').strip()
    if not table_name:
        return jsonify({"error": "table_name is required"}), 400

    try:
        spec = parse_us_csv(file)
    except Exception as e:
        return jsonify({"error": f"Failed to parse US CSV: {e}"}), 400

    if not spec:
        return jsonify({"error": "No fields found in US CSV"}), 400

    try:
        email = _user_email()
    except Exception as e:
        return jsonify({"error": str(e)}), 401

    result = LakebaseService.save_us_spec(table_name, spec, email)
    if not result.get("success"):
        return jsonify(result), 500

    return jsonify({"success": True, "table_name": table_name,
                    "spec": spec, "total_fields": len(spec)})


@testcases_bp.route('/us/<path:table_name>', methods=['GET'])
def get_us(table_name):
    """Get the active US spec for a table."""
    result = LakebaseService.get_us_spec(table_name)
    if not result.get("success"):
        return jsonify(result), 500
    return jsonify(result)


# Schema for ai_extract over the parsed user-story document
_US_EXTRACT_SCHEMA = json.dumps({
    "fields": {
        "type": "array",
        "description": "List of data fields (table columns) defined in the user story",
        "items": {
            "type": "object",
            "properties": {
                "field_name": {"type": "string", "description": "Column or field name"},
                "data_type": {"type": "string", "description": "Data type such as int, string, date, decimal"},
                "mandatory": {"type": "string", "description": "Y if the field is mandatory or required or not null, otherwise N"},
                "pk": {"type": "string", "description": "Y if the field is a primary key, otherwise N"},
                "pii": {"type": "string", "description": "Y if the field contains PII and must be encrypted, otherwise N"},
                "description": {"type": "string", "description": "Field description if available"},
            },
        },
    }
})

_US_EXTRACT_INSTRUCTIONS = (
    "This is a user story or user specification document that defines the fields of a table. "
    "Extract every data field listed in field tables or field definitions. "
    "Use Y or N for mandatory, pk and pii. If a property is unknown use N or an empty string."
)


def _safe_filename(name: str) -> str:
    base = re.sub(r"[^A-Za-z0-9._-]", "_", name or "us.pdf")
    return base[-120:] if len(base) > 120 else base


@testcases_bp.route('/us-pdf', methods=['POST'])
def upload_us_pdf():
    """Upload a US user-story PDF (e.g. Confluence export) -> parse + AI extract
    the field table -> store as US spec, same as a CSV upload."""
    if 'file' not in request.files:
        return jsonify({"error": "No file provided"}), 400

    file = request.files['file']
    table_name = (request.form.get('table_name') or '').strip()
    if not table_name:
        return jsonify({"error": "table_name is required"}), 400

    filename = _safe_filename(file.filename or "us.pdf")
    if not filename.lower().endswith((".pdf", ".png", ".jpg", ".jpeg", ".docx")):
        return jsonify({"error": "File must be a PDF (or DOCX/PNG/JPG image)"}), 400

    data = file.read()
    if not data:
        return jsonify({"error": "Empty file"}), 400

    # 1. Save the document into the US volume (user OBO token does the write)
    volume_dir = Config.US_VOLUME_PATH.rstrip("/")
    volume_file = f"{volume_dir}/us_uploads/{filename}"
    try:
        client = databricks_service._get_client(use_user_token=True)
        client.files.upload(volume_file, io.BytesIO(data), overwrite=True)
    except Exception as e:
        return jsonify({"error": f"Failed to save file to volume {volume_file}: {e}"}), 500

    # 2. Parse document + extract fields in one SQL statement (serverless warehouse)
    schema_literal = _US_EXTRACT_SCHEMA.replace("'", "''")
    statement = (
        "WITH parsed AS ("
        "  SELECT ai_parse_document(content, MAP('version', '2.0')) AS parsed "
        f"  FROM READ_FILES('{volume_file}', format => 'binaryFile')"
        ") "
        "SELECT ai_extract(parsed, '" + schema_literal + "', "
        "MAP('version', '2.1', 'instructions', '" + _US_EXTRACT_INSTRUCTIONS + "')) AS fields "
        "FROM parsed"
    )
    try:
        result = databricks_service.execute_sql_with_schema(statement)
    except Exception as e:
        return jsonify({"error": f"AI document parsing failed: {e}"}), 500

    rows = result.get("rows") or []
    if not rows or not rows[0].get("fields"):
        return jsonify({"error": "Could not extract fields from the document "
                                  "(no parse result - check the file is a readable US document)"}), 422

    raw = rows[0]["fields"]
    if isinstance(raw, (str, bytes)):
        try:
            raw = json.loads(raw)
        except Exception:
            return jsonify({"error": "Unexpected AI extraction output format"}), 500

    # ai_extract v2.1 wraps output as {"response": {"fields": [...]}}
    if isinstance(raw, dict):
        raw = raw.get("response", raw)
        raw_fields = raw.get("fields") if isinstance(raw, dict) else raw
    else:
        raw_fields = raw

    fields = normalize_us_fields(raw_fields)
    if not fields:
        return jsonify({"error": "AI extracted no data fields from the document - "
                                  "does it contain a field/table definition?"}), 422

    # 3. Store as US spec (same table as CSV uploads)
    try:
        email = _user_email()
    except Exception as e:
        return jsonify({"error": str(e)}), 401

    save_result = LakebaseService.save_us_spec(table_name, fields, email)
    if not save_result.get("success"):
        return jsonify(save_result), 500

    return jsonify({
        "success": True,
        "table_name": table_name,
        "source_file": volume_file,
        "spec": fields,
        "total_fields": len(fields),
    })


@testcases_bp.route('/generate-rules', methods=['POST'])
def generate_rules_from_batch():
    """Generate DQX rules for a batch: auto cases -> rules, US -> findings."""
    data = request.json or {}
    batch_id = data.get('batch_id')
    table_name = (data.get('table_name') or '').strip()
    source_table = (data.get('source_table') or '').strip()
    pii_columns = (data.get('pii_columns') or '').strip()
    pii_cipher_regex = (data.get('pii_cipher_regex') or '').strip()

    if not batch_id or not table_name:
        return jsonify({"error": "Missing batch_id or table_name"}), 400

    cases_result = LakebaseService.get_test_cases(batch_id)
    if not cases_result.get("success"):
        return jsonify(cases_result), 500
    cases = cases_result["cases"]
    if not cases:
        return jsonify({"error": "Batch has no cases"}), 400

    # Optional stage filter: generate rules only for this stage's cases
    stage = (data.get('stage') or '').strip()
    if stage:
        cases = [c for c in cases if (c.get("stage") or "") == stage]
        if not cases:
            return jsonify({"error": f"No cases found for stage '{stage}'"}), 400

    # Active US spec for the table (optional but recommended)
    us_result = LakebaseService.get_us_spec(table_name)
    us_fields = (us_result.get("spec") or []) if us_result.get("success") else []

    # Actual table schema via SQL (DESCRIBE)
    try:
        desc = databricks_service.execute_sql_with_schema(
            f"DESCRIBE TABLE {table_name}"
        )
        table_schema = {}
        for row in desc.get("rows", []):
            col_name = row.get("col_name") or row.get("data_type")
            col_type = row.get("data_type")
            if col_name and col_type and not str(col_name).startswith("#"):
                table_schema[str(col_name)] = str(col_type)
    except Exception as e:
        return jsonify({"error": f"Failed to describe table {table_name}: {e}"}), 500

    result = generate_rules(
        cases=cases,
        us_fields=us_fields,
        table_schema=table_schema,
        table_name=table_name,
        source_table=source_table,
        pii_columns=pii_columns,
        pii_cipher_regex=pii_cipher_regex,
    )
    result["us_loaded"] = bool(us_fields)
    result["table_schema"] = table_schema
    result["stage"] = stage or "ALL"
    result["cases_used"] = len(cases)
    return jsonify(result)


@testcases_bp.route('/ai-map', methods=['POST'])
def ai_map_case():
    """Ask AI (generation job LLM) to map ONE test case to DQX rules."""
    data = request.json or {}
    case = data.get('case') or {}
    table_name = (data.get('table_name') or '').strip()

    if not case or not table_name:
        return jsonify({"error": "Missing case or table_name"}), 400

    prompt = build_ai_prompt(case, table_name)
    result = databricks_service.trigger_dq_job(table_name, prompt)
    if "error" in result:
        return jsonify(result), 500

    return jsonify({"success": True, "run_id": result["run_id"],
                    "poll_url": f"/api/status/{result['run_id']}"})
