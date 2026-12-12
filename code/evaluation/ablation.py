"""Reproducible ablation & sensitivity harness for the Judge AI Interview Defense Matrix."""

from __future__ import annotations

import copy
import json
import tempfile
from pathlib import Path
from typing import Any

from campaign_agent.config import AgentConfig
from campaign_agent.runner import run_batch
from evaluation.dev_benchmark import score_against_samples


# 10 diverse representative sample cases covering: A/B + video, max_confirmed_outcomes, >= operator,
# net_value, blocked/pending, confounded A/B, peer ad, $0 budget video segment, and test budget fit/unfit.
ABLATION_SAMPLE_IDS = {
    "case_01",
    "case_03",
    "case_11",
    "case_12",
    "case_13",
    "case_25",
    "case_32",
    "case_33",
    "case_34",
    "case_636",
    "case_637",
}


def run_ablation_suite(
    *,
    dataset_dir: Path,
    base_config: AgentConfig,
    out_json_path: Path,
    verbose: bool = True,
) -> dict[str, Any]:
    """Run controlled ablations across model routing, vision inspection, and verifier retry."""
    sample_req_csv = dataset_dir / "sample_marketing_requests.csv"
    sample_out_csv = dataset_dir / "sample_output.csv"

    variants = [
        {"name": "tiered_full_gpt_plus_grok", "fast": "gpt-6-luna", "strong": "grok-4-7", "vision": "gpt-6-luna", "use_vision": True, "use_retry": True, "use_esc": True},
        {"name": "gpt_6_luna_only_no_escalation", "fast": "gpt-6-luna", "strong": "gpt-6-luna", "vision": "gpt-6-luna", "use_vision": True, "use_retry": True, "use_esc": False},
        {"name": "grok_4_7_primary", "fast": "grok-4-7", "strong": "grok-4-7", "vision": "gpt-6-luna", "use_vision": True, "use_retry": True, "use_esc": False},
        {"name": "no_vision_ablation", "fast": "gpt-6-luna", "strong": "grok-4-7", "vision": "gpt-6-luna", "use_vision": False, "use_retry": True, "use_esc": True},
        {"name": "no_verifier_retry_ablation", "fast": "gpt-6-luna", "strong": "grok-4-7", "vision": "gpt-6-luna", "use_vision": True, "use_retry": False, "use_esc": False},
    ]

    results_out: list[dict[str, Any]] = []

    with tempfile.TemporaryDirectory(prefix="orch_ablation_") as tmpdir:
        tmp = Path(tmpdir)
        # Filter sample CSVs to the 11 representative ablation cases
        import csv

        sub_req = tmp / "ablation_requests.csv"
        sub_gold = tmp / "ablation_gold.csv"
        for src, dst in ((sample_req_csv, sub_req), (sample_out_csv, sub_gold)):
            with src.open("r", encoding="utf-8", newline="") as fin, dst.open("w", encoding="utf-8", newline="") as fout:
                r = csv.DictReader(fin)
                w = csv.DictWriter(fout, fieldnames=r.fieldnames, lineterminator="\n")
                w.writeheader()
                for row in r:
                    if row["case_id"] in ABLATION_SAMPLE_IDS:
                        w.writerow(row)

        for v in variants:
            if verbose:
                print(f"\n[ablation] Running variant: {v['name']} ...", flush=True)
            cfg = copy.deepcopy(base_config)
            cfg.fast_model = v["fast"]
            cfg.strong_model = v["strong"]
            cfg.vision_model = v["vision"]

            pred_csv = tmp / f"pred_{v['name']}.csv"
            _, _, usage = run_batch(
                dataset_dir=dataset_dir,
                requests_csv=sub_req,
                output_csv=pred_csv,
                config=cfg,
                traces_dir=None,
                usage_report_path=None,
                enable_vision=v["use_vision"],
                enable_verifier_retry=v["use_retry"],
                enable_tier_escalation=v["use_esc"],
                run_label=f"Ablation: {v['name']}",
                verbose=False,
            )
            metrics = score_against_samples(
                pred_csv=pred_csv,
                sample_requests_csv=sub_req,
                sample_output_csv=sub_gold,
                dataset_dir=dataset_dir,
                verbose=False,
            )
            metrics.pop("diffs", None)
            metrics.pop("validator_errors", None)
            results_out.append({"name": v["name"], "config": v, "metrics": metrics, "usage": usage})
            if verbose:
                print(
                    f"  -> alloc_exact={metrics['allocation_exact_match']*100:.1f}%, "
                    f"dm_exact={metrics['decision_metrics_exact_accuracy']*100:.1f}%, "
                    f"comp_f1={metrics['comparison_status_f1']:.3f}, "
                    f"cr_f1={metrics['creative_rec_presence_f1']:.3f}, "
                    f"val={metrics['validator_passed']}, "
                    f"tokens={usage['total_tokens']:,}, cost=${usage['total_cost_usd']:.4f}",
                    flush=True,
                )

    payload = {"case_ids": sorted(ABLATION_SAMPLE_IDS), "variants": results_out}
    out_json_path.parent.mkdir(parents=True, exist_ok=True)
    out_json_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return payload
