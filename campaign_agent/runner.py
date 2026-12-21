"""Concurrent batch runner with deterministic ordering, checkpoint/resume, trace export, and usage ledger."""

from __future__ import annotations

import json
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

from .config import AgentConfig
from .dossier import DatasetStore
from .llm_client import LLMClient, UsageTracker
from .media import MediaManifestCache
from .orchestrator import CampaignAgentOrchestrator
from .policy_compiler import compile_and_verify_dataset, load_marketing_requests
from .schemas import CampaignPlan, CaseTrace, MarketingRequest
from .writer import write_case_trace, write_output_csv, write_usage_report


def run_batch(
    *,
    dataset_dir: Path,
    requests_csv: Path,
    output_csv: Path,
    config: AgentConfig,
    traces_dir: Path | None = None,
    usage_report_path: Path | None = None,
    media_cache_path: Path | None = None,
    checkpoint_path: Path | None = None,
    resume: bool = False,
    limit: int | None = None,
    case_ids_filter: set[str] | None = None,
    enable_vision: bool = True,
    enable_verifier_retry: bool = True,
    enable_tier_escalation: bool = True,
    run_label: str = "Full-Dataset Scored Run",
    verbose: bool = True,
) -> tuple[list[CampaignPlan], list[CaseTrace], dict[str, Any]]:
    """Run the bounded campaign agent across all selected requests and write outputs + telemetry."""
    t_start = time.perf_counter()

    # Startup data-driven policy compiler (fails loudly on schema/rule/media errors)
    requests = load_marketing_requests(requests_csv)
    briefs = compile_and_verify_dataset(dataset_dir, requests=requests, verify_media_files=True)

    if case_ids_filter:
        requests = [r for r in requests if r.case_id in case_ids_filter]
    if limit is not None:
        requests = requests[:limit]

    store = DatasetStore(dataset_dir, briefs)
    media_cache = MediaManifestCache(media_cache_path)
    tracker = UsageTracker(config)
    llm = LLMClient(config, tracker)
    orchestrator = CampaignAgentOrchestrator(
        store=store,
        media_cache=media_cache,
        llm=llm,
        config=config,
        enable_vision=enable_vision,
        enable_verifier_retry=enable_verifier_retry,
        enable_tier_escalation=enable_tier_escalation,
    )

    completed_plans: dict[str, CampaignPlan] = {}
    completed_traces: dict[str, CaseTrace] = {}
    ckpt_lock = threading.Lock()

    if resume and checkpoint_path and checkpoint_path.is_file():
        with checkpoint_path.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                rec = json.loads(line)
                p = CampaignPlan.model_validate(rec["plan"])
                tr = CaseTrace.model_validate(rec["trace"])
                completed_plans[p.case_id] = p
                completed_traces[tr.case_id] = tr
                # Restore exact prior usage into tracker for accurate resumed usage_report.md
                for m_name, m_stats in (rec.get("case_model_usage") or {}).items():
                    n_calls = int(m_stats.get("calls", 0))
                    if n_calls > 0:
                        tracker.record(
                            case_id=p.case_id,
                            model=m_name,
                            prompt_tokens=int(m_stats.get("prompt_tokens", 0)),
                            completion_tokens=int(m_stats.get("completion_tokens", 0)),
                            cached_tokens=int(m_stats.get("cached_tokens", 0)),
                        )
                        if n_calls > 1:
                            with tracker._lock:
                                tracker._by_model[m_name].calls += n_calls - 1
                                tracker._by_case[p.case_id]["calls"] += n_calls - 1
        if verbose:
            print(f"[runner] Resumed {len(completed_plans)} completed cases from {checkpoint_path}", flush=True)

    pending: list[MarketingRequest] = [r for r in requests if r.case_id not in completed_plans]
    if verbose:
        print(
            f"[runner] Starting {len(pending)} pending / {len(requests)} total requests "
            f"(fast={config.fast_model}, strong={config.strong_model}, vision={config.vision_model}, concurrency={config.concurrency})",
            flush=True,
        )

    def _worker(req: MarketingRequest) -> tuple[CampaignPlan, CaseTrace]:
        try:
            return orchestrator.solve_case(req)
        finally:
            store.close_thread_connections()

    done_count = len(completed_plans)
    errors: list[tuple[str, str]] = []

    if config.concurrency <= 1 or len(pending) <= 1:
        for req in pending:
            plan, trace = _worker(req)
            completed_plans[req.case_id] = plan
            completed_traces[req.case_id] = trace
            if traces_dir is not None:
                write_case_trace(trace, traces_dir)
            if checkpoint_path is not None:
                checkpoint_path.parent.mkdir(parents=True, exist_ok=True)
                with checkpoint_path.open("a", encoding="utf-8") as fh:
                    fh.write(
                        json.dumps(
                            {"plan": plan.model_dump(mode="json"), "trace": trace.model_dump(mode="json")},
                            ensure_ascii=False,
                            separators=(",", ":"),
                        )
                        + "\n"
                    )
            done_count += 1
            if verbose and (done_count % 10 == 0 or done_count == len(requests)):
                snap = tracker.snapshot()
                print(
                    f"[runner] {done_count}/{len(requests)} done ({req.case_id}) | "
                    f"calls={snap['total_calls']} tokens={snap['total_tokens']:,} est_cost=${snap['total_cost_usd']:.4f} "
                    f"elapsed={time.perf_counter() - t_start:.1f}s",
                    flush=True,
                )
    else:
        with ThreadPoolExecutor(max_workers=config.concurrency) as pool:
            fut_map = {pool.submit(_worker, req): req for req in pending}
            for fut in as_completed(fut_map):
                req = fut_map[fut]
                try:
                    plan, trace = fut.result()
                except Exception as exc:
                    errors.append((req.case_id, f"{type(exc).__name__}: {exc}"))
                    print(f"[runner] ERROR on {req.case_id}: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
                    continue
                with ckpt_lock:
                    completed_plans[req.case_id] = plan
                    completed_traces[req.case_id] = trace
                    if traces_dir is not None:
                        write_case_trace(trace, traces_dir)
                    if checkpoint_path is not None:
                        checkpoint_path.parent.mkdir(parents=True, exist_ok=True)
                        with checkpoint_path.open("a", encoding="utf-8") as fh:
                            fh.write(
                                json.dumps(
                                    {
                                        "plan": plan.model_dump(mode="json"),
                                        "trace": trace.model_dump(mode="json"),
                                        "case_model_usage": tracker.case_summary(req.case_id)["by_model"],
                                    },
                                    ensure_ascii=False,
                                    separators=(",", ":"),
                                )
                                + "\n"
                            )
                    done_count += 1
                    if verbose and (done_count % 10 == 0 or done_count == len(requests)):
                        snap = tracker.snapshot()
                        print(
                            f"[runner] {done_count}/{len(requests)} done ({req.case_id}) | "
                            f"calls={snap['total_calls']} tokens={snap['total_tokens']:,} est_cost=${snap['total_cost_usd']:.4f} "
                            f"elapsed={time.perf_counter() - t_start:.1f}s",
                            flush=True,
                        )

    if errors:
        raise RuntimeError(f"Batch run failed on {len(errors)} case(s): {errors[:5]}")

    # Emit plans strictly in the exact input CSV order
    ordered_plans = [completed_plans[r.case_id] for r in requests]
    ordered_traces = [completed_traces[r.case_id] for r in requests]

    write_output_csv(ordered_plans, output_csv)

    usage_snap = tracker.snapshot()
    if usage_report_path is not None:
        notes = (
            f"Generated automatically from `{requests_csv.name}` ({len(ordered_plans)} requests) in "
            f"{time.perf_counter() - t_start:.1f}s using `concurrency={config.concurrency}` and `sha256` media manifest caching. "
            "Token counts come verbatim from OpenAI-compatible API `usage` responses; estimated USD costs use the configurable "
            "per-1M-token rates in `config.example.yaml`."
        )
        write_usage_report(
            usage_snap,
            num_requests=len(ordered_plans),
            report_path=usage_report_path,
            run_label=run_label,
            notes=notes,
        )

    if verbose:
        print(
            f"[runner] Finished {len(ordered_plans)} cases -> {output_csv} "
            f"(total_tokens={usage_snap['total_tokens']:,}, est_cost=${usage_snap['total_cost_usd']:.4f}, "
            f"elapsed={time.perf_counter() - t_start:.1f}s)",
            flush=True,
        )

    return ordered_plans, ordered_traces, usage_snap
