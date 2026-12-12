"""Compact UTF-8 LF output.csv serializer, per-case trace writer, and usage_report.md generator."""

from __future__ import annotations

import csv
import json
from pathlib import Path
from typing import Any

from .schemas import CampaignPlan, CaseTrace, ComparisonStatus


OUTPUT_HEADERS = [
    "case_id",
    "allocations_json",
    "unallocated_budget_usd",
    "decision_metrics_json",
    "creative_recommendations_json",
    "comparisons_json",
    "evidence_refs_json",
    "rationale",
]


def _clean_number(val: float) -> int | float:
    if val == int(val):
        return int(val)
    return round(val, 2)


def serialize_plan_row(plan: CampaignPlan) -> dict[str, Any]:
    """Serialize a CampaignPlan into exact output.csv column strings matching dataset/output_json.md."""
    alloc_objs = [
        {
            "ad_variant_id": a.ad_variant_id,
            "scope": a.scope.model_dump(mode="json"),
            "allocation_usd": _clean_number(a.allocation_usd),
        }
        for a in plan.allocations
    ]

    dm_objs: list[dict[str, Any]] = []
    for dm in plan.decision_metrics:
        raw = dm.model_dump(mode="json")
        # Keep semantic nulls (primary.value, secondary.value, secondary.meets_limit, qualifying_outcomes);
        # omit secondary.numerator/denominator when both are None to stay clean.
        sec = raw["secondary"]
        if sec.get("numerator") is None and sec.get("denominator") is None:
            sec.pop("numerator", None)
            sec.pop("denominator", None)
        dm_objs.append(raw)

    cr_objs: list[dict[str, Any]] = []
    for cr in plan.creative_recommendations:
        d = cr.model_dump(mode="json")
        # Keep ad_variant_id even if None (net-new brief); drop optional None keys
        cleaned = {"ad_variant_id": d["ad_variant_id"], "element": d["element"], "proposed_change": d["proposed_change"]}
        for k, v in d.items():
            if k not in cleaned and v is not None:
                cleaned[k] = v
        cr_objs.append(cleaned)

    comp_objs: list[dict[str, Any]] = []
    for comp in plan.comparisons:
        d = comp.model_dump(mode="json")
        cleaned = {
            "status": d["status"],
            "comparison_id": d["comparison_id"],  # Keep explicit null for proposed
            "arms": d["arms"],
            "varied": d["varied"],
            "held_fixed": d["held_fixed"],
        }
        for k, v in d.items():
            if k not in cleaned and v is not None:
                cleaned[k] = v
        comp_objs.append(cleaned)

    ref_objs = [{"source_id": r.source_id, "detail": r.detail} for r in plan.evidence_refs]

    return {
        "case_id": plan.case_id,
        "allocations_json": json.dumps(alloc_objs, separators=(",", ":"), ensure_ascii=False),
        "unallocated_budget_usd": str(_clean_number(plan.unallocated_budget_usd)),
        "decision_metrics_json": json.dumps(dm_objs, separators=(",", ":"), ensure_ascii=False),
        "creative_recommendations_json": json.dumps(cr_objs, separators=(",", ":"), ensure_ascii=False),
        "comparisons_json": json.dumps(comp_objs, separators=(",", ":"), ensure_ascii=False),
        "evidence_refs_json": json.dumps(ref_objs, separators=(",", ":"), ensure_ascii=False),
        "rationale": " ".join((plan.rationale or "").split()),
    }


def write_output_csv(plans: list[CampaignPlan], output_path: Path) -> None:
    """Write UTF-8, LF-only output.csv atomically."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = output_path.with_suffix(".csv.tmp")
    with tmp.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=OUTPUT_HEADERS, lineterminator="\n")
        writer.writeheader()
        for plan in plans:
            writer.writerow(serialize_plan_row(plan))
    tmp.replace(output_path)


def write_case_trace(trace: CaseTrace, traces_dir: Path) -> Path:
    traces_dir.mkdir(parents=True, exist_ok=True)
    out = traces_dir / f"{trace.case_id}.json"
    out.write_text(trace.model_dump_json(indent=2), encoding="utf-8")
    return out


def write_usage_report(
    usage_snapshot: dict[str, Any],
    num_requests: int,
    report_path: Path,
    run_label: str = "Final Full-Dataset Scored Run",
    notes: str = "",
) -> None:
    """Write evaluation/usage_report.md matching problem_statement.md requirements."""
    report_path.parent.mkdir(parents=True, exist_ok=True)
    denom = max(1, num_requests)
    tot_tokens = usage_snapshot["total_tokens"]
    tot_cost = usage_snapshot["total_cost_usd"]
    avg_tokens = tot_tokens / denom
    avg_cost = tot_cost / denom

    lines = [
        "# Token Usage and Cost Analysis",
        "",
        f"- **Run Scope**: {run_label}",
        f"- **Requests Processed**: {num_requests}",
        f"- **Provider**: `{usage_snapshot['provider']}`",
        f"- **Total Model Calls**: {usage_snapshot['total_calls']:,}",
        f"- **Total Input Tokens**: {usage_snapshot['total_prompt_tokens']:,}",
        f"- **Total Cached Input Tokens**: {usage_snapshot['total_cached_tokens']:,}",
        f"- **Total Output Tokens**: {usage_snapshot['total_completion_tokens']:,}",
        f"- **Total Tokens**: {tot_tokens:,}",
        f"- **Average Tokens per Request**: {avg_tokens:,.1f}",
        f"- **Estimated Total Cost (USD)**: `${tot_cost:.4f}`",
        f"- **Estimated Cost per Request (USD)**: `${avg_cost:.6f}`",
        "",
        "## Per-Model Breakdown",
        "",
        "| Provider | Model | Calls | Input Tokens | Cached Input Tokens | Output Tokens | Total Tokens | Avg Tokens / Req | Estimated Cost (USD) | Est. Cost / Req (USD) |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for m in usage_snapshot["models"]:
        m_avg_tok = m["total_tokens"] / denom
        m_avg_cost = m["cost_usd"] / denom
        lines.append(
            f"| `{m['provider']}` | `{m['model']}` | {m['calls']:,} | {m['prompt_tokens']:,} | "
            f"{m['cached_tokens']:,} | {m['completion_tokens']:,} | {m['total_tokens']:,} | "
            f"{m_avg_tok:,.1f} | `${m['cost_usd']:.4f}` | `${m_avg_cost:.6f}` |"
        )
    lines.append(
        f"| **TOTAL** | **All Models** | **{usage_snapshot['total_calls']:,}** | "
        f"**{usage_snapshot['total_prompt_tokens']:,}** | **{usage_snapshot['total_cached_tokens']:,}** | "
        f"**{usage_snapshot['total_completion_tokens']:,}** | **{tot_tokens:,}** | "
        f"**{avg_tokens:,.1f}** | **`${tot_cost:.4f}`** | **`${avg_cost:.6f}`** |"
    )
    if notes:
        lines.extend(["", "## Notes", "", notes])
    report_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
