"""Mandatory 10-invariant Final Policy-Driven Verification Pass (deterministic Python gate)."""

from __future__ import annotations

import json
import re
from decimal import Decimal
from typing import Any

from .calculators import EvaluatedCandidate
from .dossier import CaseDossier
from .optimizer import AllocationSolution
from .schemas import (
    CampaignPlan,
    CaseConstraintSpec,
    ComparisonStatus,
    MetricStatus,
    ObjectiveType,
    VerificationResult,
)


def _extract_video_timestamps_sec(ref: str) -> list[float]:
    """Parse MM:SS or MM:SS.s timestamps from a creative reference string."""
    matches = re.findall(r"\b(\d{1,2}):(\d{2}(?:\.\d+)?)\b", ref or "")
    out: list[float] = []
    for m_str, s_str in matches:
        out.append(int(m_str) * 60.0 + float(s_str))
    return out


def verify_candidate_plan(
    *,
    dossier: CaseDossier,
    spec: CaseConstraintSpec,
    candidates: list[EvaluatedCandidate],
    solution: AllocationSolution,
    test_feasibility: list[dict[str, Any]],
    plan: CampaignPlan,
    media_durations_sec: dict[str, float] | None = None,
    disqualified_ads: dict[tuple[str, str], str] | None = None,
) -> VerificationResult:
    """Enforce all 10 deterministic invariants from orchestrate-spec.md §4.2."""
    errors: list[str] = []
    warnings: list[str] = []
    req = dossier.request
    disq = disqualified_ads or {}
    cand_map = {(c.scope_id, c.ad_id): c for c in candidates}
    eligible_scope_ids = {s["scope_id"] for s in dossier.eligible_scopes}

    # --- Invariant 1: Strict Scope & Ad Eligibility ---
    seen_alloc_pairs: set[tuple[str, str]] = set()
    scope_totals: dict[str, Decimal] = {}
    for a in plan.allocations:
        sid = a.scope.scope_id
        aid = a.ad_variant_id
        if (sid, aid) in seen_alloc_pairs:
            errors.append(f"[Inv1] Duplicate allocation entry for ({aid}, {sid}).")
        seen_alloc_pairs.add((sid, aid))

        if sid not in eligible_scope_ids:
            errors.append(f"[Inv1] Allocated scope {sid} is not an eligible scope for {req.case_id}.")
        ad_rec = dossier.ads.get(aid)
        if ad_rec is None:
            errors.append(f"[Inv1] Allocated ad {aid} not found in campaign catalog for {req.campaign_id}.")
        else:
            if ad_rec.ad_source != "campaign":
                errors.append(f"[Inv1] Allocated ad {aid} is a peer ad (ad_source={ad_rec.ad_source}).")
            if ad_rec.campaign_id != req.campaign_id:
                errors.append(f"[Inv1] Allocated ad {aid} belongs to {ad_rec.campaign_id}, not {req.campaign_id}.")

        if (sid, aid) in disq or ("*", aid) in disq:
            errors.append(f"[Inv1] Allocated ({aid}, {sid}) violates creative compliance block.")

        lim = dossier.governing_ad_limits.get((sid, aid))
        if lim is not None:
            if lim["remaining_capacity"] is not None and int(lim["remaining_capacity"]) == 0:
                errors.append(f"[Inv1] Allocated ({aid}, {sid}) has active remaining_capacity=0 ({lim['limit_id']}).")
            if lim["max_spend_usd"] is not None and Decimal(str(lim["max_spend_usd"])) <= 0:
                errors.append(f"[Inv1] Allocated ({aid}, {sid}) has active max_spend_usd=0 ({lim['limit_id']}).")

        amt = Decimal(str(a.allocation_usd))
        if amt <= 0:
            errors.append(f"[Inv2] Allocation for ({aid}, {sid}) must be > 0, got {amt}.")
        scope_totals[sid] = scope_totals.get(sid, Decimal("0")) + amt

        # Ad-level cap check
        if lim is not None and lim["max_spend_usd"] is not None:
            ad_cap = Decimal(str(lim["max_spend_usd"]))
            if amt > ad_cap + Decimal("0.001"):
                errors.append(f"[Inv2] Allocation ${amt} for ({aid}, {sid}) exceeds active ad limit ${ad_cap} ({lim['limit_id']}).")

    # --- Invariant 2: Exact Budget & Scope Cap Conservation ---
    for sid, tot in scope_totals.items():
        sc = dossier.scope_by_id(sid)
        if sc and sc["max_spend_usd"] is not None:
            sc_cap = Decimal(str(sc["max_spend_usd"]))
            if tot > sc_cap + Decimal("0.001"):
                errors.append(f"[Inv2] Scope {sid} total allocation ${tot} exceeds scope cap ${sc_cap}.")

    total_alloc = sum((Decimal(str(a.allocation_usd)) for a in plan.allocations), Decimal("0"))
    unalloc = Decimal(str(plan.unallocated_budget_usd))
    if unalloc < 0:
        errors.append(f"[Inv2] unallocated_budget_usd is negative: {unalloc}.")
    if abs((total_alloc + unalloc) - req.budget_usd) > Decimal("0.001"):
        errors.append(
            f"[Inv2] Budget conservation failed: sum(allocations)={total_alloc} + unallocated={unalloc} != budget={req.budget_usd}."
        )

    # --- Invariant 3: Metric, Limit & Floor Compliance ---
    for a in plan.allocations:
        c = cand_map.get((a.scope.scope_id, a.ad_variant_id))
        if c is None:
            errors.append(f"[Inv3] Allocated ({a.ad_variant_id}, {a.scope.scope_id}) has no admissible delivery evidence.")
            continue
        if c.secondary_meets_limit is not True:
            errors.append(
                f"[Inv3] Allocated ({a.ad_variant_id}, {a.scope.scope_id}) did not pass secondary limit "
                f"(status={c.secondary_status.value}, meets_limit={c.secondary_meets_limit})."
            )
        if c.primary_status != MetricStatus.CONFIRMED or c.primary_value is None:
            errors.append(
                f"[Inv3] Allocated ({a.ad_variant_id}, {a.scope.scope_id}) lacks confirmed primary metric (status={c.primary_status.value})."
            )
        if spec.min_confirmed_outcomes is not None and (c.qualifying_outcomes or 0) < spec.min_confirmed_outcomes:
            errors.append(
                f"[Inv3] Allocated ({a.ad_variant_id}, {a.scope.scope_id}) has {c.qualifying_outcomes} outcomes < floor {spec.min_confirmed_outcomes}."
            )
        if req.objective == ObjectiveType.NET_VALUE:
            if spec.discrete_whole_blocks_only:
                if c.projected_net_value_usd is None or c.projected_net_value_usd <= 0:
                    errors.append(f"[Inv3] Discrete block ({a.ad_variant_id}, {a.scope.scope_id}) has non-positive projected net value.")
            elif c.primary_value is not None and c.primary_value <= 0:
                errors.append(f"[Inv3] Allocated ({a.ad_variant_id}, {a.scope.scope_id}) has non-positive net_value={c.primary_value}.")

    # --- Invariant 4: Discrete Block Integrity ---
    if spec.discrete_whole_blocks_only:
        max_b = spec.max_blocks if spec.max_blocks is not None else 1
        if len(plan.allocations) > max_b:
            errors.append(f"[Inv4] Discrete block rule allows at most {max_b} block(s), got {len(plan.allocations)}.")
        for a in plan.allocations:
            c = cand_map.get((a.scope.scope_id, a.ad_variant_id))
            if c and c.projected_block_budget_usd is not None:
                if abs(Decimal(str(a.allocation_usd)) - c.projected_block_budget_usd) > Decimal("0.01"):
                    errors.append(
                        f"[Inv4] Discrete block allocation ${a.allocation_usd} does not match full signed block ${c.projected_block_budget_usd}."
                    )

    # --- Invariant 5: Null vs Zero Integrity ---
    for dm in plan.decision_metrics:
        if dm.primary.status in (MetricStatus.PENDING, MetricStatus.UNAVAILABLE) and dm.primary.value is not None:
            errors.append(
                f"[Inv5] Decision metric primary ({dm.ad_variant_id}, {dm.scope.scope_id}) has status={dm.primary.status.value} but non-null value={dm.primary.value}."
            )
        if dm.primary.status == MetricStatus.CONFIRMED and dm.primary.value is None:
            errors.append(
                f"[Inv5] Decision metric primary ({dm.ad_variant_id}, {dm.scope.scope_id}) has status=confirmed but value=null."
            )
        if dm.secondary.status in (MetricStatus.PENDING, MetricStatus.UNAVAILABLE):
            if dm.secondary.value is not None:
                errors.append(
                    f"[Inv5] Decision metric secondary ({dm.ad_variant_id}, {dm.scope.scope_id}) has status={dm.secondary.status.value} but non-null value={dm.secondary.value}."
                )
            c = cand_map.get((dm.scope.scope_id, dm.ad_variant_id))
            has_wc_override = c is not None and c.worst_case_passes is not None
            if not has_wc_override and dm.secondary.meets_limit is not None:
                errors.append(
                    f"[Inv5] Decision metric secondary ({dm.ad_variant_id}, {dm.scope.scope_id}) is {dm.secondary.status.value} without worst-case bound, so meets_limit must be null."
                )

    # --- Invariant 6 & 7: Temporal Admissibility & Cross-Case Attribution of ALL Citations ---
    if not plan.evidence_refs:
        errors.append("[Inv6] evidence_refs_json cannot be empty; cite supporting admissible records.")
    for ref in plan.evidence_refs:
        sid_ref = ref.source_id.strip()
        meta = dossier.admissible_source_ids.get(sid_ref)
        if meta is None:
            errors.append(
                f"[Inv6/7] Cited source_id {sid_ref!r} is NOT in admissible (<= {req.as_of}) records for {req.case_id}."
            )
        else:
            rec_date = meta.get("date")
            if rec_date and rec_date > req.as_of:
                errors.append(f"[Inv6] Cited source_id {sid_ref!r} has date {rec_date} > as_of {req.as_of}.")
        if not ref.detail.strip():
            errors.append(f"[Inv6] Cited source_id {sid_ref!r} has empty detail note.")

    # --- Invariant 8: Comparison Schema & Feasibility Math ---
    has_test_deadline = any(s.result_deadline is not None for s in spec.test_slots)
    for idx, comp in enumerate(plan.comparisons):
        if not comp.arms or not all(isinstance(x, str) and x.strip() for x in comp.arms):
            errors.append(f"[Inv8] comparisons[{idx}].arms must be a non-empty list of strings.")
        if not comp.varied or not all(isinstance(x, str) and x.strip() for x in comp.varied):
            errors.append(f"[Inv8] comparisons[{idx}].varied must be a non-empty list of strings.")
        if not comp.held_fixed or not all(isinstance(x, str) and x.strip() for x in comp.held_fixed):
            errors.append(f"[Inv8] comparisons[{idx}].held_fixed must be a non-empty list of strings.")

        if comp.status == ComparisonStatus.ANALYZED:
            if not comp.comparison_id or comp.comparison_id not in dossier.ab_tests:
                errors.append(
                    f"[Inv8] comparisons[{idx}] has status=analyzed but comparison_id={comp.comparison_id!r} is not an admissible ab-test for {req.case_id}."
                )
            if not (comp.finding or "").strip():
                errors.append(f"[Inv8] comparisons[{idx}] (analyzed) is missing finding text.")
        elif comp.status == ComparisonStatus.PROPOSED:
            if comp.comparison_id is not None:
                errors.append(f"[Inv8] comparisons[{idx}] (proposed) must have comparison_id=null, got {comp.comparison_id!r}.")
            if not (comp.decision_rule or "").strip():
                errors.append(f"[Inv8] comparisons[{idx}] (proposed) is missing decision_rule.")
            if comp.available_for_test_usd is not None:
                if abs(Decimal(str(comp.available_for_test_usd)) - unalloc) > Decimal("0.01"):
                    errors.append(
                        f"[Inv8] comparisons[{idx}].available_for_test_usd={comp.available_for_test_usd} != unallocated_budget_usd={unalloc}."
                    )
            if comp.estimated_cost_usd is not None and comp.available_for_test_usd is not None and comp.fits_budget is not None:
                expected_fit = Decimal(str(comp.available_for_test_usd)) >= Decimal(str(comp.estimated_cost_usd))
                if comp.fits_budget != expected_fit:
                    errors.append(
                        f"[Inv8] comparisons[{idx}].fits_budget={comp.fits_budget} contradicts available={comp.available_for_test_usd} vs estimated={comp.estimated_cost_usd}."
                    )
            if comp.fits_deadline is not None and not has_test_deadline:
                errors.append(
                    f"[Inv8] comparisons[{idx}].fits_deadline must be omitted/null when the request gives no test result deadline."
                )

    # --- Invariant 9: Creative Reference Grounding ---
    durs = media_durations_sec or {}
    for idx, cr in enumerate(plan.creative_recommendations):
        if cr.ad_variant_id is not None:
            ad_rec = dossier.ads.get(cr.ad_variant_id)
            if ad_rec is None:
                errors.append(f"[Inv9] creative_recommendations[{idx}].ad_variant_id={cr.ad_variant_id!r} not found.")
            elif ad_rec.ad_source != "campaign":
                errors.append(
                    f"[Inv9] creative_recommendations[{idx}].ad_variant_id={cr.ad_variant_id!r} must be a campaign ad or null (not peer)."
                )
        if cr.source_id is not None:
            if cr.source_id not in dossier.admissible_source_ids:
                errors.append(
                    f"[Inv9] creative_recommendations[{idx}].source_id={cr.source_id!r} is not an admissible ID for {req.case_id}."
                )
        if cr.reference and cr.ad_variant_id and cr.ad_variant_id in durs:
            dur = durs[cr.ad_variant_id]
            for ts in _extract_video_timestamps_sec(cr.reference):
                if ts < 0 or ts > dur + 1.0:
                    errors.append(
                        f"[Inv9] creative_recommendations[{idx}] timestamp {ts:.1f}s exceeds video duration {dur:.1f}s for {cr.ad_variant_id}."
                    )

    # --- Invariant 10: Serialization, Non-Empty Rationale & Rationale-vs-Allocation Consistency ---
    if not plan.rationale.strip():
        errors.append("[Inv10] rationale cannot be empty.")
    if "\n" in plan.rationale or "\r" in plan.rationale:
        warnings.append("[Inv10] rationale contains embedded newlines; will be normalized to single line.")
    if plan.allocations:
        r_low = plan.rationale.lower()
        zero_phrases = (
            "no current ad can go live",
            "no ad can go live",
            "cannot go live under",
            "receives no compliant rollout",
            "leave the entire budget unallocated",
            "leave all $",
            "allocate $0",
            "no rollout creative can launch",
        )
        if any(ph in r_low for ph in zero_phrases):
            funded_desc = [(a.ad_variant_id, a.scope.scope_id, a.allocation_usd) for a in plan.allocations]
            errors.append(
                f"[Inv10] Contradiction between rationale and allocations_json: rationale states no ad can go live / $0 allocated, "
                f"but allocations_json funds {funded_desc}. If all ads sharing a defective asset are blocked, call "
                f"apply_constraints_and_recompute to disqualify ALL affected ads (including shared-media variants); otherwise "
                f"align rationale with the funded allocation."
            )

    # Verify JSON compact serializability
    try:
        for field_name in ("allocations", "decision_metrics", "creative_recommendations", "comparisons", "evidence_refs"):
            raw = getattr(plan, field_name)
            payload = [item.model_dump(mode="json", exclude_none=False) for item in raw]
            s = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
            assert "\n" not in s and "\r" not in s
    except Exception as exc:
        errors.append(f"[Inv10] Compact single-line JSON serialization failed: {exc}")

    return VerificationResult(passed=(len(errors) == 0), errors=errors, warnings=warnings)
