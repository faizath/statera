# Statera — Are the Campaigns Working? (HackerRank Orchestrate · December 2026)

**Statera** is a campaign evaluation and budget-allocation agent built for the **Are the Campaigns Working?** challenge (HackerRank Orchestrate · December 2026).

## Architecture Overview

Statera implements a **4-layer hybrid bounded AI agent wrapped in deterministic Python guardrails** (`campaign_agent/`):

1. **Layer 1 — Deterministic Policy Compiler & Cutoff Gate (`policy_compiler.py`, `dossier.py`)**:
   - Dynamically compiles all 30 `dataset/campaign_briefs/*.md` files, validates all 8 SQLite schemas, verifies all 88 unique local media paths (splitting `\n`-delimited carousel paths), and fails loudly on unseen objectives (`cost_per_outcome`, `net_value`, `max_confirmed_outcomes`) or secondary operators (`<=`, `>=`).
   - Enforces `NOW = request.as_of` inside every SQL query (`reported_on <= ?`, `delivery_date <= ?`), supersedes multi-snapshot revisions by selecting max `reported_on <= as_of`, and partitions `ad_limits` by visibility (`reported_on <= as_of`) and applicability (`effective_on <= decision_deadline`).
2. **Layer 2 — `sha256`-Cached Multimodal Asset Inspector (`media.py`)**:
   - Decodes `.jpg` stills, multi-image carousels, dynamic vertical crops (via `Pillow`, e.g. top-76% storefront compliance), and `.mp4` timestamp-labeled keyframes aligned to `video_segment_metrics` (via `PyAV` bundled FFmpeg).
   - Caches VLM `CreativeManifest` JSON by content hash so the 88 unique assets are inspected once across 500 requests, failing loudly on decode errors (never degrading silently to `""`).
3. **Layer 3 — Bounded Model-Directed Agent Loop (`orchestrator.py`, `tools.py`, `llm_client.py`)**:
   - Extracts unstructured request/limit/A/B rules (`CaseConstraintSpec`), invokes bounded cutoff-safe tools (`inspect_creative_asset`, `inspect_peer_reference`, `evaluate_metrics_and_ab`, `solve_budget_allocation`), and synthesizes grounded `creative_recommendations_json`, `comparisons_json`, `evidence_refs_json`, and `rationale`.
   - Uses exact `Decimal`/`Fraction` arithmetic (`calculators.py`, `optimizer.py`) for primary metrics, inclusive secondary limits, worst-case cohort adjudication, discrete whole-block bookings, and multi-slot test cost/calendar feasibility.
4. **Layer 4 — Mandatory 10-Invariant Final Verification Pass (`verifier.py`, `validate.py`)**:
   - Verifies eligibility, exact budget & cap conservation, metric/floor compliance, discrete blocks, null-vs-zero semantics, `<= as_of` citation admissibility, cross-case isolation, comparison/feasibility math, creative grounding, and compact JSON serialization, with up to 2 bounded retries (escalating from `fast_model` to `strong_model` on retry).

---

## Setup

Requires Python 3.12+ and an OpenAI-compatible `/v1` API key.

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

Set credentials via environment variables or a local `.env` file (never commit or archive `.env`):

```bash
export LLM_BASE_URL="<your-openai-compatible-v1-url>"
export LLM_API_KEY="<your-api-key>"
export LLM_MODEL="grok-4-7"          # optional overrides: LLM_FAST_MODEL, LLM_STRONG_MODEL, LLM_VISION_MODEL
```

---

## Reproducing `output.csv` and Evaluator Results

Run from the repository root (or from an extracted `code.zip` directory paired with `dataset/`):

```bash
# 1. Generate root output.csv, per-case traces (code/traces/), and usage report (code/evaluation/usage_report.md)
.venv/bin/python code/main.py --dataset dataset --output output.csv

# 2. Run strict contract validator
.venv/bin/python code/validate.py --output output.csv --requests dataset/marketing_requests.csv --dataset dataset

# 3. Run full 500-case scored evaluator (writes code/evaluation/evaluation.md)
.venv/bin/python code/evaluation/main.py --mode scored --dataset dataset --output output.csv --traces code/traces --report code/evaluation/evaluation.md
```

When running from an extracted `code.zip` layout with `dataset/` alongside it, replace `code/main.py`, `code/validate.py`, and `code/evaluation/main.py` with `main.py`, `validate.py`, and `evaluation/main.py`.

To run the offline deterministic unit tests and development benchmark (37 worked samples + 8 synthetic adversarial fixtures):

```bash
.venv/bin/pytest code/tests -v
.venv/bin/python code/evaluation/main.py --mode dev -v
```

---

## How the Solution Uses A/B Comparisons and Peer Benchmarks

- **Completed A/B Tests (`status: "analyzed"`)**: Retrieved strictly with `reported_on <= as_of`. The agent reads `assignment_method`, `changed_element`, and `held_fixed` alongside exact per-arm spend, outcomes, and secondary rates. Multi-delivery arms are pooled **only** when randomized/disjoint roster integrity holds; audience-expansion or post-assignment pacing contamination blocks pooling. Single-element creative credit is granted **only** when exactly one element varied (confounded multi-element changes are explicitly compared at full-ad level only).
- **Proposed Follow-Up Tests (`status: "proposed"`)**: Specifies a single isolated change, held-fixed controls, and a decision rule referencing both the primary objective and secondary limit. When test prices or schedules appear in `question` or active `ad_limits.reason`, deterministic calculators compute `estimated_cost_usd`, `available_for_test_usd` (`== unallocated_budget_usd`), `fits_budget`, sample-pool sufficiency, day-0 delivery+review dates, and `fits_deadline` (emitted only when a test result deadline is specified).
- **Peer References**: Inspected via `inspect_peer_reference` to check goal (`measurement_definition`), market/audience, and window comparability. Peer ads never receive client spend and only serve as numeric benchmarks when comparable, while still informing creative test ideas with grounded asset citations.

---

## How the Evaluator Reviews Decisions

`evaluation/main.py --mode scored` independently audits every one of the 500 scored requests across **Evidence** (brief loaded, admissible `<= as_of` records and citations, required visual/peer tools invoked), **Reasoning** (independent exact recomputation of primary/secondary metrics, A/B arm math, creative reference grounding, and test feasibility arithmetic), and **Decision** (eligibility, scope/ad caps, exact budget conservation, secondary limit compliance, and objective alignment), writing one verdict (`PASS`, `PASS_WITH_WARNINGS`, or `FAIL`) per `case_id` to `evaluation/evaluation.md`.

---

## Model Costs and Nondeterminism

- Exact model providers, model names, call counts, input/cached/output tokens, per-request averages, and estimated USD costs from the final 500-case run are recorded automatically in `evaluation/usage_report.md`.
- **Deterministic Locks**: Temporal cutoff filtering, snapshot resolution, primary/secondary metric arithmetic, inclusive limit checks, budget/cap optimization, test feasibility math, and the 10-invariant verifier are 100% deterministic.
- **Bounded Nondeterminism**: Natural-language phrasing in `rationale`, `finding`, `decision_rule`, and VLM visual descriptions uses `temperature=0.0` and `sha256` manifest caching to minimize run-to-run variance, though provider-side serving nondeterminism can still produce minor wording differences across fresh uncached runs.
