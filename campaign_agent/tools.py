"""Bounded cutoff-enforcing tool registry for the unified single-conversation agent loop."""

from __future__ import annotations

import json
import time
from decimal import Decimal
from typing import Any

from pydantic import ValidationError

from .calculators import (
    EvaluatedCandidate,
    evaluate_all_test_slots,
    evaluate_candidates,
    summarize_ab_tests,
)
from .config import AgentConfig
from .dossier import CaseDossier, DatasetStore
from .llm_client import LLMClient
from .media import MediaManifestCache, prepare_media_bundle
from .optimizer import AllocationSolution, solve_budget_allocation
from .schemas import (
    ABPoolingAssessment,
    CampaignPlan,
    CaseConstraintSpec,
    ComparisonStatus,
    CreativeManifest,
    PerAdContributionTerm,
    QualitativePlanDraft,
    TestSlotSpec,
    ToolCallTrace,
    VerificationResult,
    WorstCaseAuditSpec,
)
from .verifier import verify_candidate_plan


TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "inspect_creative_asset",
            "description": (
                "Inspect an ad's copy, CTA, image(s), multi-image carousel, cropped image region, or video keyframes "
                "using the sha256-cached VLM inspector. Call when visual details, storefront addresses, crops, video "
                "timestamps, language, creative edits, or new briefs affect the decision."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "ad_id": {"type": "string", "description": "Ad ID (e.g., 'ad_13')."},
                    "crop_top_pct": {
                        "type": ["number", "null"],
                        "description": "Optional top vertical crop fraction (e.g., 0.76 for top 76%). Null/omit for full image.",
                    },
                    "time_window_start_ms": {"type": ["integer", "null"]},
                    "time_window_end_ms": {"type": ["integer", "null"]},
                    "check_criteria": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional specific compliance questions to verify strictly from visible pixels/frames.",
                    },
                },
                "required": ["ad_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "inspect_peer_reference",
            "description": (
                "Inspect a peer/competitor delivery or brand strictly <= as_of and run benchmark comparability audit "
                "(goal/measurement_definition, market/audience, measurement window)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "delivery_id": {"type": ["string", "null"]},
                    "brand": {"type": ["string", "null"]},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "apply_constraints_and_recompute",
            "description": (
                "Apply extracted unstructured business rules (per-ad contribution terms, discrete whole blocks, "
                "min confirmed outcomes, worst-case audit cohort, A/B pooling validity, test pricing/schedule slots, "
                "or visually disqualified ads) and immediately recompute exact deterministic metrics, allocations, "
                "A/B summaries, and test feasibility."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "per_ad_contributions": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "ad_id": {"type": "string"},
                                "unit_value_usd": {"type": "number"},
                                "effective_on": {"type": ["string", "null"]},
                                "approved_for_current_booking": {"type": "boolean"},
                                "already_net_of_incentive": {"type": "boolean"},
                                "source_id": {"type": ["string", "null"]},
                            },
                            "required": ["ad_id", "unit_value_usd"],
                        },
                    },
                    "discrete_whole_blocks_only": {"type": "boolean"},
                    "max_blocks": {"type": ["integer", "null"]},
                    "project_outcomes_by_block_budget": {"type": "boolean"},
                    "round_projected_outcomes_down": {"type": "boolean"},
                    "require_positive_net_value": {"type": "boolean"},
                    "min_confirmed_outcomes": {"type": ["integer", "null"]},
                    "worst_case_audit": {
                        "type": ["object", "null"],
                        "properties": {
                            "target_ad_id": {"type": ["string", "null"]},
                            "target_scope_id": {"type": ["string", "null"]},
                            "cohort_size": {"type": "integer"},
                            "adjudicated_count": {"type": "integer"},
                            "unresolved_count": {"type": "integer"},
                            "observed_events": {"type": "integer"},
                            "max_additional_per_unresolved": {"type": "integer"},
                            "require_worst_case_pass": {"type": "boolean"},
                        },
                        "required": ["cohort_size", "adjudicated_count", "unresolved_count", "observed_events"],
                    },
                    "ab_assessments": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "comparison_id": {"type": "string"},
                                "pooling_valid": {"type": "boolean"},
                                "is_confounded": {"type": "boolean"},
                                "reason": {"type": "string"},
                            },
                            "required": ["comparison_id", "pooling_valid"],
                        },
                    },
                    "test_slots": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "slot_name": {"type": "string"},
                                "source_id": {"type": ["string", "null"]},
                                "start_date": {"type": ["string", "null"]},
                                "total_cost_usd": {"type": ["number", "null"]},
                                "media_per_arm_usd": {"type": ["number", "null"]},
                                "one_time_fee_usd": {"type": "number"},
                                "required_per_arm": {"type": ["integer", "null"]},
                                "available_pool_per_arm": {"type": ["integer", "null"]},
                                "daily_assign_per_arm": {"type": ["integer", "null"]},
                                "review_days": {"type": ["integer", "null"]},
                                "talent_clearance_date": {"type": ["string", "null"]},
                                "result_deadline": {"type": ["string", "null"]},
                            },
                        },
                    },
                    "disqualified_ads": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "scope_id": {"type": "string", "description": "Scope ID or '*' for all scopes."},
                                "ad_id": {"type": "string"},
                                "reason": {"type": "string"},
                            },
                            "required": ["scope_id", "ad_id", "reason"],
                        },
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "submit_campaign_plan",
            "description": (
                "Submit the qualitative sections of the final campaign plan. Numeric allocations, unallocated_budget_usd, "
                "and decision_metrics are automatically locked to the latest deterministic solver outputs, and the "
                "10-invariant Final Verification Pass runs immediately. Fix any reported errors if verified=false."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "creative_recommendations": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "ad_variant_id": {"type": ["string", "null"]},
                                "element": {"type": "string"},
                                "proposed_change": {"type": "string"},
                                "reference": {"type": ["string", "null"]},
                                "reason": {"type": ["string", "null"]},
                                "source_id": {"type": ["string", "null"]},
                            },
                            "required": ["ad_variant_id", "element", "proposed_change"],
                        },
                    },
                    "comparisons": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "status": {"type": "string", "enum": ["analyzed", "proposed"]},
                                "comparison_id": {"type": ["string", "null"]},
                                "arms": {"type": "array", "items": {"type": "string"}},
                                "varied": {"type": "array", "items": {"type": "string"}},
                                "held_fixed": {"type": "array", "items": {"type": "string"}},
                                "finding": {"type": ["string", "null"]},
                                "decision_rule": {"type": ["string", "null"]},
                                "estimated_cost_usd": {"type": ["number", "null"]},
                                "available_for_test_usd": {"type": ["number", "null"]},
                                "fits_budget": {"type": ["boolean", "null"]},
                                "fits_deadline": {"type": ["boolean", "null"]},
                            },
                            "required": ["status", "comparison_id", "arms", "varied", "held_fixed"],
                        },
                    },
                    "evidence_refs": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "source_id": {"type": "string"},
                                "detail": {"type": "string"},
                            },
                            "required": ["source_id", "detail"],
                        },
                    },
                    "rationale": {"type": "string"},
                },
                "required": ["creative_recommendations", "comparisons", "evidence_refs", "rationale"],
            },
        },
    },
]


class CaseToolSession:
    """Per-case stateful tool context holding deterministic solver state, manifests, traces, and verified plan."""

    def __init__(
        self,
        *,
        dossier: CaseDossier,
        store: DatasetStore,
        media_cache: MediaManifestCache,
        llm: LLMClient,
        config: AgentConfig,
        vision_prompt: str,
        enable_vision: bool = True,
    ) -> None:
        self.dossier = dossier
        self.store = store
        self.media_cache = media_cache
        self.llm = llm
        self.config = config
        self.vision_prompt = vision_prompt
        self.enable_vision = enable_vision

        self.spec = CaseConstraintSpec()
        self.tool_traces: list[ToolCallTrace] = []
        self.creative_manifests: dict[str, CreativeManifest] = {}
        self.media_durations_sec: dict[str, float] = {}
        self.peer_inspections: list[dict[str, Any]] = []
        self.disqualified_ads: dict[tuple[str, str], str] = {}

        # Pre-compute baseline deterministic state immediately (<1ms)
        self.candidates: list[EvaluatedCandidate] = evaluate_candidates(self.dossier, self.spec)
        self.ab_summaries: list[dict[str, Any]] = summarize_ab_tests(self.dossier, self.spec)
        self.solution: AllocationSolution = solve_budget_allocation(self.dossier, self.candidates, self.spec)
        self.test_feasibility: list[dict[str, Any]] = []

        self.verifier_attempts: list[VerificationResult] = []
        self.verified_plan: CampaignPlan | None = None
        self.last_draft: QualitativePlanDraft | None = None
        self._seen_inspect_keys: set[tuple[Any, ...]] = set()

    def recompute_deterministic(self) -> dict[str, Any]:
        self.candidates = evaluate_candidates(self.dossier, self.spec)
        self.ab_summaries = summarize_ab_tests(self.dossier, self.spec)
        self.solution = solve_budget_allocation(
            self.dossier,
            self.candidates,
            self.spec,
            disqualified_ads=self.disqualified_ads,
        )
        self.test_feasibility = evaluate_all_test_slots(
            self.spec.test_slots,
            self.solution.unallocated_budget_usd,
        )
        return self.snapshot_deterministic_state()

    def snapshot_deterministic_state(self) -> dict[str, Any]:
        req = self.dossier.request
        cands_out = []
        for c in self.candidates:
            item: dict[str, Any] = {
                "ad_id": c.ad_id,
                "scope_id": c.scope_id,
                "eligible_scope": c.eligible_scope,
                "delivery_ids": c.delivery_ids,
                "spend_usd": float(c.spend_usd),
                "qualifying_outcomes": c.qualifying_outcomes,
                "primary_status": c.primary_status.value,
                "primary_value": round(float(c.primary_value), 4) if c.primary_value is not None else None,
                "secondary_status": c.secondary_status.value,
                "secondary_num_den": [c.secondary_numerator, c.secondary_denominator],
                "secondary_pct": c.secondary_value_pct,
                "meets_limit": c.secondary_meets_limit,
                "out_ids": c.outcome_report_ids,
                "sec_ids": c.secondary_report_ids,
            }
            if c.worst_case_max_pct is not None:
                item["worst_case"] = {
                    "best_pct": c.worst_case_best_pct,
                    "worst_pct": c.worst_case_max_pct,
                    "passes": c.worst_case_passes,
                    "max_additional_tolerated": c.worst_case_max_additional_tolerated,
                }
            if c.projected_outcomes is not None:
                item["block_projection"] = {
                    "block_budget_usd": float(c.projected_block_budget_usd) if c.projected_block_budget_usd else None,
                    "projected_outcomes": c.projected_outcomes,
                    "projected_net_value_usd": round(float(c.projected_net_value_usd), 2) if c.projected_net_value_usd is not None else None,
                }
            if c.notes:
                item["notes"] = c.notes
            cands_out.append(item)
        return {
            "allocations": [a.model_dump(mode="json") for a in self.solution.allocations],
            "unallocated_budget_usd": float(self.solution.unallocated_budget_usd),
            "blocked_reasons": self.solution.blocked_reasons,
            "candidates": cands_out,
            "ab_summaries": self.ab_summaries,
            "test_feasibility": self.test_feasibility,
        }

    def execute(self, tool_name: str, args: dict[str, Any]) -> dict[str, Any]:
        t0 = time.perf_counter()
        if "_json_decode_error" in args:
            res: dict[str, Any] = {"verified": False, "errors": [args["_json_decode_error"]]} if tool_name == "submit_campaign_plan" else {"error": args["_json_decode_error"]}
        elif tool_name == "inspect_creative_asset":
            res = self._tool_inspect_creative_asset(args)
        elif tool_name == "inspect_peer_reference":
            res = self._tool_inspect_peer_reference(args)
        elif tool_name == "apply_constraints_and_recompute":
            res = self._tool_apply_constraints(args)
        elif tool_name == "submit_campaign_plan":
            res = self._tool_submit_plan(args)
        else:
            res = {"error": f"Unknown tool: {tool_name}"}

        elapsed_ms = int((time.perf_counter() - t0) * 1000)
        self.tool_traces.append(
            ToolCallTrace(
                step=len(self.tool_traces) + 1,
                tool_name=tool_name,
                arguments=args if tool_name != "submit_campaign_plan" else {"n_refs": len(args.get("evidence_refs") or []), "n_comps": len(args.get("comparisons") or []), "n_crs": len(args.get("creative_recommendations") or [])},
                result_summary=self._compact_summary(tool_name, res),
                duration_ms=elapsed_ms,
            )
        )
        return res

    def _compact_summary(self, tool_name: str, res: dict[str, Any]) -> dict[str, Any]:
        if "error" in res:
            return {"error": res["error"]}
        if tool_name == "inspect_creative_asset":
            return {
                "ad_id": res.get("ad_id"),
                "media_type": res.get("media_type"),
                "crop_top_pct": res.get("crop_top_pct"),
                "cache_hit": res.get("cache_hit"),
                "addresses": res.get("visible_addresses_or_locations", []),
            }
        if tool_name == "inspect_peer_reference":
            return {"bundles": len(res.get("peer_bundles", []))}
        if tool_name == "apply_constraints_and_recompute":
            return {
                "allocations": res.get("allocations", []),
                "unallocated_budget_usd": res.get("unallocated_budget_usd"),
                "test_slots": len(res.get("test_feasibility", [])),
            }
        if tool_name == "submit_campaign_plan":
            return {"verified": res.get("verified"), "errors": res.get("errors", [])}
        return {"ok": True}

    def _tool_inspect_creative_asset(self, args: dict[str, Any]) -> dict[str, Any]:
        ad_id = str(args.get("ad_id", "")).strip()
        ad = self.dossier.ads.get(ad_id) or self.store.get_ad(ad_id)
        if ad is None:
            return {"error": f"Ad {ad_id!r} not found in ads.sqlite."}
        if ad_id not in self.dossier.ads:
            self.dossier.ads[ad_id] = ad
        self.dossier.admissible_source_ids.setdefault(ad_id, {"type": "ad", "date": self.dossier.request.as_of, "ad_source": ad.ad_source})

        crop_top_pct = float(args["crop_top_pct"]) if args.get("crop_top_pct") is not None else None
        tw_s = args.get("time_window_start_ms")
        tw_e = args.get("time_window_end_ms")
        time_window_ms = (int(tw_s), int(tw_e)) if (tw_s is not None and tw_e is not None) else None
        check_criteria = [str(c) for c in (args.get("check_criteria") or []) if str(c).strip()]

        dedup_key = (ad_id, crop_top_pct, time_window_ms)
        if dedup_key in self._seen_inspect_keys:
            return {
                "ad_id": ad_id,
                "already_inspected": True,
                "note": "This exact creative asset view was already returned earlier in this conversation. Proceed to apply_constraints_and_recompute or submit_campaign_plan.",
            }
        self._seen_inspect_keys.add(dedup_key)

        seg_windows: list[tuple[int, int]] = []
        for d in self.dossier.deliveries:
            if d["ad_id"] == ad_id:
                for seg in self.dossier.video_segments.get(d["delivery_id"], []):
                    seg_windows.append((int(seg["segment_start_ms"]), int(seg["segment_end_ms"])))

        bundle = prepare_media_bundle(
            self.store.dataset_dir,
            ad,
            crop_top_pct=crop_top_pct,
            time_window_ms=time_window_ms,
            segment_windows_ms=seg_windows or None,
            frames_per_segment=self.config.video_frames_per_segment,
            overview_frames=self.config.video_overview_frames,
            max_side_px=self.config.image_max_side_px,
        )
        if bundle.duration_sec is not None:
            self.media_durations_sec[ad_id] = bundle.duration_sec

        # Cache strictly by sha256(file_bytes + crop + window) + vision flag so each unique asset is analyzed ONCE!
        cache_key = f"{bundle.content_hash}|v={self.enable_vision}"
        cached = self.media_cache.get(cache_key)
        if cached is not None:
            key_lbl = f"{ad_id}_crop{crop_top_pct}" if crop_top_pct is not None else ad_id
            self.creative_manifests[key_lbl] = cached
            out = cached.model_dump(mode="json")
            out["ad_copy"] = ad.ad_copy
            out["cta"] = ad.cta
            out["cache_hit"] = True
            return out

        if bundle.media_type == "text_only" or not self.enable_vision:
            manifest = CreativeManifest(
                ad_id=ad.ad_id,
                ad_source=ad.ad_source,
                brand=ad.brand,
                media_type=bundle.media_type,  # type: ignore[arg-type]
                asset_count=bundle.asset_count,
                duration_sec=bundle.duration_sec,
                crop_top_pct=crop_top_pct,
                time_window_ms=time_window_ms,
                visual_summary="Text-only ad." if bundle.media_type == "text_only" else f"Vision disabled (ablation); media_type={bundle.media_type}.",
                visible_text=[t for t in (ad.ad_copy, ad.cta) if t],
            )
            self.media_cache.put(cache_key, manifest)
            self.creative_manifests[ad_id] = manifest
            out = manifest.model_dump(mode="json")
            out["ad_copy"] = ad.ad_copy
            out["cta"] = ad.cta
            out["cache_hit"] = False
            return out

        text_prompt = (
            f"Inspect ad_id={ad.ad_id} (brand={ad.brand}, source={ad.ad_source}, type={bundle.media_type}, "
            f"assets={bundle.asset_count}, duration_sec={bundle.duration_sec}).\n"
            f"Crop: {f'TOP {int(round(crop_top_pct * 100))}% ONLY (bottom removed!)' if crop_top_pct else 'FULL UNCROPPED'}.\n"
            f"Copy: {ad.ad_copy}\nCTA: {ad.cta}\n"
        )
        if seg_windows:
            text_prompt += f"Video segment ms windows: {seg_windows}\n"
        if check_criteria:
            text_prompt += "Verify strictly from visible frames:\n" + "\n".join(f"- {c}" for c in check_criteria) + "\n"

        manifest = self.llm.call_vision_structured(
            case_id=self.dossier.request.case_id,
            model=self.config.vision_model,
            system_prompt=self.vision_prompt,
            text_prompt=text_prompt,
            frames=bundle.frames,
            response_model=CreativeManifest,
        )
        manifest.ad_id = ad.ad_id
        manifest.ad_source = ad.ad_source
        manifest.brand = ad.brand
        manifest.media_type = bundle.media_type  # type: ignore[arg-type]
        manifest.asset_count = bundle.asset_count
        manifest.duration_sec = bundle.duration_sec
        manifest.crop_top_pct = crop_top_pct
        manifest.time_window_ms = time_window_ms

        self.media_cache.put(cache_key, manifest)
        key_lbl = f"{ad_id}_crop{crop_top_pct}" if crop_top_pct is not None else ad_id
        self.creative_manifests[key_lbl] = manifest
        out = manifest.model_dump(mode="json")
        out["ad_copy"] = ad.ad_copy
        out["cta"] = ad.cta
        out["cache_hit"] = False
        return out

    def _tool_inspect_peer_reference(self, args: dict[str, Any]) -> dict[str, Any]:
        req = self.dossier.request
        deliv_id = args.get("delivery_id")
        brand = args.get("brand")
        bundles: list[dict[str, Any]] = []
        if deliv_id:
            b = self.store.get_peer_delivery_bundle(str(deliv_id).strip(), req.as_of)
            if b:
                bundles.append(b)
        if not bundles:
            bundles = self.store.find_peer_bundles_for_campaign(req.campaign_id, req.as_of, brand_hint=brand)

        client_markets = {(s["country"], s["region"]) for s in self.dossier.eligible_scopes}
        enriched: list[dict[str, Any]] = []
        for b in bundles:
            if b.get("delivery"):
                self.dossier.admissible_source_ids.setdefault(b["delivery"]["delivery_id"], {"type": "peer_delivery", "date": b["delivery"]["delivery_date"]})
            if b.get("scope"):
                self.dossier.admissible_source_ids.setdefault(b["scope"]["scope_id"], {"type": "peer_scope", "date": req.as_of})
            if b.get("ad"):
                aid = b["ad"]["ad_id"]
                self.dossier.admissible_source_ids.setdefault(aid, {"type": "peer_ad", "date": req.as_of})
                if aid not in self.dossier.ads:
                    rec = self.store.get_ad(aid)
                    if rec:
                        self.dossier.ads[aid] = rec
            for o in b.get("outcomes", []):
                self.dossier.admissible_source_ids.setdefault(o["report_id"], {"type": "peer_outcome_report", "date": o["reported_on"]})
            for s in b.get("secondary", []):
                self.dossier.admissible_source_ids.setdefault(s["report_id"], {"type": "peer_secondary_report", "date": s["reported_on"]})

            ev_names = [o["event"] for o in b.get("outcomes", []) if o["stage"] == "outcome"]
            mdefs = [o["measurement_definition"] for o in b.get("outcomes", []) if o.get("measurement_definition")]
            ps = b.get("scope")
            goal_match = req.success_event in ev_names
            market_match = bool(ps and (ps["country"], ps["region"]) in client_markets)
            sec_match = req.secondary_metric in [s["metric"] for s in b.get("secondary", [])]
            b_out = dict(b)
            b_out["comparability_audit"] = {
                "client_success_event": req.success_event,
                "peer_events": ev_names,
                "peer_measurement_definitions": mdefs,
                "goal_match": goal_match,
                "market_match": market_match,
                "secondary_match": sec_match,
                "benchmark_usable": bool(goal_match and market_match and sec_match),
            }
            enriched.append(b_out)

        self.peer_inspections = enriched
        return {"peer_bundles": enriched}

    def _tool_apply_constraints(self, args: dict[str, Any]) -> dict[str, Any]:
        try:
            if "per_ad_contributions" in args and args["per_ad_contributions"] is not None:
                self.spec.per_ad_contributions = [PerAdContributionTerm.model_validate(x) for x in args["per_ad_contributions"]]
            for fld in (
                "discrete_whole_blocks_only",
                "max_blocks",
                "project_outcomes_by_block_budget",
                "round_projected_outcomes_down",
                "require_positive_net_value",
                "min_confirmed_outcomes",
            ):
                if fld in args and args[fld] is not None:
                    setattr(self.spec, fld, args[fld])
            if "worst_case_audit" in args and args["worst_case_audit"] is not None:
                self.spec.worst_case_audit = WorstCaseAuditSpec.model_validate(args["worst_case_audit"])
            if "ab_assessments" in args and args["ab_assessments"] is not None:
                self.spec.ab_assessments = [ABPoolingAssessment.model_validate(x) for x in args["ab_assessments"]]
            if "test_slots" in args and args["test_slots"] is not None:
                self.spec.test_slots = [TestSlotSpec.model_validate(x) for x in args["test_slots"]]
            for item in args.get("disqualified_ads") or []:
                sid = str(item.get("scope_id", "*")).strip()
                aid = str(item.get("ad_id", "")).strip()
                reason = str(item.get("reason", "Failed visual/creative compliance")).strip()
                if aid:
                    self.disqualified_ads[(sid, aid)] = reason
        except (ValidationError, ValueError) as exc:
            return {"error": f"Invalid constraint payload: {exc}"}
        snap = self.recompute_deterministic()
        # Warn if any still-allocated ad shares identical media_paths with a disqualified ad in the same scope
        shared_warnings: list[str] = []
        for a in self.solution.allocations:
            ad_funded = self.dossier.ads.get(a.ad_variant_id)
            if not ad_funded or not ad_funded.media_paths:
                continue
            for (dsid, daid), dreason in self.disqualified_ads.items():
                if daid == a.ad_variant_id:
                    continue
                if dsid not in ("*", a.scope.scope_id):
                    continue
                ad_disq = self.dossier.ads.get(daid)
                if ad_disq and ad_disq.media_paths == ad_funded.media_paths:
                    shared_warnings.append(
                        f"WARNING: Funded ad {a.ad_variant_id} in {a.scope.scope_id} shares the EXACT SAME media file(s) "
                        f"{ad_funded.media_paths} as disqualified ad {daid} ({dreason}). If the defect is in the shared asset, "
                        f"you MUST also disqualify {a.ad_variant_id} via apply_constraints_and_recompute!"
                    )
        if shared_warnings:
            snap["shared_media_warnings"] = shared_warnings
        return snap

    def _lock_comparison_feasibility(self, draft: QualitativePlanDraft) -> None:
        has_deadline = any(s.result_deadline is not None for s in self.spec.test_slots)
        has_priced_slot = any(
            (s.total_cost_usd is not None or s.media_per_arm_usd is not None) for s in self.spec.test_slots
        )
        unalloc = float(self.solution.unallocated_budget_usd)
        chosen_slot: dict[str, Any] | None = None
        if self.test_feasibility:
            feas = [t for t in self.test_feasibility if t.get("overall_feasible")]
            chosen_slot = feas[0] if feas else self.test_feasibility[0]
        for comp in draft.comparisons:
            if comp.status == ComparisonStatus.ANALYZED:
                comp.decision_rule = None
                comp.estimated_cost_usd = None
                comp.available_for_test_usd = None
                comp.fits_budget = None
                comp.fits_deadline = None
            elif comp.status == ComparisonStatus.PROPOSED:
                comp.comparison_id = None
                comp.finding = None
                if has_priced_slot and chosen_slot is not None and chosen_slot.get("estimated_cost_usd") is not None:
                    comp.estimated_cost_usd = float(chosen_slot["estimated_cost_usd"])
                    comp.available_for_test_usd = unalloc
                    comp.fits_budget = bool(
                        self.solution.unallocated_budget_usd >= Decimal(str(chosen_slot["estimated_cost_usd"]))
                    )
                else:
                    # Request gave no test prices; clear any brief-copied testing_allowance numbers
                    comp.estimated_cost_usd = None
                    comp.available_for_test_usd = None
                    comp.fits_budget = None
                if not has_deadline:
                    comp.fits_deadline = None
                elif chosen_slot is not None and "fits_deadline" in chosen_slot:
                    comp.fits_deadline = chosen_slot["fits_deadline"]

    def _tool_submit_plan(self, args: dict[str, Any]) -> dict[str, Any]:
        try:
            draft = QualitativePlanDraft.model_validate(args)
        except ValidationError as exc:
            return {"verified": False, "errors": [f"Schema validation error: {exc}"]}

        self._lock_comparison_feasibility(draft)
        self.last_draft = draft

        req = self.dossier.request
        include_counts = bool(self.spec.test_slots or self.spec.worst_case_audit)
        locked_dm = [
            c.to_decision_metric(
                req.objective,
                req.secondary_metric,
                req.secondary_operator,
                req.secondary_limit_pct,
                include_counts=include_counts,
            )
            for c in self.candidates
            if c.eligible_scope
        ]
        candidate_plan = CampaignPlan(
            case_id=req.case_id,
            allocations=self.solution.allocations,
            unallocated_budget_usd=float(self.solution.unallocated_budget_usd),
            decision_metrics=locked_dm,
            creative_recommendations=draft.creative_recommendations,
            comparisons=draft.comparisons,
            evidence_refs=draft.evidence_refs,
            rationale=" ".join((draft.rationale or "").split()),
        )

        v_res = verify_candidate_plan(
            dossier=self.dossier,
            spec=self.spec,
            candidates=self.candidates,
            solution=self.solution,
            test_feasibility=self.test_feasibility,
            plan=candidate_plan,
            media_durations_sec=self.media_durations_sec,
            disqualified_ads=self.disqualified_ads,
        )
        self.verifier_attempts.append(v_res)
        if v_res.passed:
            self.verified_plan = candidate_plan
            return {"verified": True, "warnings": v_res.warnings}
        return {"verified": False, "errors": v_res.errors, "admissible_source_ids": sorted(self.dossier.admissible_source_ids.keys())}
