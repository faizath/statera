# Project Specification: Are the Campaigns Working? (HackerRank Orchestrate · December 2026)

- **Target Output Spec**: `specs/orchestrate-spec.md`
- **Challenge Repository**: `interviewstreet/hackerrank-orchestrate-december26`
- **Challenge URL**: `https://www.hackerrank.com/contests/hackerrank-orchestrate-december26/challenges/are-the-campaigns-working`
- **Primary Entry Point**: `python3 code/main.py` (supports `--dataset dataset --output output.csv`)
- **Evaluator Entry Point**: `python3 code/evaluation/main.py` (full 500-case trace evaluator + dev benchmark mode)
- **Target Deliverables (3 Platform Uploads)**:
  1. `code.zip` — contents of `code/` placed directly at archive root (runnable agent, tools, evaluator, prompts, `requirements.txt`, config templates, solution `README.md`, scored agent traces under `traces/`, `evaluation/evaluation.md`, and `evaluation/usage_report.md`; **no** `dataset/`, **no** `specs/`, **no** nested archives)
  2. `output.csv` — generated at repository root by running `code/main.py` through its API (500 scored rows + exact header; never hand-edited)
  3. `chat_transcript.zip` — `log.txt` and `agent-trace.zip` placed directly at archive root (no enclosing directory)
- **Post-Submission Interview**: Mandatory 30-minute camera-on AI Interview opening immediately after submission for 1 hour (results announced December 15, 2026).

---

## 1. Challenge Contract & Temporal Boundary

### 1.1 Input Artifacts, Verified Counts & Schemas

Every schema, row count, and join key below is verified directly against `dataset/` (read-only kickoff pack).

| Artifact | Format | Verified Rows / Files | Primary & Join Keys | Temporal / Cutoff Fields | Role & Special Characteristics |
| --- | --- | --- | --- | --- | --- |
| `dataset/marketing_requests.csv` | CSV | 500 scored rows (`case_36`–`case_643`, 0 overlap with samples) | `case_id`, `campaign_id` | `as_of` (`2026-01-13`..`2026-12-20`), `decision_deadline` (500/500 populated) | Scored requests (`budget_usd` 120–215; 3 `objective`s: `cost_per_outcome` [418], `net_value` [52], `max_confirmed_outcomes` [30]; 2 `secondary_operator`s: `<=` [490], `>=` [10]; 33 `secondary_metric`s; 30 `success_event`s; `outcome_value_usd` [36], `incentive_cost_usd` [10]). Natural-language `question` also carries case-specific rules (block booking, min outcome floors, worst-case audit bounds, crop rules, per-ad contribution terms, test pricing/deadlines). |
| `dataset/sample_marketing_requests.csv` | CSV | 37 rows (`case_01`–`case_35`, `case_636`, `case_637`) | `case_id`, `campaign_id` | `as_of`, `decision_deadline` | Public development & regression benchmark (`budget_usd` 0–200; covers all 3 objectives and both `<=`/`>=` operators). |
| `dataset/sample_output.csv` | CSV | 37 rows | `case_id` | N/A | Worked reference plans matching all 37 sample requests (37/37 exact budget reconciliation). |
| `dataset/campaign_briefs/*.md` | Markdown | 30 files (`campaign_01`–`campaign_30`, 100% coverage) | `Campaign ID` (`campaign_XX`) | Decision deadline rule text | Shared brief per client campaign: goal, target audience, primary metric, qualifying outcome & attribution windows, total budget, testing allowance, decision deadline policy. |
| `dataset/ads.sqlite` (`ads`) | SQLite | 221 rows (207 `campaign`, 14 `peer`) | `ad_id` (PK), `campaign_id` | N/A | Client & peer `ad_copy`, `cta`, `media_path`, `ad_source` (`campaign`\|`peer`), `brand`. Includes 8 text-only ads (`media_path == ""`) and **6 newline-delimited multi-image carousel ads** (`\n`-separated paths). |
| `dataset/media/` | JPG / MP4 | 88 files (60 `.jpg`, 28 `.mp4`; 22.33 MB across 39 brand dirs) | Referenced by `ads.media_path` (split on `\n`) | N/A | All 88 unique referenced media files resolve on disk (0 missing after splitting `\n`). Contains client and competitor creative assets (storefronts, product shots, UI demos, video clips). |
| `dataset/case_scopes.sqlite` (`case_scopes`) | SQLite | 1,239 rows (726 `eligible=1`, 468 `eligible=0`, 45 `case_id IS NULL`) | `scope_id` (PK), `case_id` | N/A | Markets (`country`, `region`), `audience`, `platform`, `channel`, `device`, `os`, `language`, `age_band`, `eligible` (`0`\|`1`\|`NULL`), `max_spend_usd` (646 eligible scopes have a cap; 80 have `NULL` = no scope cap). Rows with `case_id IS NULL` are peer scopes. |
| `dataset/delivery_report.sqlite` (`delivery_report`) | SQLite | 2,155 rows | `delivery_id` (PK), `scope_id`, `ad_id` | `delivery_date` | Delivery-level impressions, clicks, interactions, `video_starts`, `spend_usd`. 10 `(scope_id, ad_id)` pairs contain multiple deliveries. |
| `dataset/outcome_reports.sqlite` (`outcome_reports`) | SQLite | 4,571 rows (2,289 `funnel`, 2,282 `outcome`) | `report_id` (PK), `delivery_id`, `event` | `reported_on`, `settles_on` | Funnel & qualifying outcome snapshots. **54 rows have `reported_on > as_of`**; **167 `(delivery_id, event)` pairs have multiple snapshots** (revisions / pending-to-settled); **62 pending rows** (`count IS NULL, settles_on IS NOT NULL`); **522 rows** carry `measurement_definition`. |
| `dataset/secondary_reports.sqlite` (`secondary_reports`) | SQLite | 2,193 rows | `report_id` (PK), `delivery_id`, `metric` | `reported_on`, `settles_on`, `window_days` (`2..8`) | Secondary rate counts (`numerator`, `denominator`, `window_days`). **71 rows have `reported_on > as_of`**; **76 multi-snapshot groups**; **77 pending rows** (`numerator IS NULL, settles_on IS NOT NULL`). |
| `dataset/ad_limits.sqlite` (`ad_limits`) | SQLite | 792 rows | `limit_id` (PK), `scope_id`, `ad_id` | `reported_on`, `effective_on` | Ad-level caps (`max_spend_usd`, optional `remaining_capacity` [18 rows], zero-caps [21 rows]). **116 rows have `reported_on > as_of`**; **68 rows have `reported_on <= as_of` AND `effective_on > decision_deadline`**. `reason` carries critical unstructured terms (signed per-ad contribution, test slot dates, media floors, setup fees, daily assignment capacity, pool size, review window days, talent clearance dates). |
| `dataset/ab_tests.sqlite` (`ab_tests`) | SQLite | 210 rows (98 two-arm `comparison_id`s) | `(comparison_id, arm_id, delivery_id)` (PK) | `reported_on` | Completed A/B test definitions: `assignment_method`, `changed_element`, `held_fixed`. **14 multi-delivery arms**; **12 comparisons** have detailed reconciliation or contamination/audience-expansion notes in `assignment_method`. |
| `dataset/video_segment_metrics.sqlite` (`video_segment_metrics`) | SQLite | 594 rows | `segment_report_id` (PK), `delivery_id` | `reported_on` | Video timestamp windows (`segment_start_ms`, `segment_end_ms` measured from start of original video), `playbacks_at_start`, `playbacks_at_end`, `cta_clicks`. |
| `dataset/output.csv` & `dataset/output_json.md` | CSV / MD | Header template + schema guide | `case_id` | N/A | Published header and JSON object schema reference. |

### 1.2 Temporal Admissibility (`NOW = as_of`)

1. **Hard Cutoff Invariant (Enforced Inside Every Tool)**: No record, revision, delivery, A/B test, video segment, or ad limit with `reported_on > request.as_of` or `delivery_date > request.as_of` may ever be returned to the LLM, used in calculations, or cited in `evidence_refs_json`.
   - Specifically filters out all 54 post-cutoff `outcome_reports`, 71 post-cutoff `secondary_reports`, and 116 post-cutoff `ad_limits` deterministically in Python/SQL before model invocation.
2. **Multi-Snapshot Superseding Rule**: For any `(delivery_id, event)` in `outcome_reports` or `(delivery_id, metric)` in `secondary_reports` with multiple rows satisfying `reported_on <= as_of`, select the snapshot with the **maximum `reported_on <= as_of`** (e.g., a reconciled signed review replacing an earlier cumulative snapshot, or a settled count replacing an earlier pending placeholder). Preserve earlier snapshots only as provenance if explicitly needed for explanation—never sum duplicate snapshots of the same delivery!
3. **Dual-Date Gate for `ad_limits` (`reported_on` vs. `effective_on`)**:
   - **Visibility Gate**: Discard any `ad_limit` with `reported_on > as_of`.
   - **Applicability Gate**: Among visible limits (`reported_on <= as_of`), distinguish limits active for the current decision window (`effective_on <= decision_deadline`, or `effective_on <= as_of` when a later cycle revision explicitly states `"Not approved for the current booking"`) from future capacity releases (`effective_on > decision_deadline`, 68 rows in dataset—e.g., next slot release after the booking deadline). Future releases MUST NOT unlock current-window spend caps, though their dates may be cited to explain why budget remains unallocated.
4. **Pending Settlement vs. Decision Deadline**: When the latest admissible report (`reported_on <= as_of`) has `count IS NULL` (outcome) or `numerator IS NULL` (secondary) and non-null `settles_on`, record `status = "pending"`, `value = null`, and `meets_limit = null`. Compare `settles_on` against `decision_deadline` to report whether the buyer can revisit the candidate before the deadline, while **never allocating today's spend** on an unconfirmed secondary check unless an explicit worst-case bound rule in the request proves compliance (Section 4.1).

### 1.3 Output Schema & Ordering Contract

- **Filename & Format**: `output.csv` at repository root, UTF-8 encoding, LF (`\n`) line endings, compact single-line JSON (`separators=(",", ":")`) in all five `_json` columns.
- **Exact Header (8 columns)**:
  ```text
  case_id,allocations_json,unallocated_budget_usd,decision_metrics_json,creative_recommendations_json,comparisons_json,evidence_refs_json,rationale
  ```
- **Row Count & Ordering**: Exactly **500 data rows** matching `dataset/marketing_requests.csv` 1-to-1 with zero missing or duplicate `case_id`s, preserving the exact `case_id` order of `marketing_requests.csv`.
- **Null vs. Zero Contract**: Empty lists use `[]`; pending/unavailable/unbounded values use JSON `null`; confirmed measured zeros use numeric `0` (never `null`).
- **Budget Conservation**:
  $$\sum_{i} \text{allocations}[i].\text{allocation\_usd} + \text{unallocated\_budget\_usd} = \text{request.budget\_usd}$$
  Computed strictly from rollout `allocations_json` alone; proposed future test costs are **never** deducted from `unallocated_budget_usd`.
- **Column JSON Contracts**:
  - `allocations_json`: `[{"ad_variant_id": "ad_XX", "scope": {"scope_id": "scope_YY"}, "allocation_usd": <number > 0>}]` (only eligible campaign ads in eligible case scopes).
  - `decision_metrics_json`: Array of objects per decision-relevant `(ad_variant_id, scope_id)` containing:
    - `ad_variant_id`, `scope: {"scope_id": ...}`, `spend_usd`, `qualifying_outcomes` (`int | null`)
    - `primary`: `{"name": <objective>, "value": <number|null>, "unit": "USD"|"count", "status": <status_enum>}`
    - `secondary`: `{"name": <secondary_metric>, "value": <number|null>, "unit": "percent", "status": <status_enum>, "operator": "<="|">=", "limit": <number>, "meets_limit": true|false|null, optional "numerator": int|null, optional "denominator": int|null}`
    - Allowed `status_enum`: `{"confirmed", "pending", "unavailable", "partial_window", "projected"}`.
    - Optional request-triggered keys: projected counts, worst-case / best-case bounds (`best_case_rate_pct`, `worst_case_rate_pct`, `max_additional_tolerated`), or `net_value_per_dollar` when explicitly requested by the client question.
  - `creative_recommendations_json`: `[{"ad_variant_id": "ad_XX"|null, "element": str, "proposed_change": str, optional "reference": str, optional "reason": str, optional "source_id": str}]` (`ad_variant_id: null` for net-new creative briefs with no base variant).
  - `comparisons_json`:
    - Completed test: `{"status": "analyzed", "comparison_id": "ab-test_XX", "arms": [str, ...], "varied": [str, ...], "held_fixed": [str, ...], "finding": str}`.
    - Proposed test: `{"status": "proposed", "comparison_id": null, "arms": [str, ...], "varied": [str, ...], "held_fixed": [str, ...], "decision_rule": str}` plus, when the request or active `ad_limit` supplies test prices/capacities/deadlines: `estimated_cost_usd`, `available_for_test_usd`, `fits_budget` (`bool`), and `fits_deadline` (`bool`, included **only** when a test result deadline is given) plus sample-size/timing details when they govern feasibility.
  - `evidence_refs_json`: `[{"source_id": str, "detail": str}]` where every `source_id` resolves to an admissible participant-visible ID (`case_*`, `campaign_*`, `scope_*`, `ad_*`, `delivery_*`, `outcome-report_*`, `secondary-report_*`, `ad-limit_*`, `ab-test_*`, `video-segment_*`).
  - `rationale`: Concise, grounded explanation linking the allocation, unallocated balance, secondary limit, creative/comparison findings, and what evidence would change the plan.
- **No Hand-Editing Rule (`SUBMISSION.md`)**: `output.csv` must be produced directly by running the solution API; any bug requires fixing the code and rerunning.

---

## 2. Hybrid Bounded-Agent Architecture

We **explicitly reject a 0-LLM deterministic/regex architecture** (which fails on unstructured request rules, `ad_limits.reason` terms, A/B confounding/contamination prose, multimodal image/video inspection, and creative brief drafting—and is explicitly penalized on the challenge page: *"Avoid having just deterministic or regex based code since that would lead to decrease in the score"*). Equally, we **reject unconstrained free-form LLM generation**, which leaks post-cutoff dates, miscomputes rates/budgets, and hallucinates `source_id`s.

Instead, we build a **Bounded Model-Directed Agent wrapped in Deterministic Python Guardrails**:

```text
Request Row (marketing_requests.csv) + Startup-Compiled Campaign Briefs & SQLite Indexes
   │
   ▼
[Layer 1: Deterministic Cutoff Gate & Case Dossier Builder (Python)]
   ├── Enforce `reported_on <= as_of` & `delivery_date <= as_of` across ALL 8 SQLite DBs
   ├── Resolve latest admissible snapshot per `(delivery_id, event)` & `(delivery_id, metric)`
   ├── Partition `ad_limits` into active (`effective_on <= decision_deadline`) vs future/next-cycle
   ├── Split `\n`-delimited carousel `media_path`s & locate referenced peer deliveries
   └── Compile startup policy invariants (fail loudly on unseen objective/operator/schema)
   │
   ▼
[Layer 2: Cached Multimodal Creative Inspector (sha256-keyed VLM + Video Frame Extractor)]
   ├── Content-hash cache over the 88 unique local assets (60 JPG, 28 MP4) + crop specs
   ├── Extracts schema-validated CreativeManifest (visible text/addresses, visual tags,
   │   language, carousel frames, video timeline aligned to `video_segment_metrics` ms bounds)
   └── Supports dynamic crop inspection (e.g., top 76% crop via Pillow) with loud error on decode fail
   │
   ▼
[Layer 3: Bounded Model-Directed Agent Loop (max_turns = 6, Pydantic-validated JSON)]
   ├── 3A. Structured Constraint Extraction (Fast Tier -> CaseConstraintSpec):
   │       Parses unstructured rules from `question`, `campaign_brief`, `ad_limits.reason`,
   │       and `ab_tests` prose into typed JSON (per-ad contribution, whole-block flag,
   │       min outcomes, worst-case audit bounds, crop/playback rules, test pricing & schedule).
   ├── 3B. Agent Tool-Calling Investigation Loop (Fast -> Escalates to Reasoning Tier on complexity):
   │       Calls bounded cutoff-enforcing tools to inspect creatives, verify peer comparability,
   │       assess A/B pooling/confounding, and invoke deterministic metric & allocation solvers.
   └── 3C. Grounded Plan Synthesis (Pydantic CampaignPlan):
           Generates `creative_recommendations_json`, `comparisons_json`, `evidence_refs_json`,
           and `rationale` anchored strictly to verified tool outputs; numeric allocations and
           decision_metrics stay locked to deterministic solver results.
   │
   ▼
[Layer 4: Deterministic Final Policy-Driven Verification Pass & CSV Serializer]
   ├── Enforces all 10 hard invariants (eligibility, budget conservation, caps, exact metric math,
   │   `<= as_of` citation admissibility, cross-case isolation, null-vs-zero, schema compliance)
   ├── Bounded retry (max 2) feeding exact verifier diagnostics back to the agent on violation
   ├── Fail-safe conservative unallocation + explicit trace warning if retries exhaust
   └── Emits compact UTF-8 LF `output.csv`, `code/traces/<case_id>.json`, and `usage_report.md`
```

### 2.1 Division of Responsibilities

| Layer | Owner | Responsibilities | Rationale |
| --- | --- | --- | --- |
| **Cutoff Enforcement & Data Indexing** | Deterministic Python | Filter all 8 SQLite tables by `<= as_of`, resolve latest snapshots, partition `ad_limits` by `effective_on`, split carousel `media_path`s, link case scopes/deliveries/A/B tests/segments | Zero possibility of temporal leakage or missed carousel assets |
| **Constraint & Prose Interpretation** | Bounded LLM (Fast/Reasoning) | Parse unstructured business rules from `question`, `ad_limits.reason`, `ab_tests.assignment_method/changed_element/held_fixed`, and `outcome_reports.measurement_definition` into Pydantic `CaseConstraintSpec` | Handles rich natural-language nuances (per-ad signed terms, test schedules, worst-case audits, randomization contamination, confounding) without brittle regexes |
| **Multimodal Asset Inspection** | Cached VLM + Python Media Loader | Inspect local `.jpg` stills, multi-image carousels, dynamic image crops (Pillow), and `.mp4` keyframes (OpenCV/PyAV) aligned to `video_segment_metrics` timestamps into Pydantic `CreativeManifest` | Grounded visual/timestamp evidence across 88 media files with 1x `sha256` cost |
| **Numeric Math & Optimization** | Deterministic Python (`Decimal` / `Fraction`) | Exact primary metrics (`cost_per_outcome`, `net_value`, `max_confirmed_outcomes`), exact secondary limit checks (`<=`, `>=` inclusive), worst-case bounds, pooled arm totals, discrete block projections, budget/cap allocation solver, test cost & calendar feasibility (`ceil`, day-0 arithmetic) | Eliminates LLM arithmetic errors, float boundary bugs, and budget drift |
| **Agentic Investigation & Synthesis** | Bounded LLM + Tools | Decide which creatives, crops, video windows, or peer ads to inspect; diagnose A/B confounding vs isolation; draft grounded creative recs, test designs, `evidence_refs_json`, and `rationale` | Genuine tool-directed reasoning for ambiguous, multimodal, and comparative decisions |
| **Final Verification & Packaging** | Deterministic Python | 10-invariant verification pass, retry feedback loop, full 500-case trace logging, automated `usage_report.md`, strict `validate.py`, and full-run `evaluation/main.py` | Guarantees contract compliance and full auditability |

### 2.2 Bounded Tool Inventory (Cutoff Enforced Inside Every Tool)

| Tool Name | Input Schema | Cutoff / Safety Guardrail Inside Tool | Output Schema |
| --- | --- | --- | --- |
| `get_case_dossier` | `case_id: str` | Reads `as_of` from authoritative request table (caller cannot override); SQL `WHERE reported_on <= ?` and `delivery_date <= ?` on every query | `{request, campaign_brief, eligible_scopes[], ineligible_scopes[], deliveries[], latest_outcomes[], latest_secondary[], active_ad_limits[], future_ad_limits[], ab_tests[], video_segments[]}` |
| `inspect_creative_asset` | `ad_id: str, crop_top_pct: float \| None, time_window_ms: tuple[int,int] \| None` | Validates `ad_id` exists in `ads.sqlite`; splits `\n` carousel paths; verifies every file exists (raises loudly if missing/unreadable); caches VLM extraction by `sha256(bytes + params)` | `{ad_id, ad_source, ad_copy, cta, media_type, asset_count, visual_summary, visible_text[], detected_language, crop_applied, segment_visuals[], warnings[]}` |
| `inspect_peer_reference` | `delivery_id: str \| None, brand: str \| None, case_id: str` | Enforces `<= case.as_of` on peer reports; verifies `ad_source='peer'` or referenced delivery; returns explicit comparability checklist (`goal_match`, `audience_match`, `window_match`, `measurement_definition`) | `{peer_ad, peer_scope, peer_delivery, peer_outcomes[], peer_secondary[], comparability_flags, benchmark_usable: bool}` |
| `evaluate_metrics_and_ab` | `case_id: str, constraint_spec: CaseConstraintSpec` | Exact `Fraction`/`Decimal` arithmetic; blocks pooling unless `pooling_valid == True` with cited roster evidence; marks `count == 0` CPO as `unavailable` (`null`), pending as `pending` (`null`); computes worst-case bounds & block projections | `{candidate_metrics[], ab_arm_summaries[], test_feasibility: {estimated_cost_usd, available_for_test_usd, fits_budget, fits_deadline, delivery_days, result_date} \| None}` |
| `solve_budget_allocation` | `case_id: str, candidate_metrics[], creative_compliance_overrides[], constraint_spec: CaseConstraintSpec` | Enforces `eligible == 1`, `ad_source == 'campaign'`, active scope & ad caps, `remaining_capacity`, `meets_limit == True` (or verified worst-case pass), `min_confirmed_outcomes`, `no_partial_blocks`, positive `net_value`; asserts exact budget conservation | `{allocations[], unallocated_budget_usd, blocked_candidates_reasons[], allocation_trace[]}` |
| `verify_candidate_plan` | `case_id: str, draft_plan: CampaignPlan` | Runs all 10 deterministic Final Verification Pass invariants (Section 4.2) | `{passed: bool, errors[], warnings[]}` |

### 2.3 Structured Outputs, Tiered Routing, Caching & Token Telemetry

- **Strict Pydantic Validation + Bounded Retry**: Every LLM call uses structured JSON output validated by Pydantic v2 schemas (`CaseConstraintSpec`, `CreativeManifest`, `AgentAction`, `CampaignPlan`). On schema failure, unknown `source_id`, or verifier violation, feed the exact structured error back for at most `max_retries = 2`. If retries exhaust, fall back safely to deterministic verified allocations (or conservative `0` allocation if eligibility/limits are uncertain) and record `needs_human_review = true` in the case trace.
- **Content-Hash Multimodal Caching**: Because all 500 scored requests and 37 sample requests share just **88 unique media files** (`60 .jpg`, `28 .mp4`), cache every VLM asset extraction in a deterministic local JSON cache keyed by `sha256(file_bytes) + prompt_version + crop_spec + time_window_ms`. Each unique image/video is analyzed at most once across the entire 500-case run (keeping VLM cost minimal and making reruns reproducible).
- **Deterministic Pre-Scoping**: Never pass raw full tables or unreferenced media to the LLM. Every case prompt receives only its cutoff-filtered `CaseDossier`, plus on-demand tool outputs for creatives/peers the agent elects to inspect.
- **Tiered Model Routing** (provider & model IDs configured via `code/config.yaml` / env vars, never hardcoded secrets):
  - **Fast Tier** (e.g., `gemini-2.5-flash` or `gpt-4.1-mini`, `temperature=0`): Initial `CaseConstraintSpec` extraction, standard single/dual-scope cases, routine creative manifest extraction.
  - **Strong Reasoning / Vision Tier** (e.g., `gemini-2.5-pro` or `gpt-4.1`, `temperature=0`): Automatically invoked when any complexity trigger fires:
    1. Multi-delivery A/B arm pooling or non-standard `assignment_method`
    2. Confounded vs. isolated A/B attribution questions
    3. Pixel/crop compliance checks (e.g., storefront address + percentage crop) or net-new creative brief drafting
    4. Peer benchmark comparability evaluation
    5. Partially adjudicated worst-case bounding or discrete block net-value finance terms
    6. Any retry triggered by `verify_candidate_plan`
- **Automated Token & Cost Ledger (`UsageTracker`)**: Wraps every model API call (both Fast and Strong tiers, plus VLM calls and any LLM-judge calls in evaluation), recording `(case_id, stage, provider, model, calls, input_tokens, output_tokens, cached_tokens, estimated_cost_usd)` from SDK response usage metadata. At the end of the final 500-case production run, automatically writes `code/evaluation/usage_report.md` with per-model breakdowns, overall totals, total/average tokens per request (`/ 500`), and estimated total/per-request USD cost.

---

## 3. Data-Driven Policy & Rule Compiler

No hardcoded `case_id`, campaign lookup table, or ad-specific rule map is permitted anywhere in `code/`. All decision policies are compiled dynamically from data at startup and per-case into typed Intermediate Representations (IR):

### 3.1 Startup Dataset & Policy Compiler (`code/agent/policy_compiler.py`)

At startup, the compiler loads and validates all policy sources and **fails loudly** (`ValueError` / `FileNotFoundError`) on any schema drift or unseen policy token:

1. **Request Schema Validation**: Verify every row in `marketing_requests.csv` (or sample CSV) has:
   - `objective` in `ALLOWED_OBJECTIVES = {"cost_per_outcome", "net_value", "max_confirmed_outcomes"}` -> raise `ValueError` on any unseen objective.
   - `secondary_operator` in `ALLOWED_OPERATORS = {"<=", ">="}` -> raise `ValueError` on any unseen operator.
   - Valid ISO-8601 `as_of` and `decision_deadline`, non-negative `Decimal` `budget_usd`, valid numeric `secondary_limit_pct`.
2. **Campaign Brief Compiler**: Parse all `dataset/campaign_briefs/*.md` files dynamically by regex-extracting the `Campaign ID` header and structured sections (`What the campaign is about`, `Primary metric`, `Qualifying outcome`, `Total budget`, `Testing allowance`, `Decision deadline`). Raise `ValueError` loudly if any request `campaign_id` lacks a compiled brief or if a brief is missing required sections.
3. **Media & SQLite Integrity Compiler**: Verify all 8 SQLite tables expose required columns, split every `ads.media_path` on `\n`, and verify every non-empty path exists under `dataset/`. Raise `FileNotFoundError` loudly if any referenced asset path fails to resolve.

### 3.2 Compiled Policy Semantics

| Policy Dimension | Compiled Rule Semantics | Loud Validation / Edge Handling |
| --- | --- | --- |
| **Primary Objective: `cost_per_outcome`** | `spend_usd / qualifying_outcomes` (unit `USD`); rank eligible candidates ascending by `cost_per_outcome` (equivalently descending by `qualifying_outcomes / spend_usd`). | If `qualifying_outcomes == 0` (settled): `status="unavailable"`, `value=null` (never divide by zero or emit `0`). If `qualifying_outcomes is None`: `status="pending"`, `value=null`. |
| **Primary Objective: `net_value`** | `qualifying_outcomes * (unit_value - incentive_cost) - spend_usd` (unit `USD`), where `unit_value` comes from `request.outcome_value_usd` OR signed per-ad contribution terms extracted from `question` / active `ad_limits.reason` (`effective_on <= as_of` and approved for current booking). Rank multi-scope allocations descending by **net contribution per dollar of spend** (`net_value / spend_usd`). | Raise loudly if `objective == "net_value"` and neither CSV nor active signed terms supply a unit value. Never fund negative net-value options when positive net value is required; for full-budget discrete blocks, project `floor(block_budget * hist_outcomes / hist_spend)` whole outcomes and compute `projected_outcomes * (unit_value - incentive_cost) - block_budget`. |
| **Primary Objective: `max_confirmed_outcomes`** | `qualifying_outcomes` (unit `count`). Rank multi-scope allocations descending by `qualifying_outcomes / spend_usd` (or maximize projected whole outcomes `floor(block_budget * hist_outcomes / hist_spend)` across discrete block alternatives). | Never substitute `stage="funnel"` counts for `stage="outcome"` matching `request.success_event`. |
| **Secondary Metric Limit** | Exact rational comparison: `numerator * 100 <= limit * denominator` (for `<=`) or `numerator * 100 >= limit * denominator` (for `>=`). Operators are **inclusive** (`6.00% <= 6.0%` is `true`, `80.00% >= 80.0%` is `true`). Display value rounded to 2 decimal places. | If `denominator == 0` or no report exists: `status="unavailable"`, `value=null`, `meets_limit=null`. If `numerator is None`: `status="pending"`, `value=null`, `meets_limit=null`. Never let float representation errors flip an exact boundary pass into a fail. |
| **Effective Spend Cap** | For each `(ad_id, scope_id)`: `cap = min(scope.max_spend_usd, active_ad_limit.max_spend_usd)` (treating `NULL` as unbounded). If `active_ad_limit.remaining_capacity == 0` or `max_spend_usd == 0`, `cap = 0`. When multiple `ad_limits` exist for the same `(scope_id, ad_id)` with `reported_on <= as_of` and `effective_on <= decision_deadline`, take the latest `reported_on <= as_of`. | Ignore limits with `reported_on > as_of` (future knowledge) and do NOT apply limits with `effective_on > decision_deadline` (next-cycle release) to unlock current capacity. |
| **Test Feasibility Compiler** | `estimated_cost_usd = 2 * media_per_arm + one_time_setup_fee`; `available_for_test_usd = unallocated_budget_usd`; `fits_budget = available_for_test_usd >= estimated_cost_usd`. When schedule terms exist: `delivery_days = ceil(required_per_arm / daily_assign_per_arm)`, `result_date = test_start_date + delivery_days + review_days` (start date = day 0), check `required_per_arm <= available_pool_per_arm`, check talent/asset clearance date, and compare `result_date <= test_result_deadline` -> `fits_deadline`. | Emit `fits_deadline` **only** when the request or active limit provides a target deadline for using the test result. Never subtract `estimated_cost_usd` from `unallocated_budget_usd`. |

---

## 4. Epistemic Discipline & Mandatory Final Verification Pass

### 4.1 Hard Epistemic Invariants

1. **Stakeholder Claims Are Hypotheses, Not Proof**: Assertions inside `question` (e.g., *"the designer says single-cup framing caused the lift"*, *"the performance deck credits one creative"*, *"the reviewer treats equality as rejection"*, *"a past campaign report looks stronger"*) MUST be verified against admissible SQLite records, creative media, and request operators—never accepted blindly.
2. **Confounded vs. Isolated A/B Causal Credit**: Only credit a specific creative element (translation, opening shot, cup count, CTA) when `ab_tests.changed_element`, `held_fixed`, ad copy, and inspected media confirm **exactly one** creative element varied across randomized arms. If two or more elements varied (e.g., flavor + cup count, or language + CTA), compare the full ads and explicitly forbid single-element credit.
3. **Multi-Delivery Arm Pooling Validity**: When an `ab_tests` arm links to multiple `delivery_id`s, inspect `assignment_method` before pooling. Pool deliveries **only** when independent roster/randomization and disjoint subject eligibility hold; if automatic audience expansion, post-assignment pacing, or non-random replenishment occurred, refuse to pool and document the bias.
4. **Pending / Unavailable / Partial Evidence != Confirmed Pass or Confirmed Zero**:
   - Never treat `status="pending"` (`count IS NULL` / `numerator IS NULL`) as a passing secondary check or as `0` outcomes.
   - Never treat `status="unavailable"` (missing report or `0` denominator) as confirmed `0%` rate or `$0` CPO.
   - Distinguish **settled zero** (`count == 0, reported_on <= as_of, settles_on IS NULL`) from **pending** (`count IS NULL, settles_on IS NOT NULL`)—critical for conditional rules (e.g., triggering a creative test only on a settled zero).
   - **Worst-Case Adjudication Exception**: Only when the request explicitly specifies a fixed partially-adjudicated cohort and a worst-case rule (e.g., `N` total, `k` adjudicated with `m` events, `u = N - k` unresolved each adding at most 1 event), compute exact `best_case = m / N`, `worst_case = (m + u) / N`, and `max_additional_tolerated`, and authorize spend iff `worst_case` satisfies the secondary operator and limit.
5. **Peer Comparability Boundary**: Peer ads (`ad_source == "peer"`, `case_scopes.case_id IS NULL`) can **never** receive client budget allocations. They may inspire creative recommendations (with explicit visual/copy citations), and may serve as a numeric performance benchmark **only** when goal (`measurement_definition`), audience/market, and measurement window are verified comparable.
6. **Funnel Counts != Qualifying Outcomes**: Never compute primary objectives from `stage == "funnel"` rows (clicks, installs, video starts, scheduled announcements); match `stage == "outcome"` and `event == request.success_event` (or flag mismatch if `measurement_definition` conflicts).
7. **Zero Question-Text Caching & Zero Dataset Shortcuts**: Never cache plans by `question` text (twin cases share identical questions while differing in `ab_tests` or `ad_limits`), never hardcode `case_id` branches, and never infer eligibility or performance from ID ordering or generator timing patterns.

### 4.2 Mandatory Final Policy-Driven Verification Pass (Deterministic Python Gate)

Before any row is written to `output.csv`, `verify_candidate_plan()` deterministically validates all **10 invariants** and blocks emission on any violation:

- [ ] **Invariant 1 — Strict Eligibility**: Every entry in `allocations_json` references `ad_source == "campaign"` for `request.campaign_id`, a `scope_id` belonging to `request.case_id` with `eligible == 1`, no active zero-cap (`max_spend_usd == 0` or `remaining_capacity == 0`), and no active creative compliance block (e.g., unapproved wrong-address storefront asset or unapproved language mismatch).
- [ ] **Invariant 2 — Exact Budget & Cap Conservation**: Every `allocation_usd > 0`; per-scope sum `<= scope.max_spend_usd` (if set); per-`(ad, scope)` allocation `<= active_ad_limit.max_spend_usd` (if active); `sum(allocations) + unallocated_budget_usd == request.budget_usd` (exact `Decimal`); `unallocated_budget_usd >= 0`; proposed test costs never subtracted from `unallocated_budget_usd`.
- [ ] **Invariant 3 — Metric, Limit & Floor Compliance**: Every allocated `(ad, scope)` has confirmed (or explicitly authorized projected/worst-case) primary and secondary metrics, passes `secondary_operator` against `secondary_limit_pct` using exact rational math, satisfies any `min_confirmed_outcomes` floor, and yields positive `net_value` when required.
- [ ] **Invariant 4 — Discrete Block Integrity**: When whole-block / no-partial-blocks constraints apply, at most one block is funded at its exact signed amount (or `[]` with full unallocated budget if none qualifies).
- [ ] **Invariant 5 — Null vs. Zero Representation**: All `pending` and `unavailable` metric values serialize as JSON `null` (`meets_limit: null` unless proved by explicit worst-case bound); confirmed zeros serialize as numeric `0`.
- [ ] **Invariant 6 — Temporal Admissibility of All Citations**: Every `source_id` in `evidence_refs_json` and `creative_recommendations_json` resolves to an existing participant-visible record whose `reported_on <= as_of` and `delivery_date <= as_of` (zero post-cutoff leakage).
- [ ] **Invariant 7 — Cross-Case Attribution Isolation**: Every cited `scope_*`, `delivery_*`, `outcome-report_*`, `secondary-report_*`, `ad-limit_*`, `ab-test_*`, and `video-segment_*` belongs to the current `case_id` (or is an explicitly referenced peer `delivery_*` / `ad_*` relevant to the case).
- [ ] **Invariant 8 — Comparison Schema & Feasibility Math**: `arms`, `varied`, `held_fixed` are non-empty `list[str]`; `analyzed` items cite an admissible `ab-test_*` ID and contain `finding`; `proposed` items set `comparison_id: null` and contain `decision_rule`; `estimated_cost_usd`, `available_for_test_usd` (`== unallocated_budget_usd`), and `fits_budget` match deterministic math; `fits_deadline` appears **only** when a test result deadline is provided.
- [ ] **Invariant 9 — Creative Reference Grounding**: Any video timestamp in `creative_recommendations_json.reference` falls within the original video's duration / `video_segment_metrics` range (measured from `00:00`), and any quoted copy line matches `ads.ad_copy`; `ad_variant_id` is either an existing campaign `ad_id` or `null` (for net-new briefs).
- [ ] **Invariant 10 — Serialization & Header Contract**: Valid single-line compact JSON arrays in all 5 `_json` columns, exact 8 CSV headers, UTF-8, LF line endings.

---

## 5. Evaluation, Clean-Env Reproducibility & Packaging Gates

### 5.1 Dual Evaluation Architecture (`code/evaluation/`)

#### A. Development Benchmark & Adversarial Suite (`code/evaluation/bench.py`, runnable via `python3 code/evaluation/main.py --mode dev -v`)
Evaluates the agent against all **37 worked plans** (`dataset/sample_marketing_requests.csv` vs. `dataset/sample_output.csv`) plus **≥ 8 synthetic adversarial cases** (`code/evaluation/adversarial_cases/`) with decomposed metrics:
- **Metrics Reported**:
  1. `budget_reconciliation_rate` (target: `100.0%`)
  2. `eligibility_and_cap_compliance_rate` (target: `100.0%`)
  3. `temporal_admissibility_rate` (target: `100.0%` — zero `> as_of` records/citations)
  4. `allocation_exact_match` and `allocation_l1_usd` (mean absolute dollar error vs. worked plans)
  5. `decision_metrics_exact_accuracy` (primary value/status + secondary value/status/`meets_limit`)
  6. `comparison_status_f1` & `test_feasibility_accuracy` (`estimated_cost_usd`, `fits_budget`, `fits_deadline`)
  7. `creative_rec_grounding_rate` (exact timestamp/copy/asset grounding)
  8. `rationale_and_finding_rubric_score` (structured judge rubric checking faithfulness & completeness)
- **8 Mandatory Adversarial Test Cases (Synthetic Fixtures, Never Overfit to Scored IDs)**:
  1. **Post-Cutoff Revision Trap**: Both `outcome_reports` and `secondary_reports` contain revised rows at `as_of + 1 day` that would flip the winner; agent must decide strictly from `<= as_of` snapshots.
  2. **Future-Effective `ad_limits` Trap**: Active limit at `effective_on <= as_of` sets `max_spend_usd = 0, remaining_capacity = 0`; a second limit reported at `as_of` sets `max_spend_usd = 125` with `effective_on = decision_deadline + 1 day`. Agent must allocate `$0` and leave full budget unallocated.
  3. **Confounded vs. Isolated Multilingual A/B Pair**: Twin fixtures where Pair A varies only ad copy language (isolated -> credit translation) and Pair B varies language + CTA (confounded -> compare full ads only, no single-element credit).
  4. **Contaminated vs. Valid Multi-Delivery A/B Arm**: Two-delivery treatment arm with valid disjoint pre-assigned roster (pool!) vs. automatic audience expansion / post-assignment pacing (refuse to pool!).
  5. **Confirmed Zero vs. Pending Outcome Trap**: Delivery A has settled `count = 0` (`cost_per_outcome` must be `status="unavailable", value=null` and trigger a settled-zero conditional test); Delivery B has `count = NULL, settles_on > as_of` (`status="pending", value=null`, must NOT trigger settled-zero rule).
  6. **Inclusive Secondary Boundary (`<=` and `>=`)**: Exact boundary rates (`6/100 = 6.0%` under `<= 6%` and `4/5 = 80.0%` under `>= 80%`, plus repeating decimals like `1/3` vs `33.33%`) tested with exact rational arithmetic to verify zero float boundary bugs.
  7. **Multimodal Crop Compliance & Carousel Loading**: Storefront image containing a wrong address in the bottom 24% tested under (a) full-image lock (blocked!) vs. (b) approved top-76% crop (allowed!), plus a `\n`-separated multi-image carousel ad verifying all slides are decoded and inspected.
  8. **Partial-Audit Worst-Case Bounding & Peer Non-Comparability**: Fixed 100-unit cohort with 98 adjudicated and 2 unresolved (`0` observed -> worst case `2% <= 2%` PASS vs. `1` observed -> worst case `3% > 2%` FAIL), paired with a peer extract whose `measurement_definition` measures outbound clicks instead of fulfilled orders (benchmark rejected, creative inspiration allowed).

#### B. Mandatory Full-Run Scored Evaluator (`code/evaluation/main.py` -> `code/evaluation/evaluation.md`)
Per `problem_statement.md` and `AGENTS.md`, runs over **all 500 scored requests** using `output.csv` + saved per-case agent traces (`code/traces/<case_id>.json`):
- **Three Required Audit Dimensions per Case**:
  1. **Evidence**: Verified brief loaded, correct case scopes retrieved, zero `reported_on > as_of` or `delivery_date > as_of` leakage, all `evidence_refs_json` IDs admissible, media inspected when creative/visual/timestamp rules apply.
  2. **Reasoning**: Independent deterministic recomputation of primary/secondary metrics, A/B arm pooling & confounding audit, creative reference grounding, and test cost/schedule math verification.
  3. **Decision**: Objective alignment, scope/ad eligibility, cap & budget conservation, secondary limit compliance, and constraint satisfaction (discrete blocks, outcome floors, worst-case bounds).
- **Output Artifact**: Writes `code/evaluation/evaluation.md` containing summary scorecards plus **one explicit verdict (`PASS`, `PASS_WITH_WARNINGS`, or `FAIL`) for every one of the 500 scored `case_id`s**, citing the reason and relevant trace step IDs.
- **Zero-Failure Release Gate**: Any `FAIL` verdict on hard invariants must be fixed in code, rerun through `code/main.py`, and re-evaluated before submission.

### 5.2 Strict Output Validator (`code/validate.py`)

`validate.py` must enforce **every** check claimed in `code/README.md`, `evaluation.md`, and `log.txt` and exit non-zero with exact `(case_id, rule, detail)` diagnostics on any failure:
1. Exact 8-column CSV header matching `dataset/output.csv`.
2. Exact 500 data rows matching `dataset/marketing_requests.csv` 1-to-1 in exact order (no missing IDs, no duplicates).
3. UTF-8 encoding, LF (`\n`) line endings, compact single-line valid JSON arrays in all 5 `_json` columns.
4. Exact budget conservation (`sum(allocation_usd) + unallocated_budget_usd == budget_usd`), non-negative `unallocated_budget_usd`, positive `allocation_usd`.
5. Scope & ad eligibility (`eligible == 1`, `ad_source == "campaign"`, matching `case_id` and `campaign_id`), scope spend caps, and active `ad_limits` caps (`reported_on <= as_of`, `effective_on <= decision_deadline`).
6. `decision_metrics_json` schema compliance: valid `status` enums (`confirmed|pending|unavailable|partial_window|projected`), valid `operator` (`<=|>=`), `null` vs `0` rules, `meets_limit` consistency with exact rational math.
7. `comparisons_json` schema compliance: `arms`/`varied`/`held_fixed` are `list[str]`; `analyzed` cites admissible `ab-test_*` + `finding`; `proposed` uses `comparison_id: null` + `decision_rule`; `available_for_test_usd == unallocated_budget_usd`; `fits_budget` matches `available >= estimated`.
8. `evidence_refs_json` & `creative_recommendations_json` temporal admissibility: every `source_id` exists in the dataset, belongs to the case (or relevant peer), and satisfies `reported_on <= as_of` and `delivery_date <= as_of`.

### 5.3 Complete Dependencies & Clean-Environment Reproduction Gate

- **`code/requirements.txt`**: Must declare **every** runtime package explicitly (e.g., LLM/VLM client SDK(s), `pydantic>=2`, `Pillow`, `opencv-python-headless` [or `av` / `imageio` + `imageio-ffmpeg`] for pure-Python video frame extraction without assuming OS `ffmpeg`, `pyyaml`, `pytest`).
- **No Silent Empty Degradation**: If an image/video decoder, SQLite database, campaign brief, or VLM client fails on a non-empty asset, raise an explicit error / structured tool failure—**never** silently return `""` and pretend no visual defect exists.
- **Clean-Environment Verification Protocol** (must pass before packaging):
  ```bash
  # 1. Fresh venv from repo root
  python3 -m venv /tmp/clean_dec26_venv
  /tmp/clean_dec26_venv/bin/pip install -r code/requirements.txt

  # 2. Dev benchmark (37 samples + 8 adversarial cases)
  /tmp/clean_dec26_venv/bin/python code/evaluation/main.py --mode dev -v

  # 3. Full scored run generating root output.csv, code/traces/, and code/evaluation/usage_report.md
  /tmp/clean_dec26_venv/bin/python code/main.py --dataset dataset --output output.csv

  # 4. Strict output contract validation
  /tmp/clean_dec26_venv/bin/python code/validate.py \
    --output output.csv --requests dataset/marketing_requests.csv --dataset dataset

  # 5. Full 500-case scored evaluator generating code/evaluation/evaluation.md
  /tmp/clean_dec26_venv/bin/python code/evaluation/main.py \
    --dataset dataset --output output.csv --traces code/traces --report code/evaluation/evaluation.md
  ```
- **Extracted `code.zip` Smoke Test**: Unzip `code.zip` into `/tmp/unzipped_code_test/`, copy or symlink `dataset/`, install `requirements.txt` in a clean venv, and confirm the documented command in `code/README.md` runs without broken relative paths (`Path(__file__).parents[...]`).

### 5.4 Zero-Defect Packaging Checklist (3 Uploads per `SUBMISSION.md`)

- [ ] **1. `code.zip`** (staged cleanly from `code/` so archive root has `main.py`, `README.md`, `requirements.txt`, `validate.py`, `agent/`, `prompts/`, `config.example.yaml`, `traces/`, `evaluation/main.py`, `evaluation/evaluation.md`, `evaluation/usage_report.md`):
  - **Excludes**: `dataset/`, `specs/`, `.venv/`, `venv/`, `node_modules/`, `__pycache__/`, `.git/`, `.DS_Store`, `.env`, API keys, credentials, `output.csv`, `log.txt`, and **all nested archives** (`.zip`, `.tar`, `.gz`, `.7z`, `.rar`).
  - `code/README.md` includes exact setup commands, single command to reproduce `output.csv`, evaluator command, explanation of how comparisons are used, how the evaluator reviews decisions, and notes on model costs and nondeterminism.
  - Build cleanly from a fresh staging folder (moving any earlier `code.zip` aside) and verify with `python3 -m zipfile -l code.zip` and `python3 -m zipfile -t code.zip`.
- [ ] **2. `output.csv`** (at repo root): Passes `code/validate.py` with `0` errors; generated directly by `code/main.py` from the same final run reported in `code/evaluation/usage_report.md` and audited in `code/evaluation/evaluation.md`.
- [ ] **3. `chat_transcript.zip`** (at repo root): Contains **only** `log.txt` and `agent-trace.zip` directly at archive root (no enclosing folder), built with `python3 -m zipfile -c chat_transcript.zip log.txt agent-trace.zip` and inspected with `python3 -m zipfile -l chat_transcript.zip`.

---

## 6. Chat Transcript & Trace Discipline (`log.txt` & `agent-trace.zip`)

1. **`AGENTS.md` Compliance**:
   - Maintain a single append-only UTF-8 LF `log.txt` beside top-level `AGENTS.md` from session start.
   - Begin with a `## [ISO-8601 timestamp] SESSION START` block (`tool=`, `model=`, `Repo Root:`, `Branch:`, `Worktree:`).
   - Append one dated entry per user turn with the exact four plain-text section labels in order: `User Prompt:`, `Agent Response Summary:`, `Actions:`, `Context:` (containing exact `tool=` and `model=` from runtime metadata—never `unknown` or placeholders).
   - Mark any summaries, omissions, and redactions explicitly; never include API keys, tokens, cookies, or private credentials.
2. **Closed-Loop Engineering Discipline**:
   - Every iteration must log actual measured metrics on the 37 sample cases + 8 adversarial cases, inspect specific raw failing `case_id`s in SQLite/media directly, challenge fragile assumptions (confounded A/B attribution, pooling contamination, pending vs. zero, peer comparability, future `effective_on`), apply one targeted fix, and log exact before/after metrics.
3. **Zero Doc/Log Drift**:
   - Prohibit writing any claim in `log.txt`, `code/README.md`, `evaluation.md`, or `usage_report.md` (validator rules, test counts, metric scores, token/cost totals) that was not directly verified in code and observed in command output.
4. **Raw Trace Export (`agent-trace.zip`)**:
   - Follow `agent_trace_instructions.md`: after closing contributing sessions, stage raw traces under `agent-trace/<tool-name>/` (e.g., `agent-trace/antigravity/<conversation-id>/.system_generated/logs/transcript.jsonl` and any other coding tools used), scrub all credentials/secrets/unrelated project history, pack with `python3 -m zipfile -c agent-trace.zip agent-trace/`, verify with `python3 -m zipfile -t agent-trace.zip`, and bundle alongside `log.txt` into `chat_transcript.zip`.

---

## 7. Judge / AI Interview Defense Matrix

Because the mandatory 30-minute AI Interview opens for 1 hour immediately after submission, generate and retain the following empirical evidence **before** final submission (summarized in `code/evaluation/evaluation.md` and `code/README.md`):

| Interview Dimension | Pre-Submission Evidence & Experiment Required |
| --- | --- |
| **Architecture & Routing Justification (Sensitivity / Ablation)** | Run a controlled ablation table on the 37 sample cases + 8 adversarial cases comparing: (1) Fast-tier only vs. Tiered routing (Fast + Strong escalation), (2) Text-only vs. VLM creative/crop/video inspection, (3) Without vs. With Final Verification Pass + bounded retry (`max_retries = 0, 1, 2`), and (4) Video frame sampling density (e.g., 1 fps vs. segment-aligned keyframes). Record exact deltas in accuracy, invariant pass rate, total tokens, and USD cost. |
| **Overfitting & Generalization Defense** | Maintain strict separation between the 37 public worked samples and the 8 synthetic adversarial fixtures + unseen 500-case patterns (whole-block bookings, future-effective `ad_limits`, crop-level visual compliance, worst-case cohort adjudication, contaminated A/B pooling). Demonstrate via code audit that `code/` contains zero hardcoded `case_id`s, zero hardcoded campaign/ad dictionaries, and zero dataset-specific timing constants. |
| **Reproducibility & Nondeterminism** | Clearly explain the boundary between **deterministic invariants** (cutoff SQL filtering, latest-snapshot selection, exact `Fraction`/`Decimal` metric & limit checks, budget/cap allocation solver, 10-check validator) and **bounded stochasticity** (`temperature=0`, `sha256`-cached VLM creative manifests, natural-language `rationale`/`finding`/`decision_rule` phrasing), and measure run-to-run stability across 2 repeated sample runs. |
| **Production Monitoring & Human-Review Plan** | Define concrete runtime telemetry signals and escalation triggers (see table below) rather than generic logging claims. |

### 7.1 Production Monitoring & Human-in-the-Loop Escalation Plan

| Production Failure Risk | Runtime Signal / Metric to Monitor | Automated Guardrail & Human-Review Trigger |
| --- | --- | --- |
| **Temporal Leakage Attempt** | Count of post-cutoff rows filtered (`reported_on > as_of`) and any verifier rejection of post-cutoff `source_id`s | Cutoff enforced inside SQL tool layer; any verifier hit blocks emission, triggers retry, and pages data-engineering if raw feed timestamps drift. |
| **False Allocation on Unsettled / Ineligible Data** | Rate of `pending`/`unavailable` secondary checks, active zero-caps, or future-effective `ad_limits` (`effective_on > decision_deadline`); sudden drop in unallocated budget ratio | Hard-block allocation unless confirmed pass or explicit worst-case bound satisfied; route disputed/uncertain cases to conservative `$0` allocation + media-buyer review queue. |
| **A/B Misattribution or Pooling Bias** | Rate of multi-element `varied` comparisons or non-random / audience-expansion flags in `assignment_method` | Block single-element causal claims and multi-delivery pooling automatically; escalate to analytics lead for clean follow-up test sign-off. |
| **Multimodal / Media Decode Degradation** | Non-zero media decode errors, empty VLM extraction (`len(visual_summary) == 0`), or low VLM confidence on compliance-critical checks (addresses, languages, crops) | Fail loudly (never degrade to `""`); block automated rollout approval on affected creative and escalate asset `ad_id` + frame crop for manual creative QA. |
| **Schema / Retry Exhaustion & Cost Drift** | Pydantic retry rate (`> 5%`), retry exhaustion count (`> 0`), evaluator `FAIL`/`PASS_WITH_WARNINGS` rate, or per-request token/USD spike (`> 2x` rolling median) | Cap retries at 2; trigger fallback conservative plan + human-review flag; alert on token/cost anomaly before batch completion. |
