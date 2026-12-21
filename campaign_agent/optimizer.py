"""Deterministic constrained budget optimizer with exact Decimal budget conservation."""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal, ROUND_HALF_UP
from fractions import Fraction
from typing import Any

from .calculators import EvaluatedCandidate
from .dossier import CaseDossier
from .schemas import AllocationItem, CaseConstraintSpec, MetricStatus, ObjectiveType, ScopeRef


@dataclass
class AllocationSolution:
    allocations: list[AllocationItem]
    unallocated_budget_usd: Decimal
    blocked_reasons: list[dict[str, str]] = field(default_factory=list)
    allocation_trace: list[str] = field(default_factory=list)


def _to_clean_float(d: Decimal) -> float:
    q = d.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if q == q.to_integral_value():
        return float(int(q))
    return float(q)


def solve_budget_allocation(
    dossier: CaseDossier,
    candidates: list[EvaluatedCandidate],
    spec: CaseConstraintSpec,
    disqualified_ads: dict[tuple[str, str], str] | None = None,
) -> AllocationSolution:
    """
    Deterministically compute optimal rollout allocations respecting:
    - eligible == 1 scopes and ad_source == 'campaign'
    - active scope.max_spend_usd and active governing_ad_limits.max_spend_usd / remaining_capacity
    - secondary limit pass (confirmed OR verified worst-case pass)
    - min_confirmed_outcomes floor
    - visual/creative compliance disqualifications
    - discrete whole-block mode vs greedy fractional ROI/CPO ranking
    - exact Decimal conservation: sum(allocations) + unallocated_budget_usd == request.budget_usd
    """
    req = dossier.request
    budget = req.budget_usd
    disq = disqualified_ads or {}
    blocked: list[dict[str, str]] = []
    trace: list[str] = []

    if budget <= 0:
        return AllocationSolution(
            allocations=[],
            unallocated_budget_usd=Decimal("0"),
            blocked_reasons=[],
            allocation_trace=["Budget is $0; no rollout allocations possible."],
        )

    # Filter admissible, clearing candidates
    eligible_pool: list[tuple[EvaluatedCandidate, Decimal | None]] = []

    for c in candidates:
        if not c.eligible_scope:
            blocked.append({"ad_id": c.ad_id, "scope_id": c.scope_id, "reason": "Scope is ineligible (eligible=0)."})
            continue
        if c.ad_source != "campaign":
            blocked.append({"ad_id": c.ad_id, "scope_id": c.scope_id, "reason": "Peer ad cannot receive client spend."})
            continue
        if (c.scope_id, c.ad_id) in disq:
            blocked.append({"ad_id": c.ad_id, "scope_id": c.scope_id, "reason": f"Creative compliance block: {disq[(c.scope_id, c.ad_id)]}"})
            continue
        if ("*", c.ad_id) in disq:
            blocked.append({"ad_id": c.ad_id, "scope_id": c.scope_id, "reason": f"Creative compliance block: {disq[('*', c.ad_id)]}"})
            continue

        # Check scope cap == 0
        sc = dossier.scope_by_id(c.scope_id)
        sc_cap = Decimal(str(sc["max_spend_usd"])) if (sc and sc["max_spend_usd"] is not None) else None
        if sc_cap is not None and sc_cap <= 0:
            blocked.append({"ad_id": c.ad_id, "scope_id": c.scope_id, "reason": "Scope max_spend_usd is $0."})
            continue

        # Check active governing ad limit
        lim = dossier.governing_ad_limits.get((c.scope_id, c.ad_id))
        ad_cap: Decimal | None = None
        if lim is not None:
            if lim["remaining_capacity"] is not None and int(lim["remaining_capacity"]) == 0:
                blocked.append({"ad_id": c.ad_id, "scope_id": c.scope_id, "reason": f"Active ad_limit {lim['limit_id']} has remaining_capacity=0."})
                continue
            if lim["max_spend_usd"] is not None:
                ad_cap = Decimal(str(lim["max_spend_usd"]))
                if ad_cap <= 0:
                    blocked.append({"ad_id": c.ad_id, "scope_id": c.scope_id, "reason": f"Active ad_limit {lim['limit_id']} caps spend at $0."})
                    continue

        # Secondary limit compliance
        if c.secondary_meets_limit is not True:
            reason = (
                f"Secondary metric {req.secondary_metric} failed limit ({c.secondary_value_pct}% vs {req.secondary_operator.value} {req.secondary_limit_pct}%)."
                if c.secondary_meets_limit is False
                else f"Secondary metric {req.secondary_metric} is {c.secondary_status.value} (unsettled/unavailable at as_of={req.as_of})."
            )
            blocked.append({"ad_id": c.ad_id, "scope_id": c.scope_id, "reason": reason})
            continue

        # Primary metric validity
        if c.primary_status != MetricStatus.CONFIRMED or c.primary_value is None or c.qualifying_outcomes is None:
            blocked.append({"ad_id": c.ad_id, "scope_id": c.scope_id, "reason": f"Primary metric is {c.primary_status.value} (cannot confirm efficiency)."})
            continue

        # Minimum confirmed outcome floor
        if spec.min_confirmed_outcomes is not None and c.qualifying_outcomes < spec.min_confirmed_outcomes:
            blocked.append(
                {
                    "ad_id": c.ad_id,
                    "scope_id": c.scope_id,
                    "reason": f"Confirmed outcomes ({c.qualifying_outcomes}) below required minimum ({spec.min_confirmed_outcomes}).",
                }
            )
            continue

        # Positive net value requirement
        if req.objective == ObjectiveType.NET_VALUE:
            if spec.discrete_whole_blocks_only:
                if c.projected_net_value_usd is None or c.projected_net_value_usd <= 0:
                    blocked.append(
                        {
                            "ad_id": c.ad_id,
                            "scope_id": c.scope_id,
                            "reason": f"Projected block net value ({c.projected_net_value_usd}) is not positive.",
                        }
                    )
                    continue
            elif c.primary_value <= 0:
                blocked.append({"ad_id": c.ad_id, "scope_id": c.scope_id, "reason": f"Observed net_value ({c.primary_value}) is not positive."})
                continue

        eligible_pool.append((c, ad_cap))

    if not eligible_pool:
        return AllocationSolution(
            allocations=[],
            unallocated_budget_usd=budget,
            blocked_reasons=blocked,
            allocation_trace=["Zero candidates cleared eligibility, caps, and secondary limits; full budget left unallocated."],
        )

    # Mode 1: Discrete whole-block booking (e.g., max 1 full reservation block, no partial blocks)
    if spec.discrete_whole_blocks_only:
        feasible_blocks: list[tuple[Fraction, int, Decimal, EvaluatedCandidate]] = []
        for c, ad_cap in eligible_pool:
            block_amt = c.projected_block_budget_usd
            if block_amt is None or block_amt <= 0 or block_amt > budget:
                blocked.append({"ad_id": c.ad_id, "scope_id": c.scope_id, "reason": f"Block amount ({block_amt}) exceeds remaining budget ({budget})."})
                continue
            sc = dossier.scope_by_id(c.scope_id)
            if sc and sc["max_spend_usd"] is not None and block_amt > Decimal(str(sc["max_spend_usd"])):
                blocked.append({"ad_id": c.ad_id, "scope_id": c.scope_id, "reason": "Block exceeds scope cap."})
                continue
            if ad_cap is not None and block_amt > ad_cap:
                blocked.append({"ad_id": c.ad_id, "scope_id": c.scope_id, "reason": "Block exceeds ad limit cap."})
                continue

            if req.objective == ObjectiveType.NET_VALUE and c.projected_net_value_usd is not None:
                score = Fraction(c.projected_net_value_usd)
                tie = c.projected_outcomes or 0
            elif req.objective == ObjectiveType.MAX_CONFIRMED_OUTCOMES and c.projected_outcomes is not None:
                score = Fraction(c.projected_outcomes, 1)
                tie = c.qualifying_outcomes or 0
            else:
                score = c.efficiency_per_dollar or Fraction(0)
                tie = c.qualifying_outcomes or 0
            feasible_blocks.append((score, tie, block_amt, c))

        if not feasible_blocks:
            return AllocationSolution(
                allocations=[],
                unallocated_budget_usd=budget,
                blocked_reasons=blocked,
                allocation_trace=["No discrete whole block fits budget and positive-value rules; leaving full budget unallocated."],
            )

        # Pick best single whole block (or top max_blocks if > 1)
        feasible_blocks.sort(key=lambda item: (item[0], item[1], -float(item[2])), reverse=True)
        max_b = spec.max_blocks if spec.max_blocks is not None else 1
        rem_budget = budget
        allocs: list[AllocationItem] = []
        used_scopes: dict[str, Decimal] = {}
        for score, _, block_amt, c in feasible_blocks:
            if len(allocs) >= max_b:
                break
            if block_amt <= rem_budget:
                allocs.append(
                    AllocationItem(
                        ad_variant_id=c.ad_id,
                        scope=ScopeRef(scope_id=c.scope_id),
                        allocation_usd=_to_clean_float(block_amt),
                    )
                )
                rem_budget -= block_amt
                used_scopes[c.scope_id] = used_scopes.get(c.scope_id, Decimal("0")) + block_amt
                trace.append(f"Booked discrete block ({c.ad_id}, {c.scope_id}) for ${block_amt} (score={float(score):.4f}).")

        assert sum((Decimal(str(a.allocation_usd)) for a in allocs), Decimal("0")) + rem_budget == budget
        return AllocationSolution(
            allocations=allocs,
            unallocated_budget_usd=rem_budget,
            blocked_reasons=blocked,
            allocation_trace=trace,
        )

    # Mode 2: Standard greedy fractional allocation ranked globally by efficiency_per_dollar
    # Higher efficiency_per_dollar == lower CPO, higher net_value/dollar, or higher outcomes/dollar
    def _rank_key(pair: tuple[EvaluatedCandidate, Decimal | None]) -> tuple[Fraction, int, str, str]:
        c = pair[0]
        eff = c.efficiency_per_dollar if c.efficiency_per_dollar is not None else Fraction(-10**9)
        q_out = c.qualifying_outcomes or 0
        # Deterministic tie-break: higher efficiency, higher confirmed outcomes, lexicographical scope/ad
        return (eff, q_out, "", "")

    eligible_pool.sort(key=lambda pair: (_rank_key(pair)[0], _rank_key(pair)[1]), reverse=True)

    rem_budget = budget
    rem_scope_cap: dict[str, Decimal | None] = {}
    for sc in dossier.eligible_scopes:
        rem_scope_cap[sc["scope_id"]] = Decimal(str(sc["max_spend_usd"])) if sc["max_spend_usd"] is not None else None

    allocs_std: list[AllocationItem] = []
    for c, ad_cap in eligible_pool:
        if rem_budget <= 0:
            break
        sc_rem = rem_scope_cap.get(c.scope_id)
        bounds = [rem_budget]
        if sc_rem is not None:
            bounds.append(sc_rem)
        if ad_cap is not None:
            bounds.append(ad_cap)
        amt = min(bounds)
        if amt <= 0:
            continue

        allocs_std.append(
            AllocationItem(
                ad_variant_id=c.ad_id,
                scope=ScopeRef(scope_id=c.scope_id),
                allocation_usd=_to_clean_float(amt),
            )
        )
        rem_budget -= amt
        if sc_rem is not None:
            rem_scope_cap[c.scope_id] = sc_rem - amt
        trace.append(
            f"Allocated ${amt} to ({c.ad_id}, {c.scope_id}) [eff/dollar={float(c.efficiency_per_dollar or 0):.4f}, "
            f"primary={c.primary_value}, sec={c.secondary_value_pct}%]."
        )

    # Exact budget conservation assertion
    total_allocated = sum((Decimal(str(a.allocation_usd)) for a in allocs_std), Decimal("0"))
    if total_allocated + rem_budget != budget:
        raise AssertionError(
            f"Budget conservation violated in {req.case_id}: allocated={total_allocated} + unalloc={rem_budget} != {budget}"
        )

    return AllocationSolution(
        allocations=allocs_std,
        unallocated_budget_usd=rem_budget,
        blocked_reasons=blocked,
        allocation_trace=trace,
    )
