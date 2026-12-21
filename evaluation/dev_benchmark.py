"""Development benchmark scorer evaluating generated plans against the 37 worked plans in dataset/sample_output.csv."""

from __future__ import annotations

import csv
import json
from decimal import Decimal
from pathlib import Path
from typing import Any

from campaign_agent.dossier import DatasetStore
from campaign_agent.policy_compiler import compile_and_verify_dataset, load_marketing_requests
from validate import validate_output_csv


def score_against_samples(
    *,
    pred_csv: Path,
    sample_requests_csv: Path,
    sample_output_csv: Path,
    dataset_dir: Path,
    verbose: bool = False,
) -> dict[str, Any]:
    """Compute decomposed accuracy metrics against dataset/sample_output.csv."""
    requests = load_marketing_requests(sample_requests_csv)
    briefs = compile_and_verify_dataset(dataset_dir, requests=requests, verify_media_files=False)
    store = DatasetStore(dataset_dir, briefs)

    val_ok, val_errors, _ = validate_output_csv(pred_csv, sample_requests_csv, dataset_dir)

    with pred_csv.open("r", encoding="utf-8", newline="") as fh:
        preds = {r["case_id"]: r for r in csv.DictReader(fh)}
    with sample_output_csv.open("r", encoding="utf-8", newline="") as fh:
        golds = {r["case_id"]: r for r in csv.DictReader(fh)}

    n = len(requests)
    budget_ok = 0
    elig_cap_ok = 0
    temporal_ok = 0
    alloc_exact = 0
    alloc_l1_total = 0.0
    dm_exact = 0

    comp_tp = comp_fp = comp_fn = 0
    feas_checked = feas_ok = 0
    cr_tp = cr_fp = cr_fn = 0
    cr_grounded_total = cr_grounded_ok = 0

    per_case_diffs: list[dict[str, Any]] = []

    for req in requests:
        cid = req.case_id
        p = preds.get(cid)
        g = golds.get(cid)
        if not p or not g:
            per_case_diffs.append({"case_id": cid, "issue": "Missing prediction or gold row"})
            continue

        dos = store.build_case_dossier(req)
        p_allocs = json.loads(p["allocations_json"])
        g_allocs = json.loads(g["allocations_json"])
        p_unalloc = Decimal(str(p["unallocated_budget_usd"]))

        # 1. Budget conservation
        p_sum = sum((Decimal(str(a["allocation_usd"])) for a in p_allocs), Decimal("0"))
        if abs((p_sum + p_unalloc) - req.budget_usd) <= Decimal("0.01"):
            budget_ok += 1

        # 2. Eligibility & active caps
        elig_sids = {s["scope_id"] for s in dos.eligible_scopes}
        ec_good = True
        sc_sums: dict[str, Decimal] = {}
        for a in p_allocs:
            sid = a["scope"]["scope_id"]
            aid = a["ad_variant_id"]
            amt = Decimal(str(a["allocation_usd"]))
            if sid not in elig_sids:
                ec_good = False
            lim = dos.governing_ad_limits.get((sid, aid))
            if lim and lim["max_spend_usd"] is not None and amt > Decimal(str(lim["max_spend_usd"])) + Decimal("0.01"):
                ec_good = False
            sc_sums[sid] = sc_sums.get(sid, Decimal("0")) + amt
        for sid, tot in sc_sums.items():
            sc = dos.scope_by_id(sid)
            if sc and sc["max_spend_usd"] is not None and tot > Decimal(str(sc["max_spend_usd"])) + Decimal("0.01"):
                ec_good = False
        if ec_good:
            elig_cap_ok += 1

        # 3. Temporal admissibility of all citations
        t_good = True
        for ref in json.loads(p["evidence_refs_json"]):
            _, rdate = store.lookup_source_record_date(str(ref.get("source_id", "")))
            if rdate and rdate > req.as_of:
                t_good = False
        if t_good:
            temporal_ok += 1

        # 4. Allocation exact match & L1 error
        p_map = {(a["scope"]["scope_id"], a["ad_variant_id"]): float(a["allocation_usd"]) for a in p_allocs}
        g_map = {(a["scope"]["scope_id"], a["ad_variant_id"]): float(a["allocation_usd"]) for a in g_allocs}
        keys = set(p_map) | set(g_map)
        l1 = sum(abs(p_map.get(k, 0.0) - g_map.get(k, 0.0)) for k in keys)
        alloc_l1_total += l1
        if l1 <= 0.05:
            alloc_exact += 1
        else:
            per_case_diffs.append(
                {
                    "case_id": cid,
                    "type": "allocation_diff",
                    "pred": {f"{k[0]}:{k[1]}": v for k, v in p_map.items()},
                    "gold": {f"{k[0]}:{k[1]}": v for k, v in g_map.items()},
                }
            )

        # 5. Decision metrics exact match
        p_dm = {(m["scope"]["scope_id"], m["ad_variant_id"]): m for m in json.loads(p["decision_metrics_json"])}
        g_dm = {(m["scope"]["scope_id"], m["ad_variant_id"]): m for m in json.loads(g["decision_metrics_json"])}
        dm_ok = set(p_dm) == set(g_dm)
        if dm_ok:
            for k, gm in g_dm.items():
                pm = p_dm[k]
                if (
                    pm["primary"]["status"] != gm["primary"]["status"]
                    or pm["secondary"]["status"] != gm["secondary"]["status"]
                    or pm["secondary"]["meets_limit"] != gm["secondary"]["meets_limit"]
                ):
                    dm_ok = False
                    break
                if gm["primary"]["value"] is not None and (
                    pm["primary"]["value"] is None or abs(float(pm["primary"]["value"]) - float(gm["primary"]["value"])) > 0.05
                ):
                    dm_ok = False
                    break
                if gm["secondary"]["value"] is not None and (
                    pm["secondary"]["value"] is None or abs(float(pm["secondary"]["value"]) - float(gm["secondary"]["value"])) > 0.05
                ):
                    dm_ok = False
                    break
        if dm_ok:
            dm_exact += 1
        else:
            per_case_diffs.append({"case_id": cid, "type": "decision_metrics_diff"})

        # 6. Comparisons status presence F1 & feasibility accuracy
        p_comps = json.loads(p["comparisons_json"])
        g_comps = json.loads(g["comparisons_json"])
        p_st = sorted(c["status"] for c in p_comps)
        g_st = sorted(c["status"] for c in g_comps)
        # Match counts per status
        for st in ("analyzed", "proposed"):
            pc = p_st.count(st)
            gc = g_st.count(st)
            comp_tp += min(pc, gc)
            comp_fp += max(0, pc - gc)
            comp_fn += max(0, gc - pc)
        if p_st != g_st:
            per_case_diffs.append({"case_id": cid, "type": "comparison_status_diff", "pred": p_st, "gold": g_st})

        for gc in g_comps:
            if gc.get("estimated_cost_usd") is not None:
                feas_checked += 1
                match_p = next((pc for pc in p_comps if pc.get("status") == "proposed"), None)
                if (
                    match_p is not None
                    and match_p.get("estimated_cost_usd") is not None
                    and abs(float(match_p["estimated_cost_usd"]) - float(gc["estimated_cost_usd"])) <= 0.01
                    and match_p.get("fits_budget") == gc.get("fits_budget")
                ):
                    feas_ok += 1
                else:
                    per_case_diffs.append({"case_id": cid, "type": "test_feasibility_diff", "pred": match_p, "gold": gc})

        # 7. Creative recommendations presence F1 & grounding
        p_crs = json.loads(p["creative_recommendations_json"])
        g_crs = json.loads(g["creative_recommendations_json"])
        if p_crs and g_crs:
            cr_tp += 1
        elif p_crs and not g_crs:
            cr_fp += 1
            per_case_diffs.append({"case_id": cid, "type": "extra_creative_rec", "count": len(p_crs)})
        elif g_crs and not p_crs:
            cr_fn += 1
            per_case_diffs.append({"case_id": cid, "type": "missing_creative_rec", "gold": g_crs})

        for cr in p_crs:
            cr_grounded_total += 1
            aid = cr.get("ad_variant_id")
            sid_ref = cr.get("source_id")
            ad_ok = aid is None or (aid in dos.ads and dos.ads[aid].ad_source == "campaign")
            src_ok = sid_ref is None or (sid_ref in dos.admissible_source_ids)
            if ad_ok and src_ok and cr.get("element") and cr.get("proposed_change"):
                cr_grounded_ok += 1

    store.close_thread_connections()

    def _f1(tp: int, fp: int, fn: int) -> float:
        denom = 2 * tp + fp + fn
        return round((2 * tp / denom) if denom > 0 else 1.0, 4)

    metrics = {
        "n_samples": n,
        "validator_passed": val_ok,
        "validator_error_count": len(val_errors),
        "budget_reconciliation_rate": round(budget_ok / max(1, n), 4),
        "eligibility_and_cap_compliance_rate": round(elig_cap_ok / max(1, n), 4),
        "temporal_admissibility_rate": round(temporal_ok / max(1, n), 4),
        "allocation_exact_match": round(alloc_exact / max(1, n), 4),
        "allocation_l1_usd_mean": round(alloc_l1_total / max(1, n), 4),
        "decision_metrics_exact_accuracy": round(dm_exact / max(1, n), 4),
        "comparison_status_f1": _f1(comp_tp, comp_fp, comp_fn),
        "comparison_counts": {"tp": comp_tp, "fp": comp_fp, "fn": comp_fn},
        "test_feasibility_accuracy": round(feas_ok / feas_checked, 4) if feas_checked else 1.0,
        "creative_rec_presence_f1": _f1(cr_tp, cr_fp, cr_fn),
        "creative_rec_counts": {"tp": cr_tp, "fp": cr_fp, "fn": cr_fn},
        "creative_rec_grounding_rate": round(cr_grounded_ok / cr_grounded_total, 4) if cr_grounded_total else 1.0,
        "diffs": per_case_diffs,
        "validator_errors": val_errors[:20],
    }

    if verbose:
        print("\n=== DEV BENCHMARK (37 WORKED SAMPLES) ===")
        for k, v in metrics.items():
            if k not in ("diffs", "validator_errors"):
                print(f"  {k}: {v}")
        if per_case_diffs:
            print(f"  Diffs ({len(per_case_diffs)}):")
            for d in per_case_diffs:
                print(f"    - {d}")
        if val_errors:
            print(f"  Validator errors ({len(val_errors)}):")
            for e in val_errors[:10]:
                print(f"    - {e}")

    return metrics
