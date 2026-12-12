#!/usr/bin/env python3
"""Unified evaluator CLI: --mode scored (500 cases -> evaluation.md), --mode dev (37 samples + 8 adversarial), --mode ablation."""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path

EVAL_DIR = Path(__file__).resolve().parent
CODE_ROOT = EVAL_DIR.parent
if str(CODE_ROOT) not in sys.path:
    sys.path.insert(0, str(CODE_ROOT))

from campaign_agent.config import load_config, resolve_dataset_dir
from campaign_agent.runner import run_batch
from evaluation.ablation import run_ablation_suite
from evaluation.adversarial_suite import run_deterministic_adversarial_suite
from evaluation.dev_benchmark import score_against_samples
from evaluation.scored_auditor import audit_scored_run


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Evaluator for Are the Campaigns Working? agent.")
    parser.add_argument("--mode", choices=["scored", "dev", "ablation"], default="scored")
    parser.add_argument("--dataset", type=Path, default=None)
    parser.add_argument("--output", type=Path, default=Path("output.csv"))
    parser.add_argument("--traces", type=Path, default=CODE_ROOT / "traces")
    parser.add_argument("--report", type=Path, default=EVAL_DIR / "evaluation.md")
    parser.add_argument("--config", type=Path, default=None)
    parser.add_argument("--concurrency", type=int, default=None)
    parser.add_argument("--pred-samples-csv", type=Path, default=None, help="Existing sample predictions CSV to score without re-running LLM.")
    parser.add_argument("--skip-samples-run", action="store_true", help="In dev mode, run only the 8 offline adversarial cases.")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)

    dataset_dir = resolve_dataset_dir(args.dataset)

    if args.mode == "dev":
        adv_summary = run_deterministic_adversarial_suite(verbose=args.verbose or True)
        if args.skip_samples_run:
            return 0 if adv_summary["passed"] == adv_summary["total"] else 1

        sample_req = dataset_dir / "sample_marketing_requests.csv"
        sample_gold = dataset_dir / "sample_output.csv"

        if args.pred_samples_csv and args.pred_samples_csv.is_file():
            pred_csv = args.pred_samples_csv.resolve()
        else:
            cfg = load_config(args.config, require_api_key=True)
            if args.concurrency is not None:
                cfg.concurrency = max(1, args.concurrency)
            pred_csv = CODE_ROOT / ".cache" / "sample_predictions.csv"
            run_batch(
                dataset_dir=dataset_dir,
                requests_csv=sample_req,
                output_csv=pred_csv,
                config=cfg,
                traces_dir=CODE_ROOT / ".cache" / "sample_traces",
                usage_report_path=None,
                run_label="Dev Benchmark (37 Worked Samples)",
                verbose=True,
            )

        sample_metrics = score_against_samples(
            pred_csv=pred_csv,
            sample_requests_csv=sample_req,
            sample_output_csv=sample_gold,
            dataset_dir=dataset_dir,
            verbose=True,
        )
        dev_out = CODE_ROOT / ".cache" / "dev_benchmark_summary.json"
        dev_out.parent.mkdir(parents=True, exist_ok=True)
        dev_out.write_text(json.dumps({"samples": sample_metrics, "adversarial": adv_summary}, indent=2), encoding="utf-8")
        ok = adv_summary["passed"] == adv_summary["total"] and sample_metrics["validator_passed"]
        return 0 if ok else 1

    if args.mode == "ablation":
        cfg = load_config(args.config, require_api_key=True)
        if args.concurrency is not None:
            cfg.concurrency = max(1, args.concurrency)
        out_json = CODE_ROOT / ".cache" / "ablation_summary.json"
        run_ablation_suite(dataset_dir=dataset_dir, base_config=cfg, out_json_path=out_json, verbose=True)
        print(f"Saved ablation summary to {out_json}")
        return 0

    # Default: --mode scored
    summary = audit_scored_run(
        dataset_dir=dataset_dir,
        requests_csv=dataset_dir / "marketing_requests.csv",
        output_csv=args.output.resolve(),
        traces_dir=args.traces.resolve(),
        report_path=args.report.resolve(),
        dev_summary_path=CODE_ROOT / ".cache" / "dev_benchmark_summary.json",
        ablation_summary_path=CODE_ROOT / ".cache" / "ablation_summary.json",
    )
    print(json.dumps(summary, indent=2))
    return 0 if (summary["validator_passed"] and summary["verdict_counts"]["FAIL"] == 0) else 1


if __name__ == "__main__":
    raise SystemExit(main())
