"""Comprehensive offline unit & adversarial test suite (zero live API calls required)."""

from __future__ import annotations

import csv
import json
import sys
from decimal import Decimal
from pathlib import Path

import pytest

CODE_ROOT = Path(__file__).resolve().parent.parent
if str(CODE_ROOT) not in sys.path:
    sys.path.insert(0, str(CODE_ROOT))

from campaign_agent.calculators import (
    _exact_limit_check,
    evaluate_all_test_slots,
    evaluate_candidates,
)
from campaign_agent.config import resolve_dataset_dir
from campaign_agent.dossier import DatasetStore
from campaign_agent.media import MediaDecodeError, prepare_media_bundle
from campaign_agent.optimizer import solve_budget_allocation
from campaign_agent.policy_compiler import (
    compile_and_verify_dataset,
    load_marketing_requests,
    split_media_paths,
)
from campaign_agent.schemas import (
    AllocationItem,
    CampaignPlan,
    CaseConstraintSpec,
    ComparisonItem,
    ComparisonStatus,
    EvidenceRefItem,
    PerAdContributionTerm,
    ScopeRef,
    SecondaryOperator,
    TestSlotSpec,
)
from campaign_agent.verifier import verify_candidate_plan
from evaluation.adversarial_suite import run_deterministic_adversarial_suite
from validate import validate_output_csv


def _try_resolve_dataset_dir() -> Path | None:
    try:
        return resolve_dataset_dir()
    except FileNotFoundError:
        return None


DATASET_DIR = _try_resolve_dataset_dir()
requires_dataset = pytest.mark.skipif(
    DATASET_DIR is None,
    reason="External dataset/ not found; set STATERA_DATASET_DIR to run dataset integration tests.",
)


@requires_dataset
def test_startup_policy_compiler_passes_real_dataset():
    assert DATASET_DIR is not None
    reqs = load_marketing_requests(DATASET_DIR / "marketing_requests.csv")
    assert len(reqs) == 500
    briefs = compile_and_verify_dataset(DATASET_DIR, requests=reqs, verify_media_files=True)
    assert len(briefs) == 30


def test_policy_compiler_fails_loudly_on_unseen_objective(tmp_path: Path):
    bad_csv = tmp_path / "bad_req.csv"
    with bad_csv.open("w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(
            [
                "case_id", "campaign_id", "question", "as_of", "decision_deadline", "budget_usd",
                "objective", "success_event", "outcome_value_usd", "incentive_cost_usd",
                "secondary_metric", "secondary_operator", "secondary_limit_pct",
            ]
        )
        w.writerow(["case_bad", "campaign_01", "q", "2026-06-01", "2026-06-03", "100", "magic_roas", "ev", "", "", "ret", "<=", "10"])
    with pytest.raises(ValueError, match="Unrecognized objective"):
        load_marketing_requests(bad_csv)


def test_policy_compiler_fails_loudly_on_unseen_operator(tmp_path: Path):
    bad_csv = tmp_path / "bad_op.csv"
    with bad_csv.open("w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(
            [
                "case_id", "campaign_id", "question", "as_of", "decision_deadline", "budget_usd",
                "objective", "success_event", "outcome_value_usd", "incentive_cost_usd",
                "secondary_metric", "secondary_operator", "secondary_limit_pct",
            ]
        )
        w.writerow(["case_bad", "campaign_01", "q", "2026-06-01", "2026-06-03", "100", "cost_per_outcome", "ev", "", "", "ret", "<", "10"])
    with pytest.raises(ValueError, match="Unrecognized secondary_operator"):
        load_marketing_requests(bad_csv)


@requires_dataset
def test_split_media_paths_and_real_carousel_video_decoding():
    assert DATASET_DIR is not None
    assert split_media_paths("a.jpg\nb.jpg\n\nc.jpg ") == ["a.jpg", "b.jpg", "c.jpg"]
    reqs = load_marketing_requests(DATASET_DIR / "sample_marketing_requests.csv")
    briefs = compile_and_verify_dataset(DATASET_DIR, requests=reqs, verify_media_files=True)
    store = DatasetStore(DATASET_DIR, briefs)

    # Multi-image carousel ad (ad_36 has 8 slides)
    ad_car = store.get_ad("ad_36")
    assert ad_car is not None and len(ad_car.media_paths) == 8
    b_car = prepare_media_bundle(DATASET_DIR, ad_car)
    assert b_car.media_type == "carousel" and len(b_car.frames) == 8

    # Video ad (ad_13 Starbucks video)
    ad_vid = store.get_ad("ad_13")
    assert ad_vid is not None
    b_vid = prepare_media_bundle(DATASET_DIR, ad_vid, segment_windows_ms=[(0, 3000), (3000, 4000)])
    assert b_vid.media_type == "video"
    assert b_vid.duration_sec is not None and b_vid.duration_sec > 3.0
    assert len(b_vid.frames) >= 2

    # Missing file fails loudly instead of silent empty string
    ad_car.media_paths = ["media/does_not_exist.jpg"]
    with pytest.raises(MediaDecodeError):
        prepare_media_bundle(DATASET_DIR, ad_car)

    store.close_thread_connections()


def test_exact_rational_secondary_boundaries():
    assert _exact_limit_check(6, 100, SecondaryOperator.LTE, Decimal("6.0")) is True
    assert _exact_limit_check(1, 10, SecondaryOperator.LTE, Decimal("10.0")) is True
    assert _exact_limit_check(4, 5, SecondaryOperator.GTE, Decimal("80.0")) is True
    assert _exact_limit_check(1, 3, SecondaryOperator.LTE, Decimal("33.33")) is False  # 33.3333...% > 33.33%
    assert _exact_limit_check(1, 3, SecondaryOperator.LTE, Decimal("33.34")) is True


@requires_dataset
def test_real_dataset_temporal_cutoff_and_future_limits():
    assert DATASET_DIR is not None
    reqs = load_marketing_requests(DATASET_DIR / "marketing_requests.csv")
    req_map = {r.case_id: r for r in reqs}
    briefs = compile_and_verify_dataset(DATASET_DIR, requests=reqs, verify_media_files=False)
    store = DatasetStore(DATASET_DIR, briefs)

    # case_62 has active $0 cap (effective 2026-10-06) + future $125 release (effective 2026-10-11 > dl 2026-10-10)
    dos62 = store.build_case_dossier(req_map["case_62"])
    assert len(dos62.future_ad_limits) >= 1
    assert any(l["limit_id"] == "ad-limit_139" for l in dos62.future_ad_limits)
    assert ("scope_674", "ad_135") in dos62.governing_ad_limits
    assert dos62.governing_ad_limits[("scope_674", "ad_135")]["max_spend_usd"] == 0.0

    # case_247 has post-cutoff revision outcome-report_2059 (2026-08-28 > as_of 2026-08-27)
    dos247 = store.build_case_dossier(req_map["case_247"])
    assert dos247.filtered_post_cutoff_counts["outcome_reports"] >= 1
    assert "outcome-report_2059" not in dos247.admissible_source_ids

    # case_59 has next-cycle finance revision ad-limit_738 (2026-07-25) excluded from active caps
    dos59 = store.build_case_dossier(req_map["case_59"])
    spec59 = CaseConstraintSpec(
        per_ad_contributions=[
            PerAdContributionTerm(ad_id="ad_101", unit_value_usd=Decimal("9.20"), approved_for_current_booking=True, already_net_of_incentive=False),
            PerAdContributionTerm(ad_id="ad_102", unit_value_usd=Decimal("6.30"), approved_for_current_booking=True, already_net_of_incentive=False),
        ],
        discrete_whole_blocks_only=True,
        max_blocks=1,
        project_outcomes_by_block_budget=True,
        round_projected_outcomes_down=True,
        require_positive_net_value=True,
    )
    cands59 = evaluate_candidates(dos59, spec59)
    sol59 = solve_budget_allocation(dos59, cands59, spec59)
    assert len(sol59.allocations) <= 1
    assert sum((Decimal(str(a.allocation_usd)) for a in sol59.allocations), Decimal("0")) + sol59.unallocated_budget_usd == req_map["case_59"].budget_usd

    store.close_thread_connections()


@requires_dataset
def test_37_sample_deterministic_exact_baseline():
    assert DATASET_DIR is not None
    reqs = load_marketing_requests(DATASET_DIR / "sample_marketing_requests.csv")
    briefs = compile_and_verify_dataset(DATASET_DIR, requests=reqs, verify_media_files=False)
    store = DatasetStore(DATASET_DIR, briefs)
    with (DATASET_DIR / "sample_output.csv").open("r", encoding="utf-8", newline="") as fh:
        gold = {r["case_id"]: r for r in csv.DictReader(fh)}

    for req in reqs:
        dos = store.build_case_dossier(req)
        cands = evaluate_candidates(dos, CaseConstraintSpec())
        sol = solve_budget_allocation(dos, cands, CaseConstraintSpec())
        g_allocs = sorted((a["scope"]["scope_id"], a["ad_variant_id"], float(a["allocation_usd"])) for a in json.loads(gold[req.case_id]["allocations_json"]))
        p_allocs = sorted((a.scope.scope_id, a.ad_variant_id, float(a.allocation_usd)) for a in sol.allocations)
        assert p_allocs == g_allocs, f"Mismatch on {req.case_id}: {p_allocs} != {g_allocs}"
        assert abs(float(sol.unallocated_budget_usd) - float(gold[req.case_id]["unallocated_budget_usd"])) < 1e-6

    # Also validate that dataset/sample_output.csv passes strict validate_output_csv
    ok, errs, _ = validate_output_csv(DATASET_DIR / "sample_output.csv", DATASET_DIR / "sample_marketing_requests.csv", DATASET_DIR)
    assert ok, f"Official sample_output.csv failed validator: {errs}"
    store.close_thread_connections()


def test_multi_slot_test_feasibility_day0_calendar():
    slots = [
        TestSlotSpec(slot_name="Standard", start_date="2026-02-22", total_cost_usd=Decimal("28"), required_per_arm=24, available_pool_per_arm=30, daily_assign_per_arm=12, review_days=2, result_deadline="2026-02-26"),
        TestSlotSpec(slot_name="Accelerated_FailPool", start_date="2026-02-22", total_cost_usd=Decimal("22"), required_per_arm=16, available_pool_per_arm=13, daily_assign_per_arm=16, review_days=2, result_deadline="2026-02-25"),
        TestSlotSpec(slot_name="TalentClearanceDelay", start_date="2026-12-09", talent_clearance_date="2026-12-11", media_per_arm_usd=Decimal("23"), one_time_fee_usd=Decimal("0"), required_per_arm=19, available_pool_per_arm=24, daily_assign_per_arm=21, review_days=2, result_deadline="2026-12-13"),
    ]
    out = evaluate_all_test_slots(slots, Decimal("50"))
    # Standard: 24/12 = 2 delivery days + 2 review days = Feb 26 <= Feb 26
    assert out[0]["result_date"] == "2026-02-26" and out[0]["fits_deadline"] is True and out[0]["overall_feasible"] is True
    # Accelerated: pool 13 < 16 -> infeasible
    assert out[1]["pool_sufficient"] is False and out[1]["fits_deadline"] is False
    # Talent clearance starts Dec 11 + ceil(19/21)=1 + 2 = Dec 14 > Dec 13 -> misses deadline
    assert out[2]["estimated_cost_usd"] == 46.0 and out[2]["result_date"] == "2026-12-14" and out[2]["fits_deadline"] is False


@requires_dataset
def test_verifier_catches_fits_deadline_when_no_deadline_and_budget_violation():
    assert DATASET_DIR is not None
    reqs = load_marketing_requests(DATASET_DIR / "sample_marketing_requests.csv")
    req0 = reqs[0]  # case_01
    briefs = compile_and_verify_dataset(DATASET_DIR, requests=reqs, verify_media_files=False)
    store = DatasetStore(DATASET_DIR, briefs)
    dos = store.build_case_dossier(req0)
    spec = CaseConstraintSpec()
    cands = evaluate_candidates(dos, spec)
    sol = solve_budget_allocation(dos, cands, spec)
    dm = [c.to_decision_metric(req0.objective, req0.secondary_metric, req0.secondary_operator, req0.secondary_limit_pct) for c in cands if c.eligible_scope]

    bad_plan = CampaignPlan(
        case_id=req0.case_id,
        allocations=[AllocationItem(ad_variant_id="ad_12", scope=ScopeRef(scope_id="scope_110"), allocation_usd=99.0)],  # exceeds $55 ad cap + budget mismatch
        unallocated_budget_usd=15.0,
        decision_metrics=dm,
        comparisons=[
            ComparisonItem(
                status=ComparisonStatus.PROPOSED,
                comparison_id=None,
                arms=["A", "B"],
                varied=["opening"],
                held_fixed=["copy"],
                decision_rule="Switch if better.",
                fits_deadline=True,  # forbidden when no deadline given!
            )
        ],
        evidence_refs=[EvidenceRefItem(source_id="secondary-report_05", detail="Post-cutoff Jun 8 leak!")],
        rationale="Invalid test plan.",
    )
    res = verify_candidate_plan(dossier=dos, spec=spec, candidates=cands, solution=sol, test_feasibility=[], plan=bad_plan)
    assert not res.passed
    joined = " ".join(res.errors)
    assert "[Inv2]" in joined
    assert "[Inv6/7]" in joined
    assert "[Inv8]" in joined
    store.close_thread_connections()


def test_all_8_synthetic_adversarial_cases():
    summary = run_deterministic_adversarial_suite(verbose=False)
    assert summary["total"] == 8
    assert summary["passed"] == 8, f"Adversarial failures: {summary['cases']}"
