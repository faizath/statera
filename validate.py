#!/usr/bin/env python3
"""Strict standalone output.csv contract validator enforcing every rule in orchestrate-spec.md §5.2."""

from __future__ import annotations

import argparse
import csv
import json
import sys
from decimal import Decimal, InvalidOperation
from pathlib import Path

CODE_ROOT = Path(__file__).resolve().parent
if str(CODE_ROOT) not in sys.path:
    sys.path.insert(0, str(CODE_ROOT))

from campaign_agent.config import resolve_dataset_dir
from campaign_agent.dossier import DatasetStore
from campaign_agent.policy_compiler import compile_and_verify_dataset, load_marketing_requests
from campaign_agent.schemas import ComparisonStatus, MetricStatus, SecondaryOperator
from campaign_agent.writer import OUTPUT_HEADERS


JSON_COLUMNS = (
    "allocations_json",
    "decision_metrics_json",
    "creative_recommendations_json",
    "comparisons_json",
    "evidence_refs_json",
)


def validate_output_csv(
    output_path: Path,
    requests_csv: Path,
    dataset_dir: Path,
) -> tuple[bool, list[str], dict[str, int]]:
    """Strictly validate output.csv against requests CSV and all 8 SQLite tables; returns (passed, errors, stats)."""
    errors: list[str] = []

    if not output_path.is_file():
        return False, [f"Output CSV not found: {output_path}"], {}

    # Check UTF-8 & LF line endings
    raw_bytes = output_path.read_bytes()
    try:
        raw_text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        return False, [f"Output CSV is not valid UTF-8: {exc}"], {}
    if "\r\n" in raw_text or "\r" in raw_text:
        errors.append("Output CSV contains CR (\\r) line endings; LF (\\n) only is required.")

    requests = load_marketing_requests(requests_csv)
    briefs = compile_and_verify_dataset(dataset_dir, requests=requests, verify_media_files=False)
    store = DatasetStore(dataset_dir, briefs)
    req_map = {r.case_id: r for r in requests}
    expected_ids = [r.case_id for r in requests]

    with output_path.open("r", encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        if list(reader.fieldnames or []) != OUTPUT_HEADERS:
            errors.append(f"Header mismatch: got {reader.fieldnames}, expected {OUTPUT_HEADERS}")
            return False, errors, {}
        rows = list(reader)

    actual_ids = [r["case_id"] for r in rows]
    if len(rows) != len(expected_ids):
        errors.append(f"Row count mismatch: got {len(rows)}, expected {len(expected_ids)}.")
    if len(set(actual_ids)) != len(actual_ids):
        errors.append("Duplicate case_id rows found in output.csv.")
    missing_ids = set(expected_ids) - set(actual_ids)
    extra_ids = set(actual_ids) - set(expected_ids)
    if missing_ids:
        errors.append(f"Missing {len(missing_ids)} case_id(s): {sorted(missing_ids)[:10]}")
    if extra_ids:
        errors.append(f"Unexpected extra {len(extra_ids)} case_id(s): {sorted(extra_ids)[:10]}")
    if actual_ids != expected_ids and not missing_ids and not extra_ids:
        errors.append("Row order does not match marketing_requests.csv exact case_id order.")

    valid_statuses = {e.value for e in MetricStatus}
    valid_ops = {e.value for e in SecondaryOperator}
    stats = {
        "rows_checked": 0,
        "total_allocations": 0,
        "total_decision_metrics": 0,
        "total_creative_recs": 0,
        "total_comparisons": 0,
        "total_evidence_refs": 0,
    }

    for row in rows:
        cid = row["case_id"]
        if cid not in req_map:
            continue
        req = req_map[cid]
        dos = store.build_case_dossier(req)
        stats["rows_checked"] += 1

        # Parse & verify compact single-line JSON arrays
        parsed: dict[str, list] = {}
        row_json_ok = True
        for col in JSON_COLUMNS:
            cell = row[col]
            if "\n" in cell or "\r" in cell:
                errors.append(f"[{cid}] {col} contains embedded newlines (must be single-line JSON).")
            try:
                val = json.loads(cell)
            except json.JSONDecodeError as exc:
                errors.append(f"[{cid}] {col} is invalid JSON: {exc}")
                row_json_ok = False
                continue
            if not isinstance(val, list):
                errors.append(f"[{cid}] {col} must be a JSON array, got {type(val).__name__}.")
                row_json_ok = False
                continue
            parsed[col] = val
        if not row_json_ok:
            continue

        # Budget & unallocated check
        try:
            unalloc = Decimal(str(row["unallocated_budget_usd"]).strip())
        except InvalidOperation:
            errors.append(f"[{cid}] invalid unallocated_budget_usd={row['unallocated_budget_usd']!r}.")
            continue
        if unalloc < 0:
            errors.append(f"[{cid}] negative unallocated_budget_usd={unalloc}.")

        eligible_sids = {s["scope_id"] for s in dos.eligible_scopes}
        scope_sums: dict[str, Decimal] = {}
        total_alloc = Decimal("0")

        for a in parsed["allocations_json"]:
            stats["total_allocations"] += 1
            if not isinstance(a, dict) or "ad_variant_id" not in a or "scope" not in a or "allocation_usd" not in a:
                errors.append(f"[{cid}] malformed allocation object: {a}")
                continue
            aid = a["ad_variant_id"]
            sid = (a["scope"] or {}).get("scope_id") if isinstance(a["scope"], dict) else None
            amt = Decimal(str(a["allocation_usd"]))
            if amt <= 0:
                errors.append(f"[{cid}] allocation_usd must be > 0 for ({aid}, {sid}).")
            if sid not in eligible_sids:
                errors.append(f"[{cid}] allocated scope {sid!r} is ineligible or not in case.")
            ad_rec = dos.ads.get(aid) or store.get_ad(aid)
            if ad_rec is None or ad_rec.ad_source != "campaign" or ad_rec.campaign_id != req.campaign_id:
                errors.append(f"[{cid}] allocated ad {aid!r} is not an eligible campaign ad for {req.campaign_id}.")
            lim = dos.governing_ad_limits.get((sid, aid))
            if lim is not None:
                if lim["remaining_capacity"] is not None and int(lim["remaining_capacity"]) == 0:
                    errors.append(f"[{cid}] allocated ({aid}, {sid}) violates remaining_capacity=0 ({lim['limit_id']}).")
                if lim["max_spend_usd"] is not None and amt > Decimal(str(lim["max_spend_usd"])) + Decimal("0.001"):
                    errors.append(
                        f"[{cid}] allocation ${amt} for ({aid}, {sid}) exceeds active ad limit ${lim['max_spend_usd']} ({lim['limit_id']})."
                    )
            total_alloc += amt
            if sid:
                scope_sums[sid] = scope_sums.get(sid, Decimal("0")) + amt

        for sid, ssum in scope_sums.items():
            sc = dos.scope_by_id(sid)
            if sc and sc["max_spend_usd"] is not None and ssum > Decimal(str(sc["max_spend_usd"])) + Decimal("0.001"):
                errors.append(f"[{cid}] scope {sid} total ${ssum} exceeds scope cap ${sc['max_spend_usd']}.")

        if abs((total_alloc + unalloc) - req.budget_usd) > Decimal("0.001"):
            errors.append(f"[{cid}] budget conservation failed: alloc={total_alloc} + unalloc={unalloc} != {req.budget_usd}.")

        # Decision metrics checks
        for dm in parsed["decision_metrics_json"]:
            stats["total_decision_metrics"] += 1
            p = dm.get("primary") or {}
            s = dm.get("secondary") or {}
            if p.get("status") not in valid_statuses:
                errors.append(f"[{cid}] invalid primary.status={p.get('status')!r}.")
            if s.get("status") not in valid_statuses:
                errors.append(f"[{cid}] invalid secondary.status={s.get('status')!r}.")
            if s.get("operator") not in valid_ops:
                errors.append(f"[{cid}] invalid secondary.operator={s.get('operator')!r}.")
            if p.get("status") in ("pending", "unavailable") and p.get("value") is not None:
                errors.append(f"[{cid}] primary.value must be null when status={p.get('status')}.")
            if s.get("status") in ("pending", "unavailable") and s.get("value") is not None:
                errors.append(f"[{cid}] secondary.value must be null when status={s.get('status')}.")

        # Creative recommendations checks
        for cr in parsed["creative_recommendations_json"]:
            stats["total_creative_recs"] += 1
            if not isinstance(cr, dict) or not cr.get("element") or not cr.get("proposed_change"):
                errors.append(f"[{cid}] creative recommendation missing element or proposed_change.")
            if cr.get("source_id"):
                rec_type, rec_date = store.lookup_source_record_date(str(cr["source_id"]))
                if rec_type is None:
                    errors.append(f"[{cid}] creative_rec source_id {cr['source_id']!r} does not exist.")
                elif rec_date and rec_date > req.as_of:
                    errors.append(f"[{cid}] creative_rec source_id {cr['source_id']!r} violates cutoff ({rec_date} > {req.as_of}).")

        # Comparisons checks
        for comp in parsed["comparisons_json"]:
            stats["total_comparisons"] += 1
            st = comp.get("status")
            if st not in (ComparisonStatus.ANALYZED.value, ComparisonStatus.PROPOSED.value):
                errors.append(f"[{cid}] invalid comparison status={st!r}.")
            for lst_k in ("arms", "varied", "held_fixed"):
                v = comp.get(lst_k)
                if not isinstance(v, list) or not v or not all(isinstance(x, str) and x.strip() for x in v):
                    errors.append(f"[{cid}] comparison.{lst_k} must be a non-empty list of strings.")
            if st == "analyzed":
                comp_id = comp.get("comparison_id")
                if not comp_id or comp_id not in dos.ab_tests:
                    errors.append(f"[{cid}] analyzed comparison_id={comp_id!r} not admissible for {cid}.")
                if not (comp.get("finding") or "").strip():
                    errors.append(f"[{cid}] analyzed comparison missing finding.")
            elif st == "proposed":
                if comp.get("comparison_id") is not None:
                    errors.append(f"[{cid}] proposed comparison must have comparison_id=null.")
                if not (comp.get("decision_rule") or "").strip():
                    errors.append(f"[{cid}] proposed comparison missing decision_rule.")
                if comp.get("available_for_test_usd") is not None:
                    if abs(Decimal(str(comp["available_for_test_usd"])) - unalloc) > Decimal("0.01"):
                        errors.append(f"[{cid}] available_for_test_usd != unallocated_budget_usd.")
                if (
                    comp.get("estimated_cost_usd") is not None
                    and comp.get("available_for_test_usd") is not None
                    and comp.get("fits_budget") is not None
                ):
                    exp_fit = Decimal(str(comp["available_for_test_usd"])) >= Decimal(str(comp["estimated_cost_usd"]))
                    if bool(comp["fits_budget"]) != exp_fit:
                        errors.append(f"[{cid}] fits_budget contradicts available vs estimated test cost.")

        # Evidence refs temporal & ID admissibility checks
        if not parsed["evidence_refs_json"]:
            errors.append(f"[{cid}] evidence_refs_json is empty.")
        for ref in parsed["evidence_refs_json"]:
            stats["total_evidence_refs"] += 1
            sid_ref = str((ref or {}).get("source_id", "")).strip()
            if not sid_ref:
                errors.append(f"[{cid}] evidence_refs contains empty source_id.")
                continue
            rec_type, rec_date = store.lookup_source_record_date(sid_ref)
            if rec_type is None:
                errors.append(f"[{cid}] evidence_refs source_id {sid_ref!r} does not exist in dataset.")
            elif rec_date and rec_date > req.as_of:
                errors.append(f"[{cid}] TEMPORAL LEAKAGE: source_id {sid_ref!r} has date {rec_date} > as_of {req.as_of}.")

        if not (row["rationale"] or "").strip():
            errors.append(f"[{cid}] rationale is empty.")

    store.close_thread_connections()
    return (len(errors) == 0), errors, stats


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Strict validator for Are the Campaigns Working? output.csv.")
    parser.add_argument("--output", type=Path, default=Path("output.csv"), help="Path to output.csv.")
    parser.add_argument("--requests", type=Path, default=None, help="Path to requests CSV.")
    parser.add_argument("--dataset", type=Path, default=None, help="Path to dataset directory.")
    args = parser.parse_args(argv)

    dataset_dir = resolve_dataset_dir(args.dataset)
    requests_csv = args.requests.resolve() if args.requests else (dataset_dir / "marketing_requests.csv")
    passed, errors, stats = validate_output_csv(args.output.resolve(), requests_csv, dataset_dir)

    if passed:
        print(f"VALIDATION PASSED (0 errors): {json.dumps(stats)}")
        return 0

    print(f"VALIDATION FAILED ({len(errors)} error(s)):", file=sys.stderr)
    for err in errors[:50]:
        print(f"  - {err}", file=sys.stderr)
    if len(errors) > 50:
        print(f"  ... and {len(errors) - 50} more error(s).", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
