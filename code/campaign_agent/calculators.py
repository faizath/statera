"""Deterministic exact-arithmetic calculators (Decimal / Fraction) for metrics, A/B tests, and test feasibility."""

from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP
from fractions import Fraction
from typing import Any

from .dossier import CaseDossier
from .schemas import (
    CaseConstraintSpec,
    DecisionMetricItem,
    MetricStatus,
    ObjectiveType,
    PrimaryMetricOut,
    ScopeRef,
    SecondaryMetricOut,
    SecondaryOperator,
    TestSlotSpec,
)


def _round2(val: Decimal | Fraction) -> float:
    if isinstance(val, Fraction):
        d = Decimal(val.numerator) / Decimal(val.denominator)
    else:
        d = val
    return float(d.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _exact_limit_check(numerator: int, denominator: int, operator: SecondaryOperator, limit_pct: Decimal) -> bool:
    """Exact rational comparison (inclusive <= and >=) with zero floating-point boundary error."""
    rate_pct = Fraction(numerator * 100, denominator)
    lim_frac = Fraction(limit_pct)
    if operator == SecondaryOperator.LTE:
        return rate_pct <= lim_frac
    if operator == SecondaryOperator.GTE:
        return rate_pct >= lim_frac
    raise ValueError(f"Unsupported secondary_operator: {operator}")


@dataclass
class EvaluatedCandidate:
    ad_id: str
    scope_id: str
    eligible_scope: bool
    ad_source: str
    delivery_ids: list[str]
    spend_usd: Decimal
    qualifying_outcomes: int | None
    primary_status: MetricStatus
    primary_value: Decimal | None  # CPO (USD), net_value (USD), or count
    primary_unit: str  # "USD" | "count"
    efficiency_per_dollar: Fraction | None  # Higher is ALWAYS better for ranking!
    unit_value_usd: Decimal | None
    incentive_cost_usd: Decimal
    secondary_status: MetricStatus
    secondary_numerator: int | None
    secondary_denominator: int | None
    secondary_value_pct: float | None
    secondary_meets_limit: bool | None
    secondary_settles_on: str | None
    outcome_settles_on: str | None
    outcome_report_ids: list[str] = field(default_factory=list)
    secondary_report_ids: list[str] = field(default_factory=list)
    # Optional specialized fields
    worst_case_best_pct: float | None = None
    worst_case_max_pct: float | None = None
    worst_case_passes: bool | None = None
    worst_case_max_additional_tolerated: int | None = None
    projected_block_budget_usd: Decimal | None = None
    projected_outcomes: int | None = None
    projected_net_value_usd: Decimal | None = None
    pooling_blocked_reason: str | None = None
    notes: list[str] = field(default_factory=list)

    def to_decision_metric(self, req_objective: ObjectiveType, sec_name: str, sec_op: SecondaryOperator, sec_limit: Decimal, include_counts: bool = False) -> DecisionMetricItem:
        prim_val: float | None
        if self.primary_value is None:
            prim_val = None
        elif self.primary_unit == "count":
            prim_val = int(self.primary_value)
        else:
            prim_val = _round2(self.primary_value)

        prim = PrimaryMetricOut(
            name=req_objective.value,
            value=prim_val,
            unit="count" if self.primary_unit == "count" else "USD",
            status=self.primary_status,
        )
        sec_kwargs: dict[str, Any] = {
            "name": sec_name,
            "value": self.secondary_value_pct,
            "unit": "percent",
            "status": self.secondary_status,
            "operator": sec_op,
            "limit": float(sec_limit),
            "meets_limit": self.secondary_meets_limit,
        }
        if include_counts or self.secondary_numerator is not None:
            sec_kwargs["numerator"] = self.secondary_numerator
            sec_kwargs["denominator"] = self.secondary_denominator
        sec = SecondaryMetricOut(**sec_kwargs)

        extra: dict[str, Any] = {}
        if self.worst_case_best_pct is not None:
            extra["best_case_rate_pct"] = self.worst_case_best_pct
            extra["worst_case_rate_pct"] = self.worst_case_max_pct
            extra["max_additional_tolerated"] = self.worst_case_max_additional_tolerated
        if self.projected_outcomes is not None:
            extra["projected_outcomes"] = self.projected_outcomes
        if self.projected_net_value_usd is not None:
            extra["projected_net_value_usd"] = _round2(self.projected_net_value_usd)

        return DecisionMetricItem(
            ad_variant_id=self.ad_id,
            scope=ScopeRef(scope_id=self.scope_id),
            spend_usd=float(self.spend_usd),
            qualifying_outcomes=self.qualifying_outcomes,
            primary=prim,
            secondary=sec,
            **extra,
        )


def _resolve_unit_value(
    ad_id: str,
    dossier: CaseDossier,
    spec: CaseConstraintSpec,
) -> tuple[Decimal | None, Decimal]:
    """Resolve (unit_value_usd, incentive_cost_usd) for net_value calculations."""
    req = dossier.request
    incentive = req.incentive_cost_usd if req.incentive_cost_usd is not None else Decimal("0")

    # Prefer active per-ad signed contribution terms extracted from question / active ad_limits.reason
    for term in spec.per_ad_contributions:
        if term.ad_id == ad_id and term.approved_for_current_booking:
            if term.effective_on and term.effective_on > req.decision_deadline:
                continue
            eff_inc = Decimal("0") if term.already_net_of_incentive else incentive
            return term.unit_value_usd, eff_inc

    return req.outcome_value_usd, incentive


def evaluate_candidates(
    dossier: CaseDossier,
    spec: CaseConstraintSpec,
) -> list[EvaluatedCandidate]:
    """Compute exact primary & secondary metrics for every (scope_id, ad_id) delivery group in dossier."""
    req = dossier.request
    eligible_scope_ids = {s["scope_id"] for s in dossier.eligible_scopes}

    # Build map of comparison_id -> pooling_valid from spec.ab_assessments
    pooling_valid_by_comp: dict[str, tuple[bool, str]] = {
        a.comparison_id: (a.pooling_valid, a.reason) for a in spec.ab_assessments
    }

    # Map delivery_id -> comparison_id(s)
    deliv_to_comp: dict[str, list[str]] = defaultdict(list)
    for comp_id, rows in dossier.ab_tests.items():
        for r in rows:
            deliv_to_comp[r["delivery_id"]].append(comp_id)

    # Group deliveries by (scope_id, ad_id)
    grouped: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for d in dossier.deliveries:
        grouped[(d["scope_id"], d["ad_id"])].append(d)

    results: list[EvaluatedCandidate] = []

    for (scope_id, ad_id), dlist in sorted(grouped.items(), key=lambda kv: (kv[0][0], kv[0][1])):
        ad_rec = dossier.ads.get(ad_id)
        ad_source = ad_rec.ad_source if ad_rec else "campaign"

        # Check multi-delivery pooling validity
        active_deliveries = list(dlist)
        pooling_blocked_reason: str | None = None
        if len(dlist) > 1:
            for d in dlist:
                for comp_id in deliv_to_comp.get(d["delivery_id"], []):
                    p_ok, p_reason = pooling_valid_by_comp.get(comp_id, (True, ""))
                    if not p_ok:
                        pooling_blocked_reason = p_reason or f"Pooling invalid in {comp_id}"
                        # Use ONLY the first (uncontaminated) delivery instead of pooling
                        active_deliveries = [dlist[0]]
                        break
                if pooling_blocked_reason:
                    break

        spend_usd = sum((Decimal(str(d["spend_usd"])) for d in active_deliveries), Decimal("0"))
        d_ids = [d["delivery_id"] for d in active_deliveries]

        # Outcome aggregation (strictly stage == 'outcome' and event == req.success_event)
        outcome_counts: list[int] = []
        outcome_pending = False
        outcome_missing = False
        outcome_settles: str | None = None
        out_rids: list[str] = []

        for d in active_deliveries:
            o_row = dossier.latest_outcomes.get((d["delivery_id"], req.success_event))
            if o_row is None or o_row["stage"] != "outcome":
                outcome_missing = True
            else:
                out_rids.append(o_row["report_id"])
                if o_row["count"] is None:
                    outcome_pending = True
                    if o_row["settles_on"]:
                        outcome_settles = max(outcome_settles or "", o_row["settles_on"])
                else:
                    outcome_counts.append(int(o_row["count"]))

        if outcome_pending:
            qual_outcomes: int | None = None
            out_status = MetricStatus.PENDING
        elif outcome_missing or len(outcome_counts) != len(active_deliveries):
            qual_outcomes = None
            out_status = MetricStatus.UNAVAILABLE
        else:
            qual_outcomes = sum(outcome_counts)
            out_status = MetricStatus.CONFIRMED

        # Secondary metric aggregation
        sec_nums: list[int] = []
        sec_dens: list[int] = []
        sec_pending = False
        sec_missing = False
        sec_settles: str | None = None
        sec_rids: list[str] = []

        for d in active_deliveries:
            s_row = dossier.latest_secondary.get((d["delivery_id"], req.secondary_metric))
            if s_row is None:
                sec_missing = True
            else:
                sec_rids.append(s_row["report_id"])
                if s_row["numerator"] is None:
                    sec_pending = True
                    if s_row["settles_on"]:
                        sec_settles = max(sec_settles or "", s_row["settles_on"])
                    if s_row["denominator"] is not None:
                        sec_dens.append(int(s_row["denominator"]))
                else:
                    sec_nums.append(int(s_row["numerator"]))
                    sec_dens.append(int(s_row["denominator"]))

        sec_num: int | None = None
        sec_den: int | None = None
        sec_val_pct: float | None = None
        sec_meets: bool | None = None

        if sec_pending:
            sec_status = MetricStatus.PENDING
            sec_den = sum(sec_dens) if len(sec_dens) == len(active_deliveries) else None
        elif sec_missing or len(sec_nums) != len(active_deliveries):
            sec_status = MetricStatus.UNAVAILABLE
        else:
            sec_num = sum(sec_nums)
            sec_den = sum(sec_dens)
            if sec_den == 0:
                sec_status = MetricStatus.UNAVAILABLE
            else:
                sec_status = MetricStatus.CONFIRMED
                sec_val_pct = _round2(Fraction(sec_num * 100, sec_den))
                sec_meets = _exact_limit_check(sec_num, sec_den, req.secondary_operator, req.secondary_limit_pct)

        # Primary metric calculation
        unit_val, inc_cost = _resolve_unit_value(ad_id, dossier, spec)
        prim_status = out_status
        prim_val: Decimal | None = None
        prim_unit = "count" if req.objective == ObjectiveType.MAX_CONFIRMED_OUTCOMES else "USD"
        eff_per_dollar: Fraction | None = None

        if qual_outcomes is not None:
            if req.objective == ObjectiveType.COST_PER_OUTCOME:
                if qual_outcomes == 0:
                    prim_status = MetricStatus.UNAVAILABLE
                    prim_val = None
                    eff_per_dollar = None
                else:
                    prim_status = MetricStatus.CONFIRMED
                    prim_val = spend_usd / Decimal(qual_outcomes)
                    # Higher outcomes per dollar == lower CPO
                    eff_per_dollar = Fraction(qual_outcomes, 1) / Fraction(spend_usd) if spend_usd > 0 else None
            elif req.objective == ObjectiveType.MAX_CONFIRMED_OUTCOMES:
                prim_status = MetricStatus.CONFIRMED
                prim_val = Decimal(qual_outcomes)
                eff_per_dollar = Fraction(qual_outcomes, 1) / Fraction(spend_usd) if spend_usd > 0 else None
            elif req.objective == ObjectiveType.NET_VALUE:
                if unit_val is None:
                    prim_status = MetricStatus.UNAVAILABLE
                    prim_val = None
                else:
                    net_val = Decimal(qual_outcomes) * (unit_val - inc_cost) - spend_usd
                    prim_status = MetricStatus.CONFIRMED
                    prim_val = net_val
                    eff_per_dollar = Fraction(net_val) / Fraction(spend_usd) if spend_usd > 0 else None

        # Worst-case partial-adjudication check (e.g., case_642 / case_643)
        wc_best: float | None = None
        wc_max: float | None = None
        wc_passes: bool | None = None
        wc_tol: int | None = None
        wc = spec.worst_case_audit
        if wc is not None and scope_id in eligible_scope_ids:
            matches_target = False
            if wc.target_ad_id and wc.target_ad_id == ad_id:
                matches_target = True
            elif wc.target_scope_id and wc.target_scope_id == scope_id and sec_status == MetricStatus.PENDING:
                matches_target = True
            elif wc.target_ad_id is None and sec_status == MetricStatus.PENDING:
                matches_target = True
            if matches_target and wc.cohort_size > 0:
                best_f = Fraction(wc.observed_events * 100, wc.cohort_size)
                worst_num = wc.observed_events + wc.unresolved_count * wc.max_additional_per_unresolved
                worst_f = Fraction(worst_num * 100, wc.cohort_size)
                wc_best = _round2(best_f)
                wc_max = _round2(worst_f)
                wc_passes = _exact_limit_check(worst_num, wc.cohort_size, req.secondary_operator, req.secondary_limit_pct)
                # Max additional events tolerated under <= limit
                if req.secondary_operator == SecondaryOperator.LTE:
                    max_total = int((Fraction(req.secondary_limit_pct) * wc.cohort_size) // 100)
                    wc_tol = max(0, max_total - wc.observed_events)
                if wc.require_worst_case_pass:
                    sec_meets = wc_passes

        # Discrete whole-block projection (e.g., case_54 / case_59 / case_145 / case_245)
        proj_block_budget: Decimal | None = None
        proj_outcomes: int | None = None
        proj_net_val: Decimal | None = None
        if spec.discrete_whole_blocks_only and scope_id in eligible_scope_ids and qual_outcomes is not None and spend_usd > 0:
            lim = dossier.governing_ad_limits.get((scope_id, ad_id))
            sc = dossier.scope_by_id(scope_id)
            block_amt: Decimal | None = None
            if lim and lim["max_spend_usd"] is not None:
                block_amt = Decimal(str(lim["max_spend_usd"]))
            elif sc and sc["max_spend_usd"] is not None:
                block_amt = Decimal(str(sc["max_spend_usd"]))
            else:
                block_amt = req.budget_usd
            if block_amt is not None and block_amt > 0:
                proj_block_budget = block_amt
                exact_proj = Fraction(block_amt) * Fraction(qual_outcomes, 1) / Fraction(spend_usd)
                proj_outcomes = math.floor(exact_proj) if spec.round_projected_outcomes_down else round(float(exact_proj))
                if req.objective == ObjectiveType.NET_VALUE and unit_val is not None:
                    proj_net_val = Decimal(proj_outcomes) * (unit_val - inc_cost) - block_amt

        notes: list[str] = []
        if pooling_blocked_reason:
            notes.append(f"POOLING_BLOCKED: {pooling_blocked_reason}")
        if sec_status == MetricStatus.PENDING and sec_settles:
            cmp_dl = "before/by" if sec_settles <= req.decision_deadline else "after"
            notes.append(f"Secondary report pending; settles_on={sec_settles} ({cmp_dl} decision_deadline={req.decision_deadline})")
        if out_status == MetricStatus.PENDING and outcome_settles:
            notes.append(f"Outcome report pending; settles_on={outcome_settles}")
        if qual_outcomes == 0 and out_status == MetricStatus.CONFIRMED:
            notes.append("Settled qualifying outcomes count is confirmed 0 (CPO unavailable).")

        results.append(
            EvaluatedCandidate(
                ad_id=ad_id,
                scope_id=scope_id,
                eligible_scope=(scope_id in eligible_scope_ids),
                ad_source=ad_source,
                delivery_ids=d_ids,
                spend_usd=spend_usd,
                qualifying_outcomes=qual_outcomes,
                primary_status=prim_status,
                primary_value=prim_val,
                primary_unit=prim_unit,
                efficiency_per_dollar=eff_per_dollar,
                unit_value_usd=unit_val,
                incentive_cost_usd=inc_cost,
                secondary_status=sec_status,
                secondary_numerator=sec_num,
                secondary_denominator=sec_den,
                secondary_value_pct=sec_val_pct,
                secondary_meets_limit=sec_meets,
                secondary_settles_on=sec_settles,
                outcome_settles_on=outcome_settles,
                outcome_report_ids=out_rids,
                secondary_report_ids=sec_rids,
                worst_case_best_pct=wc_best,
                worst_case_max_pct=wc_max,
                worst_case_passes=wc_passes,
                worst_case_max_additional_tolerated=wc_tol,
                projected_block_budget_usd=proj_block_budget,
                projected_outcomes=proj_outcomes,
                projected_net_value_usd=proj_net_val,
                pooling_blocked_reason=pooling_blocked_reason,
                notes=notes,
            )
        )

    return results


def summarize_ab_tests(
    dossier: CaseDossier,
    spec: CaseConstraintSpec,
) -> list[dict[str, Any]]:
    """Compute exact per-arm primary & secondary results for every admissible ab_test in dossier."""
    req = dossier.request
    deliv_map = {d["delivery_id"]: d for d in dossier.deliveries}
    assess_map = {a.comparison_id: a for a in spec.ab_assessments}

    summaries: list[dict[str, Any]] = []
    for comp_id, rows in sorted(dossier.ab_tests.items()):
        assessment = assess_map.get(comp_id)
        pooling_valid = assessment.pooling_valid if assessment is not None else True

        by_arm: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for r in rows:
            by_arm[r["arm_id"]].append(r)

        arms_out: list[dict[str, Any]] = []
        for arm_id, arm_rows in sorted(by_arm.items()):
            d_ids = [r["delivery_id"] for r in arm_rows]
            per_deliv: list[dict[str, Any]] = []
            tot_spend = Decimal("0")
            tot_out = 0
            any_out_missing_or_pending = False
            tot_num = 0
            tot_den = 0
            any_sec_missing_or_pending = False

            for did in d_ids:
                d = deliv_map.get(did)
                if not d:
                    continue
                sp = Decimal(str(d["spend_usd"]))
                o_row = dossier.latest_outcomes.get((did, req.success_event))
                s_row = dossier.latest_secondary.get((did, req.secondary_metric))

                o_cnt = int(o_row["count"]) if (o_row and o_row["stage"] == "outcome" and o_row["count"] is not None) else None
                s_num = int(s_row["numerator"]) if (s_row and s_row["numerator"] is not None) else None
                s_den = int(s_row["denominator"]) if (s_row and s_row["denominator"] is not None) else None

                d_cpo = _round2(sp / Decimal(o_cnt)) if (o_cnt and o_cnt > 0) else None
                d_sec_pct = _round2(Fraction(s_num * 100, s_den)) if (s_num is not None and s_den and s_den > 0) else None
                d_sec_pass = (
                    _exact_limit_check(s_num, s_den, req.secondary_operator, req.secondary_limit_pct)
                    if (s_num is not None and s_den and s_den > 0)
                    else None
                )

                per_deliv.append(
                    {
                        "delivery_id": did,
                        "ad_id": d["ad_id"],
                        "scope_id": d["scope_id"],
                        "spend_usd": float(sp),
                        "qualifying_outcomes": o_cnt,
                        "cost_per_outcome_usd": d_cpo,
                        "secondary_numerator": s_num,
                        "secondary_denominator": s_den,
                        "secondary_rate_pct": d_sec_pct,
                        "meets_limit": d_sec_pass,
                        "outcome_report_id": o_row["report_id"] if o_row else None,
                        "secondary_report_id": s_row["report_id"] if s_row else None,
                    }
                )
                tot_spend += sp
                if o_cnt is None:
                    any_out_missing_or_pending = True
                else:
                    tot_out += o_cnt
                if s_num is None or s_den is None:
                    any_sec_missing_or_pending = True
                else:
                    tot_num += s_num
                    tot_den += s_den

            pooled_summary = None
            if len(d_ids) > 1 and pooling_valid:
                p_cpo = _round2(tot_spend / Decimal(tot_out)) if (not any_out_missing_or_pending and tot_out > 0) else None
                p_sec_pct = (
                    _round2(Fraction(tot_num * 100, tot_den))
                    if (not any_sec_missing_or_pending and tot_den > 0)
                    else None
                )
                p_sec_pass = (
                    _exact_limit_check(tot_num, tot_den, req.secondary_operator, req.secondary_limit_pct)
                    if (not any_sec_missing_or_pending and tot_den > 0)
                    else None
                )
                pooled_summary = {
                    "spend_usd": float(tot_spend),
                    "qualifying_outcomes": None if any_out_missing_or_pending else tot_out,
                    "cost_per_outcome_usd": p_cpo,
                    "secondary_numerator": None if any_sec_missing_or_pending else tot_num,
                    "secondary_denominator": None if any_sec_missing_or_pending else tot_den,
                    "secondary_rate_pct": p_sec_pct,
                    "meets_limit": p_sec_pass,
                }

            arms_out.append(
                {
                    "arm_id": arm_id,
                    "delivery_ids": d_ids,
                    "multi_delivery": len(d_ids) > 1,
                    "per_delivery": per_deliv,
                    "pooled": pooled_summary,
                    "assignment_method": [r["assignment_method"] for r in arm_rows],
                    "changed_element": arm_rows[0]["changed_element"],
                    "held_fixed": arm_rows[0]["held_fixed"],
                }
            )

        summaries.append(
            {
                "comparison_id": comp_id,
                "pooling_valid": pooling_valid,
                "is_confounded": assessment.is_confounded if assessment else False,
                "arms": arms_out,
            }
        )

    return summaries


def evaluate_test_slot_feasibility(
    slot: TestSlotSpec,
    unallocated_budget_usd: Decimal,
) -> dict[str, Any]:
    """Deterministic cost, sample-pool, clearance, and day-0 calendar feasibility calculator."""
    est_cost: Decimal | None = None
    if slot.total_cost_usd is not None:
        est_cost = slot.total_cost_usd
    elif slot.media_per_arm_usd is not None:
        est_cost = Decimal("2") * slot.media_per_arm_usd + slot.one_time_fee_usd

    fits_budget: bool | None = None
    if est_cost is not None:
        fits_budget = unallocated_budget_usd >= est_cost

    pool_ok: bool | None = None
    if slot.required_per_arm is not None and slot.available_pool_per_arm is not None:
        pool_ok = slot.available_pool_per_arm >= slot.required_per_arm

    delivery_days: int | None = None
    if slot.required_per_arm is not None and slot.daily_assign_per_arm is not None and slot.daily_assign_per_arm > 0:
        delivery_days = math.ceil(slot.required_per_arm / slot.daily_assign_per_arm)

    effective_start: date | None = None
    if slot.start_date:
        effective_start = date.fromisoformat(slot.start_date)
    if slot.talent_clearance_date:
        tc_date = date.fromisoformat(slot.talent_clearance_date)
        effective_start = max(effective_start, tc_date) if effective_start else tc_date

    result_date: str | None = None
    if effective_start is not None and delivery_days is not None and slot.review_days is not None:
        # Start date is day zero; add full delivery days then full review days
        rd = effective_start + timedelta(days=delivery_days + slot.review_days)
        result_date = rd.isoformat()

    fits_deadline: bool | None = None
    if slot.result_deadline:
        dl = date.fromisoformat(slot.result_deadline)
        if pool_ok is False:
            fits_deadline = False
        elif result_date is not None:
            fits_deadline = date.fromisoformat(result_date) <= dl

    overall_feasible = True
    if fits_budget is False or pool_ok is False or fits_deadline is False:
        overall_feasible = False

    out: dict[str, Any] = {
        "slot_name": slot.slot_name,
        "source_id": slot.source_id,
        "estimated_cost_usd": float(est_cost) if est_cost is not None else None,
        "available_for_test_usd": float(unallocated_budget_usd),
        "fits_budget": fits_budget,
        "required_per_arm": slot.required_per_arm,
        "available_pool_per_arm": slot.available_pool_per_arm,
        "pool_sufficient": pool_ok,
        "delivery_days": delivery_days,
        "review_days": slot.review_days,
        "effective_start_date": effective_start.isoformat() if effective_start else None,
        "result_date": result_date,
        "result_deadline": slot.result_deadline,
        "overall_feasible": overall_feasible,
    }
    if slot.result_deadline is not None:
        out["fits_deadline"] = fits_deadline
    return out


def evaluate_all_test_slots(
    slots: list[TestSlotSpec],
    unallocated_budget_usd: Decimal,
) -> list[dict[str, Any]]:
    return [evaluate_test_slot_feasibility(s, unallocated_budget_usd) for s in slots]
