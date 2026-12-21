"""Unified single-conversation bounded ReAct + deterministic guardrail orchestrator."""

from __future__ import annotations

import json
import re
import time
from typing import Any

from openai import APITimeoutError

from .config import AgentConfig, CODE_ROOT
from .dossier import CaseDossier, DatasetStore
from .llm_client import LLMClient
from .media import MediaManifestCache
from .schemas import (
    CampaignPlan,
    CaseTrace,
    ComparisonItem,
    ComparisonStatus,
    EvidenceRefItem,
    MarketingRequest,
    QualitativePlanDraft,
)
from .tools import CaseToolSession, TOOL_DEFINITIONS
from .verifier import verify_candidate_plan


def _load_prompt(name: str) -> str:
    p = CODE_ROOT / "prompts" / name
    if not p.is_file():
        raise FileNotFoundError(f"Required prompt template missing: {p}")
    return p.read_text(encoding="utf-8").strip()


def _detect_initial_complexity(dossier: CaseDossier) -> list[str]:
    """Identify upfront complexity triggers for transparent routing & reasoning-effort allocation."""
    q = dossier.request.question
    reasons: list[str] = []
    if dossier.ab_tests:
        reasons.append("completed_ab_test")
    if dossier.video_segments:
        reasons.append("video_segment_metrics")
    if dossier.peer_references or re.search(r"(?i)(peer|competitor|benchmark|delivery_\d+)", q):
        reasons.append("peer_reference")
    if re.search(r"(?i)(crop|top \d+%|storefront|address visible|playback window|served cut|brief for one new)", q):
        reasons.append("visual_or_crop_compliance")
    if re.search(r"(?i)(worst-case|adjudicated|unresolved)", q):
        reasons.append("worst_case_adjudication")
    if re.search(r"(?i)(no partial|full-budget|complete block|whole block)", q):
        reasons.append("discrete_whole_block")
    if any(re.search(r"(?i)(per arm|setup|media floor|delivery days|contribution|talent|keep both|dialog)", l["reason"]) for l in dossier.active_ad_limits):
        reasons.append("unstructured_ad_limit_terms")
    return reasons


def _compact_initial_context(dossier: CaseDossier, session: CaseToolSession) -> str:
    """Build a concise, zero-bloat JSON packet containing cutoff-safe facts + baseline deterministic math."""
    req = dossier.request
    # Only include relevant ads (delivered in case, mentioned in question, or peer ads for this campaign)
    delivered_ads = {d["ad_id"] for d in dossier.deliveries}
    mentioned_ads = set(re.findall(r"\bad_\d+\b", req.question))
    ads_slim = {
        aid: {
            "source": a.ad_source,
            "brand": a.brand,
            "copy": a.ad_copy,
            "cta": a.cta,
            "media": a.media_paths,
        }
        for aid, a in dossier.ads.items()
        if aid in delivered_ads or aid in mentioned_ads or a.ad_source == "peer"
    }

    payload: dict[str, Any] = {
        "request": {
            "case_id": req.case_id,
            "campaign_id": req.campaign_id,
            "question": req.question,
            "as_of": req.as_of,
            "decision_deadline": req.decision_deadline,
            "budget_usd": float(req.budget_usd),
            "objective": req.objective.value,
            "success_event": req.success_event,
            "outcome_value_usd": float(req.outcome_value_usd) if req.outcome_value_usd is not None else None,
            "incentive_cost_usd": float(req.incentive_cost_usd) if req.incentive_cost_usd is not None else None,
            "secondary_metric": req.secondary_metric,
            "secondary_operator": req.secondary_operator.value,
            "secondary_limit_pct": float(req.secondary_limit_pct),
        },
        "brief": {
            "title": dossier.brief.brand_title,
            "qualifying_outcome": dossier.brief.qualifying_outcome_text,
            "testing_allowance": dossier.brief.testing_allowance_text,
            "deadline_policy": dossier.brief.decision_deadline_text,
        },
        "eligible_scopes": [
            {k: s[k] for k in ("scope_id", "country", "region", "audience", "platform", "channel", "os", "language", "max_spend_usd") if s.get(k) is not None}
            for s in dossier.eligible_scopes
        ],
        "ineligible_scopes": [
            {k: s[k] for k in ("scope_id", "country", "region", "audience", "platform", "channel", "language") if s.get(k) is not None}
            for s in dossier.ineligible_scopes
        ],
        "ads": ads_slim,
        "active_ad_limits": dossier.active_ad_limits,
        "future_ad_limits_after_deadline": dossier.future_ad_limits,
        "baseline_deterministic_state": session.snapshot_deterministic_state(),
        "admissible_source_ids": sorted(dossier.admissible_source_ids.keys()),
    }
    if dossier.ab_tests:
        payload["ab_tests"] = dossier.ab_tests
    if dossier.video_segments:
        payload["video_segments"] = dossier.video_segments
    if dossier.peer_references:
        payload["preloaded_peer_references"] = dossier.peer_references
    # Include funnel reports ONLY if non-empty (context only, never qualifying outcomes)
    funnels = [
        {"report_id": o["report_id"], "delivery_id": o["delivery_id"], "event": o["event"], "count": o["count"]}
        for o in dossier.latest_outcomes.values()
        if o["stage"] == "funnel"
    ]
    if funnels:
        payload["funnel_context_only"] = funnels

    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


class CampaignAgentOrchestrator:
    """Runs the unified bounded ReAct + deterministic guardrail loop for one case."""

    def __init__(
        self,
        *,
        store: DatasetStore,
        media_cache: MediaManifestCache,
        llm: LLMClient,
        config: AgentConfig,
        enable_vision: bool = True,
        enable_verifier_retry: bool = True,
        enable_tier_escalation: bool = True,
    ) -> None:
        self.store = store
        self.media_cache = media_cache
        self.llm = llm
        self.config = config
        self.enable_vision = enable_vision
        self.enable_verifier_retry = enable_verifier_retry
        self.enable_tier_escalation = enable_tier_escalation

        self.p_system = _load_prompt("agent_system.md")
        self.p_vision = _load_prompt("creative_inspector.md")

    def solve_case(self, req: MarketingRequest) -> tuple[CampaignPlan, CaseTrace]:
        t0 = time.perf_counter()

        # Layer 1: Deterministic cutoff-safe dossier + baseline exact metrics/allocations
        dossier = self.store.build_case_dossier(req)
        session = CaseToolSession(
            dossier=dossier,
            store=self.store,
            media_cache=self.media_cache,
            llm=self.llm,
            config=self.config,
            vision_prompt=self.p_vision,
            enable_vision=self.enable_vision,
        )

        escalation_reasons = _detect_initial_complexity(dossier)
        is_complex = len(escalation_reasons) > 0
        active_model = self.config.fast_model
        tier_used = "fast"
        if is_complex and self.enable_tier_escalation and self.config.strong_model != active_model:
            active_model = self.config.strong_model
            tier_used = "proactive_strong"
        reasoning_effort = "low"

        user_msg = (
            f"Solve {req.case_id} (as_of={req.as_of}, decision_deadline={req.decision_deadline}).\n"
            f"If no visual/peer/constraint tools are needed, call `submit_campaign_plan` directly using the "
            f"verified baseline_deterministic_state. Otherwise inspect assets/peers and/or call "
            f"`apply_constraints_and_recompute` first, then call `submit_campaign_plan`.\n\n"
            f"Context JSON:\n{_compact_initial_context(dossier, session)}"
        )
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": self.p_system},
            {"role": "user", "content": user_msg},
        ]

        verifier_failures = 0
        max_turns = max(2, self.config.max_tool_turns)

        for turn in range(max_turns):
            # Escalate model tier if verifier rejected a draft and escalation is enabled
            turn_model = active_model
            if verifier_failures > 0 and self.enable_tier_escalation and self.config.strong_model != active_model:
                turn_model = self.config.strong_model
                tier_used = "escalated_strong"
                if "verifier_retry_escalation" not in escalation_reasons:
                    escalation_reasons.append("verifier_retry_escalation")

            # Force a tool call on the final turn if plan isn't submitted yet
            tool_choice: Any = "auto"
            if turn == max_turns - 1 and session.verified_plan is None:
                tool_choice = {"type": "function", "function": {"name": "submit_campaign_plan"}}

            turn_effort = "low" if (turn_model == "grok-4-7") else (reasoning_effort if verifier_failures == 0 else None)
            try:
                asst_text, tool_calls = self.llm.call_tool_turn(
                    case_id=req.case_id,
                    model=turn_model,
                    messages=messages,
                    tools=TOOL_DEFINITIONS,
                    max_tokens=4096,
                    tool_choice=tool_choice,
                    reasoning_effort=turn_effort,
                )
            except APITimeoutError:
                if turn_model != self.config.fast_model:
                    # Graceful timeout fallback from escalated strong model back to full-effort fast model
                    asst_text, tool_calls = self.llm.call_tool_turn(
                        case_id=req.case_id,
                        model=self.config.fast_model,
                        messages=messages,
                        tools=TOOL_DEFINITIONS,
                        max_tokens=4096,
                        tool_choice=tool_choice,
                        reasoning_effort=None,
                    )
                else:
                    raise

            if not tool_calls:
                # Model responded in text instead of calling submit_campaign_plan; prompt it directly once
                messages.append({"role": "assistant", "content": asst_text or "Ready to submit."})
                messages.append(
                    {
                        "role": "user",
                        "content": "Please call the `submit_campaign_plan` tool now with creative_recommendations, comparisons, evidence_refs, and rationale.",
                    }
                )
                continue

            messages.append(
                {
                    "role": "assistant",
                    "content": asst_text or None,
                    "tool_calls": [
                        {
                            "id": tc["id"],
                            "type": "function",
                            "function": {"name": tc["name"], "arguments": tc["arguments_raw"]},
                        }
                        for tc in tool_calls
                    ],
                }
            )

            stop_loop = False
            for tc in tool_calls:
                res = session.execute(tc["name"], tc["arguments"])
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": tc["id"],
                        "content": json.dumps(res, ensure_ascii=False, separators=(",", ":")),
                    }
                )
                if tc["name"] == "submit_campaign_plan":
                    if res.get("verified"):
                        stop_loop = True
                    else:
                        verifier_failures += 1
                        if (not self.enable_verifier_retry) or (verifier_failures > self.config.max_retries):
                            stop_loop = True
            if stop_loop:
                break

        fallback_triggered = False
        needs_human_review = False
        final_plan = session.verified_plan

        if final_plan is None:
            fallback_triggered = True
            needs_human_review = True
            final_plan = self._build_safe_repaired_plan(dossier, session)
            v_final = verify_candidate_plan(
                dossier=dossier,
                spec=session.spec,
                candidates=session.candidates,
                solution=session.solution,
                test_feasibility=session.test_feasibility,
                plan=final_plan,
                media_durations_sec=session.media_durations_sec,
                disqualified_ads=session.disqualified_ads,
            )
            session.verifier_attempts.append(v_final)

        u_sum = self.llm.tracker.case_summary(req.case_id)
        trace = CaseTrace(
            case_id=req.case_id,
            campaign_id=req.campaign_id,
            as_of=req.as_of,
            decision_deadline=req.decision_deadline,
            model_tier_used=tier_used,
            models_called=u_sum["models"],
            escalation_reasons=escalation_reasons,
            constraint_spec=session.spec,
            tool_calls=session.tool_traces,
            verifier_attempts=session.verifier_attempts,
            fallback_triggered=fallback_triggered,
            needs_human_review=needs_human_review,
            prompt_tokens=u_sum["prompt_tokens"],
            completion_tokens=u_sum["completion_tokens"],
            cached_tokens=u_sum["cached_tokens"],
            estimated_cost_usd=u_sum["cost_usd"],
            elapsed_sec=round(time.perf_counter() - t0, 3),
        )
        return final_plan, trace

    def _build_safe_repaired_plan(self, dossier: CaseDossier, session: CaseToolSession) -> CampaignPlan:
        """Deterministically prune any invalid citations/comparisons while preserving verified locked math."""
        req = dossier.request
        admissible = dossier.admissible_source_ids
        draft = session.last_draft or QualitativePlanDraft(rationale="")
        include_counts = bool(session.spec.test_slots or session.spec.worst_case_audit)
        locked_dm = [
            c.to_decision_metric(
                req.objective,
                req.secondary_metric,
                req.secondary_operator,
                req.secondary_limit_pct,
                include_counts=include_counts,
            )
            for c in session.candidates
            if c.eligible_scope
        ]

        clean_refs = [r for r in draft.evidence_refs if r.source_id.strip() in admissible and r.detail.strip()]
        if not clean_refs:
            clean_refs = [
                EvidenceRefItem(
                    source_id=req.case_id,
                    detail=f"Budget ${req.budget_usd} and {req.secondary_metric} {req.secondary_operator.value} {req.secondary_limit_pct}%.",
                )
            ]
            for c in session.candidates:
                if c.eligible_scope:
                    for rid in c.outcome_report_ids[:1]:
                        clean_refs.append(EvidenceRefItem(source_id=rid, detail=f"{c.ad_id} outcomes={c.qualifying_outcomes}"))
                    for rid in c.secondary_report_ids[:1]:
                        clean_refs.append(EvidenceRefItem(source_id=rid, detail=f"{c.ad_id} secondary={c.secondary_value_pct}%"))

        clean_crs = []
        for cr in draft.creative_recommendations:
            if cr.ad_variant_id is not None:
                ad = dossier.ads.get(cr.ad_variant_id)
                if ad is None or ad.ad_source != "campaign":
                    continue
            if cr.source_id is not None and cr.source_id not in admissible:
                cr.source_id = None
            clean_crs.append(cr)

        clean_comps: list[ComparisonItem] = []
        has_dl = any(s.result_deadline is not None for s in session.spec.test_slots)
        for comp in draft.comparisons:
            if not comp.arms or not comp.varied or not comp.held_fixed:
                continue
            if comp.status == ComparisonStatus.ANALYZED:
                if not comp.comparison_id or comp.comparison_id not in dossier.ab_tests or not (comp.finding or "").strip():
                    continue
            else:
                comp.comparison_id = None
                if not (comp.decision_rule or "").strip():
                    continue
                if not has_dl:
                    comp.fits_deadline = None
            clean_comps.append(comp)

        rationale = " ".join((draft.rationale or "").split()) or (
            f"Allocated funds strictly within eligible scopes, caps, and {req.secondary_metric} limit based on evidence visible by {req.as_of}."
        )
        return CampaignPlan(
            case_id=req.case_id,
            allocations=session.solution.allocations,
            unallocated_budget_usd=float(session.solution.unallocated_budget_usd),
            decision_metrics=locked_dm,
            creative_recommendations=clean_crs,
            comparisons=clean_comps,
            evidence_refs=clean_refs,
            rationale=rationale,
        )
