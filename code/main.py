#!/usr/bin/env python3
"""Official CLI entry point for Are the Campaigns Working? (works from repo root or extracted code.zip)."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

CODE_ROOT = Path(__file__).resolve().parent
if str(CODE_ROOT) not in sys.path:
    sys.path.insert(0, str(CODE_ROOT))

from campaign_agent.config import load_config, resolve_dataset_dir
from campaign_agent.runner import run_batch


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run the bounded marketing budget allocation agent on dataset/marketing_requests.csv."
    )
    parser.add_argument("--dataset", type=Path, default=None, help="Path to dataset/ directory (auto-detected if omitted).")
    parser.add_argument("--requests", type=Path, default=None, help="Requests CSV (defaults to <dataset>/marketing_requests.csv).")
    parser.add_argument("--output", type=Path, default=Path("output.csv"), help="Output CSV path (default: ./output.csv).")
    parser.add_argument("--traces-dir", type=Path, default=CODE_ROOT / "traces", help="Directory for per-case JSON traces.")
    parser.add_argument(
        "--usage-report",
        type=Path,
        default=CODE_ROOT / "evaluation" / "usage_report.md",
        help="Path to write evaluation/usage_report.md.",
    )
    parser.add_argument("--config", type=Path, default=None, help="Optional YAML config path.")
    parser.add_argument("--checkpoint", type=Path, default=None, help="Optional JSONL checkpoint file.")
    parser.add_argument("--resume", action="store_true", help="Resume from --checkpoint JSONL.")
    parser.add_argument("--concurrency", type=int, default=None, help="Override worker thread concurrency.")
    parser.add_argument("--max-cost-usd", type=float, default=None, help="Override soft USD budget ceiling.")
    parser.add_argument("--fast-model", type=str, default=None, help="Override fast tier model.")
    parser.add_argument("--strong-model", type=str, default=None, help="Override strong escalation model.")
    parser.add_argument("--vision-model", type=str, default=None, help="Override vision model.")
    parser.add_argument("--limit", type=int, default=None, help="Optional limit on number of requests (for smoke tests).")
    parser.add_argument("--case-ids", type=str, default=None, help="Comma-separated list of specific case_ids to run.")
    parser.add_argument("--no-vision", action="store_true", help="Disable VLM media inspection (ablation flag).")
    parser.add_argument("--no-verifier-retry", action="store_true", help="Disable verifier retry loop (ablation flag).")
    parser.add_argument("--quiet", action="store_true", help="Reduce progress logging.")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    dataset_dir = resolve_dataset_dir(args.dataset)
    requests_csv = args.requests.resolve() if args.requests else (dataset_dir / "marketing_requests.csv")
    config = load_config(args.config, require_api_key=True)

    if args.concurrency is not None:
        config.concurrency = max(1, args.concurrency)
    if args.max_cost_usd is not None:
        config.max_cost_usd = args.max_cost_usd
    if args.fast_model:
        config.fast_model = args.fast_model
    if args.strong_model:
        config.strong_model = args.strong_model
    if args.vision_model:
        config.vision_model = args.vision_model

    case_filter = (
        {c.strip() for c in args.case_ids.split(",") if c.strip()} if args.case_ids else None
    )

    run_batch(
        dataset_dir=dataset_dir,
        requests_csv=requests_csv,
        output_csv=args.output.resolve(),
        config=config,
        traces_dir=args.traces_dir.resolve() if args.traces_dir else None,
        usage_report_path=args.usage_report.resolve() if args.usage_report else None,
        checkpoint_path=args.checkpoint.resolve() if args.checkpoint else None,
        resume=args.resume,
        limit=args.limit,
        case_ids_filter=case_filter,
        enable_vision=not args.no_vision,
        enable_verifier_retry=not args.no_verifier_retry,
        verbose=not args.quiet,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
