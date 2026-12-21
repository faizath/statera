"""Full-run 500-case scored auditor writing one verdict per scored case_id to evaluation/evaluation.md."""

from __future__ import annotations

import csv
import json
from decimal import Decimal
from pathlib import Path
from typing import Any

from campaign_agent.calculators import evaluate_candidates
from campaign_agent.dossier import DatasetStore
from campaign_agent.policy_compiler import compile_and_verify_dataset, load_marketing_requests
from campaign_agent.schemas import CaseConstraintSpec, CaseTrace
from validate import validate_output_csv


def audit_scored_run(
    *,
    dataset_dir: Path,
    requests_csv: Path,
    output_csv: Path,
    traces_dir: Path,
    report_path: Path,
    dev_summary_path: Path | None = None,
    ablation_summary_path: Path | None = None,
) -> dict[str, Any]:
    """Independently audit every scored case_id across Evidence, Reasoning, and Decision and write evaluation.md."""
    requests = load_marketing_requests(requests_csv)
    briefs = compile_and_verify_dataset(dataset_dir, requests=requests, verify_media_files=False)
    store = DatasetStore(dataset_dir, briefs)

    val_ok, val_errors, val_stats = validate_output_csv(output_csv, requests_csv, dataset_dir)

    with output_csv.open("r", encoding="utf-8", newline="") as fh:
        pred_map = {r["case_id"]: r for r in csv.DictReader(fh)}

    verdicts: list[dict[str, Any]] = []
    counts = {"PASS": 0, "PASS_WITH_WARNINGS": 0, "FAIL": 0}
    pillar_pass = {"evidence": 0, "reasoning": 0, "decision": 0}

    for req in requests:
        cid = req.case_id
        row = pred_map.get(cid)
        dos = store.build_case_dossier(req)

        trace_path = traces_dir / f"{cid}.json"
        trace: CaseTrace | None = None
        if trace_path.is_file():
            trace = CaseTrace.model_validate_json(trace_path.read_text(encoding="utf-8"))

        ev_errs: list[str] = []
        ev_warns: list[str] = []
        re_errs: list[str] = []
        re_warns: list[str] = []
        de_errs: list[str] = []
        de_warns: list[str] = []

        if row is None:
            ev_errs.append("Missing row in output.csv")
            de_errs.append("Missing allocation plan")
        else:
            allocs = json.loads(row["allocations_json"])
            unalloc = Decimal(str(row["unallocated_budget_usd"]))
            dms = json.loads(row["decision_metrics_json"])
            crs = json.loads(row["creative_recommendations_json"])
            comps = json.loads(row["comparisons_json"])
            refs = json.loads(row["evidence_refs_json"])
            rationale = (row["rationale"] or "").strip()

            # --- Pillar 1: Evidence ---
            if not refs:
                ev_errs.append("Empty evidence_refs_json")
            for ref in refs:
                sid = str(ref.get("source_id", "")).strip()
                rtype, rdate = store.lookup_source_record_date(sid)
                if rtype is None:
                    ev_errs.append(f"Unknown citation {sid}")
                elif rdate and rdate > req.as_of:
                    ev_errs.append(f"Post-cutoff citation {sid} ({rdate} > {req.as_of})")
            if trace is None:
                ev_warns.append("Missing saved agent trace JSON")
            else:
                tools_called = [tc.tool_name for tc in trace.tool_calls]
                if dos.peer_references and "inspect_peer_reference" not in tools_called:
                    ev_warns.append("Peer delivery present in question without inspect_peer_reference call")
                spec = trace.constraint_spec
                if spec and (spec.crop_rules or spec.visual_compliance_rules) and "inspect_creative_asset" not in tools_called:
                    ev_warns.append("Visual/crop rule extracted without inspect_creative_asset call")

            # --- Pillar 2: Reasoning ---
            spec_eval = trace.constraint_spec if (trace and trace.constraint_spec) else CaseConstraintSpec()
            indep_cands = evaluate_candidates(dos, spec_eval)
            indep_map = {(c.scope_id, c.ad_id): c for c in indep_cands if c.eligible_scope}
            dm_map = {(m["scope"]["scope_id"], m["ad_variant_id"]): m for m in dms}

            if set(dm_map.keys()) != set(indep_map.keys()):
                re_errs.append(
                    f"decision_metrics scope/ad coverage mismatch (got {len(dm_map)}, expected {len(indep_map)})"
                )
            else:
                for key, ic in indep_map.items():
                    pm = dm_map[key]
                    if pm["primary"]["status"] != ic.primary_status.value:
                        re_errs.append(f"{key} primary status {pm['primary']['status']} != {ic.primary_status.value}")
                    if pm["secondary"]["status"] != ic.secondary_status.value:
                        re_errs.append(f"{key} secondary status {pm['secondary']['status']} != {ic.secondary_status.value}")
                    if pm["secondary"]["meets_limit"] != ic.secondary_meets_limit:
                        re_errs.append(f"{key} meets_limit {pm['secondary']['meets_limit']} != {ic.secondary_meets_limit}")

            # Check analyzed comparisons against admissible ab_tests
            analyzed_ids = {c.get("comparison_id") for c in comps if c.get("status") == "analyzed"}
            for aid_ab in analyzed_ids:
                if aid_ab not in dos.ab_tests:
                    re_errs.append(f"Analyzed comparison {aid_ab} not admissible")
            if dos.ab_tests and not analyzed_ids:
                re_warns.append(f"Admissible ab_test(s) {sorted(dos.ab_tests)} not reported as analyzed")

            # Check proposed test feasibility math
            for comp in comps:
                if comp.get("status") == "proposed":
                    if comp.get("available_for_test_usd") is not None:
                        if abs(Decimal(str(comp["available_for_test_usd"])) - unalloc) > Decimal("0.01"):
                            re_errs.append("Proposed test available_for_test_usd != unallocated_budget_usd")
                    if comp.get("estimated_cost_usd") is not None and comp.get("fits_budget") is not None:
                        exp_fit = unalloc >= Decimal(str(comp["estimated_cost_usd"]))
                        if bool(comp["fits_budget"]) != exp_fit:
                            re_errs.append("Proposed test fits_budget arithmetic mismatch")

            if not rationale:
                re_errs.append("Empty rationale")

            # --- Pillar 3: Decision ---
            alloc_sum = sum((Decimal(str(a["allocation_usd"])) for a in allocs), Decimal("0"))
            if abs((alloc_sum + unalloc) - req.budget_usd) > Decimal("0.01"):
                de_errs.append(f"Budget conservation mismatch ({alloc_sum} + {unalloc} != {req.budget_usd})")
            elig_sids = {s["scope_id"] for s in dos.eligible_scopes}
            sc_totals: dict[str, Decimal] = {}
            for a in allocs:
                sid = a["scope"]["scope_id"]
                aid = a["ad_variant_id"]
                amt = Decimal(str(a["allocation_usd"]))
                if sid not in elig_sids:
                    de_errs.append(f"Ineligible scope {sid} funded")
                ad_rec = dos.ads.get(aid) or store.get_ad(aid)
                if ad_rec is None or ad_rec.ad_source != "campaign" or ad_rec.campaign_id != req.campaign_id:
                    de_errs.append(f"Non-campaign or foreign ad {aid} funded")
                lim = dos.governing_ad_limits.get((sid, aid))
                if lim:
                    if lim["remaining_capacity"] is not None and int(lim["remaining_capacity"]) == 0:
                        de_errs.append(f"Funded zero-capacity ({aid}, {sid})")
                    if lim["max_spend_usd"] is not None and amt > Decimal(str(lim["max_spend_usd"])) + Decimal("0.01"):
                        de_errs.append(f"Exceeded active ad limit on ({aid}, {sid})")
                ic = indep_map.get((sid, aid))
                if ic is None or ic.secondary_meets_limit is not True:
                    de_errs.append(f"Funded ({aid}, {sid}) without confirmed/worst-case passing secondary limit")
                sc_totals[sid] = sc_totals.get(sid, Decimal("0")) + amt
            for sid, tot in sc_totals.items():
                sc = dos.scope_by_id(sid)
                if sc and sc["max_spend_usd"] is not None and tot > Decimal(str(sc["max_spend_usd"])) + Decimal("0.01"):
                    de_errs.append(f"Exceeded scope cap on {sid}")

            if trace and trace.fallback_triggered:
                de_warns.append("Deterministic repair fallback triggered after verifier retries")

        ev_ok = len(ev_errs) == 0
        re_ok = len(re_errs) == 0
        de_ok = len(de_errs) == 0
        if ev_ok:
            pillar_pass["evidence"] += 1
        if re_ok:
            pillar_pass["reasoning"] += 1
        if de_ok:
            pillar_pass["decision"] += 1

        all_errs = ev_errs + re_errs + de_errs
        all_warns = ev_warns + re_warns + de_warns
        if all_errs:
            verdict = "FAIL"
            reason = "; ".join(all_errs)
        elif all_warns:
            verdict = "PASS_WITH_WARNINGS"
            reason = "; ".join(all_warns)
        else:
            verdict = "PASS"
            reason = "All evidence, metric/comparison reasoning, cutoff, eligibility, and budget checks passed."

        counts[verdict] += 1
        steps_note = (
            f"{len(trace.tool_calls)} tools ({','.join(tc.tool_name for tc in trace.tool_calls)}), "
            f"tier={trace.model_tier_used}, verifier_passes={sum(1 for v in trace.verifier_attempts if v.passed)}/{len(trace.verifier_attempts)}"
            if trace
            else "no_trace"
        )
        verdicts.append(
            {
                "case_id": cid,
                "verdict": verdict,
                "evidence": "PASS" if ev_ok else "FAIL",
                "reasoning": "PASS" if re_ok else "FAIL",
                "decision": "PASS" if de_ok else "FAIL",
                "steps": steps_note,
                "reason": reason,
            }
        )

    store.close_thread_connections()

    n = len(requests)
    lines = [
        "# Evaluation Report — Are the Campaigns Working? (Full Scored Run)",
        "",
        "## Executive Summary",
        "",
        f"- **Scored Cases Audited**: {n}",
        f"- **Standalone Output Contract Validator (`validate.py`)**: `{'PASS (0 errors)' if val_ok else f'FAIL ({len(val_errors)} errors)'}`",
        f"- **Verdict Breakdown**: `PASS={counts['PASS']}` ({counts['PASS']/max(1,n)*100:.1f}%), "
        f"`PASS_WITH_WARNINGS={counts['PASS_WITH_WARNINGS']}` ({counts['PASS_WITH_WARNINGS']/max(1,n)*100:.1f}%), "
        f"`FAIL={counts['FAIL']}` ({counts['FAIL']/max(1,n)*100:.1f}%)",
        f"- **Evidence Pillar Pass Rate**: {pillar_pass['evidence']}/{n} ({pillar_pass['evidence']/max(1,n)*100:.1f}%)",
        f"- **Reasoning Pillar Pass Rate**: {pillar_pass['reasoning']}/{n} ({pillar_pass['reasoning']/max(1,n)*100:.1f}%)",
        f"- **Decision Pillar Pass Rate**: {pillar_pass['decision']}/{n} ({pillar_pass['decision']/max(1,n)*100:.1f}%)",
        "",
    ]

    if dev_summary_path and dev_summary_path.is_file():
        dev = json.loads(dev_summary_path.read_text(encoding="utf-8"))
        lines.extend(
            [
                "## Development Benchmark (37 Worked Samples) & Adversarial Suite (8 Synthetic Cases)",
                "",
                f"- **37-Sample Budget Reconciliation**: {dev['samples']['budget_reconciliation_rate']*100:.1f}%",
                f"- **37-Sample Eligibility & Cap Compliance**: {dev['samples']['eligibility_and_cap_compliance_rate']*100:.1f}%",
                f"- **37-Sample Temporal Admissibility**: {dev['samples']['temporal_admissibility_rate']*100:.1f}%",
                f"- **37-Sample Allocation Exact Match**: {dev['samples']['allocation_exact_match']*100:.1f}% (Mean L1 USD: `${dev['samples']['allocation_l1_usd_mean']:.2f}`)",
                f"- **37-Sample Decision Metrics Exact Accuracy**: {dev['samples']['decision_metrics_exact_accuracy']*100:.1f}%",
                f"- **37-Sample Comparison Status F1**: {dev['samples']['comparison_status_f1']:.4f} (Test Feasibility Accuracy: {dev['samples']['test_feasibility_accuracy']*100:.1f}%)",
                f"- **37-Sample Creative Rec Presence F1**: {dev['samples']['creative_rec_presence_f1']:.4f} (Grounding: {dev['samples']['creative_rec_grounding_rate']*100:.1f}%)",
                f"- **8 Synthetic Adversarial Fixtures**: {dev['adversarial']['passed']}/{dev['adversarial']['total']} PASSED ({dev['adversarial']['pass_rate']*100:.1f}%)",
                "",
            ]
        )

    if ablation_summary_path and ablation_summary_path.is_file():
        abl = json.loads(ablation_summary_path.read_text(encoding="utf-8"))
        lines.extend(
            [
                "## Ablation & Sensitivity Summary (AI Interview Defense)",
                "",
                "| Variant | Alloc Exact | DM Exact | Comp F1 | Creative F1 | Validator Pass | Total Tokens | Est. Cost (USD) |",
                "| --- | ---: | ---: | ---: | ---: | --- | ---: | ---: |",
            ]
        )
        for v in abl.get("variants", []):
            m = v["metrics"]
            u = v["usage"]
            lines.append(
                f"| `{v['name']}` | {m['allocation_exact_match']*100:.1f}% | {m['decision_metrics_exact_accuracy']*100:.1f}% | "
                f"{m['comparison_status_f1']:.3f} | {m['creative_rec_presence_f1']:.3f} | "
                f"`{'PASS' if m['validator_passed'] else 'FAIL'}` | {u['total_tokens']:,} | `${u['total_cost_usd']:.4f}` |"
            )
        lines.append("")

    lines.extend(
        [
            "## Per-Case Scored Verdicts (500 Cases)",
            "",
            "| Case ID | Verdict | Evidence | Reasoning | Decision | Trace Steps | Reason |",
            "| --- | --- | --- | --- | --- | --- | --- |",
        ]
    )
    for v in verdicts:
        safe_reason = v["reason"].replace("|", "/").replace("\n", " ")
        safe_steps = v["steps"].replace("|", "/")
        lines.append(
            f"| `{v['case_id']}` | **{v['verdict']}** | {v['evidence']} | {v['reasoning']} | {v['decision']} | {safe_steps} | {safe_reason} |"
        )

    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    return {
        "n_cases": n,
        "validator_passed": val_ok,
        "verdict_counts": counts,
        "pillar_pass": pillar_pass,
        "report_path": str(report_path),
    }
