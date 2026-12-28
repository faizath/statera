<div align="center">

<img src="assets/logo.png" alt="Statera logo" width="100%">

# ⚖️ Statera

**Bounded AI agent for exact campaign budgeting**

Evaluates ad performance, creative media, and A/B tests under strict reporting cutoffs to split marketing budgets with exact arithmetic.

[![Demo](https://img.shields.io/badge/Demo-Google_Drive-4285F4?style=for-the-badge&logo=googledrive&logoColor=white)](https://drive.google.com/file/d/1iHrh5eNJVl2oLW7PxKx5shHwMUHtk4w5/preview)

![Python](https://img.shields.io/badge/Python-3.12+-3776AB?style=for-the-badge&logo=python&logoColor=white)
![Pydantic](https://img.shields.io/badge/Pydantic-v2-E92063?style=for-the-badge&logo=pydantic&logoColor=white)
![SQLite](https://img.shields.io/badge/SQLite-8_Tables-003B57?style=for-the-badge&logo=sqlite&logoColor=white)
![OpenAI API](https://img.shields.io/badge/OpenAI_API-Compatible-412991?style=for-the-badge&logo=openai&logoColor=white)
![PyAV](https://img.shields.io/badge/PyAV-FFmpeg-007808?style=for-the-badge&logo=ffmpeg&logoColor=white)
![pytest](https://img.shields.io/badge/pytest-Audit_Suite-0A9EDC?style=for-the-badge&logo=pytest&logoColor=white)

</div>

---

## 🎬 Demo

<div align="center">
  <a href="https://drive.google.com/file/d/1iHrh5eNJVl2oLW7PxKx5shHwMUHtk4w5/preview">
    <img src="assets/statera.webp" alt="Statera demo" width="100%">
  </a>
  <br>
  <sub>▶ Click to watch the full demo on Google Drive</sub>
</div>

---

## 🔍 What is Statera?

**Statera** is a campaign evaluation and budget-allocation agent that decides which ads to fund,
which markets and placements to run them in, and how much remaining budget to leave unallocated
across multi-variant marketing campaigns. Point `main.py` at a dataset of campaign briefs, SQLite
performance tables, and local image or video creatives, and it writes one audited plan per request
with exact USD allocations, decision metrics, creative recommendations, A/B comparisons, source
citations, and a rationale.

Underneath, Statera separates judgment from arithmetic across four layers. A deterministic compiler
parses all 30 campaign briefs and locks every SQLite query to `reported_on <= as_of` and
`delivery_date <= as_of` so late snapshots and future limits cannot leak into a decision. A
`sha256`-cached multimodal inspector decodes stills, multi-slide carousels, dynamic vertical crops,
and timestamp-labeled video keyframes once per unique asset. A bounded tool-calling agent interprets
unstructured request rules, A/B test designs, and peer references, hands all optimization to exact
`Decimal`/`Fraction` calculators, and checks every plan against a mandatory 10-invariant verifier
before release.

### 🎯 Built for

**[HackerRank Orchestrate — December 2026](https://www.hackerrank.com/contests/hackerrank-orchestrate-december26/challenges/are-the-campaigns-working/leaderboard)** is a global 24-hour individual AI-agent hackathon organized by HackerRank as part of its monthly Orchestrate series. Participants independently design, build, and submit an AI agent and evaluator for a real-world engineering brief — in the December 2026 edition, **Are the Campaigns Working?** — followed by a 30-minute voice-based AI interview, with submissions evaluated across four weighted signals: **Code ZIP (30%)**, **Output CSV (30%)**, **AI Interview (30%)**, and **AI Chat Transcript (10%)**.

Statera was built for this hackathon under the *Are the Campaigns Working?* challenge — combining cutoff-locked SQLite retrieval, `sha256`-cached multimodal creative inspection, exact rational optimization, and an independent 500-case evaluator to turn 30 client briefs and 500 marketing requests into auditable budget plans.

---

## 🏆 Achievement

### 🥈 Silver Medalist (#18 / 4,459 · Top 1%) — [HackerRank Orchestrate December 2026](https://www.hackerrank.com/contests/hackerrank-orchestrate-december26/challenges/are-the-campaigns-working/leaderboard)

Placed **#18 out of 4,459 participants** (Silver Medalist, Top 1%) in the December 2026 edition with an official score of **82.9 / 100** across all four signals — Code ZIP (`25.2 / 30`), Output CSV (`24.8 / 30`), AI Interview (`23.7 / 30`), and Chat Transcript (`9.2 / 10`) — backed by `500 / 500` scored audit passes, `0` contract validator errors, and `100.0%` exact allocation match on the 37 worked sample cases.

<div align="center">
  <img src="assets/orchestrate-dec26.png" alt="Statera at HackerRank Orchestrate December 2026" width="600">
  <p><em>HackerRank Orchestrate December 2026 verified achievement certificate — Final Rank #18 / 4,459</em></p>
</div>

---

## ❓ Problem → 💡 Solution

| ❓ Problem | 💡 How Statera solves it |
|---|---|
| **Temporal leakage from late reports and future limits** — Performance snapshots published after `as_of` or spending limits effective after `decision_deadline` silently corrupt budget decisions if queried naively. | **Cutoff-locked SQLite dossier** — `dossier.py` enforces `reported_on <= as_of` and `delivery_date <= as_of` inside every SQL query, supersedes revised snapshots to the latest admissible report, and partitions `ad_limits` into active and future windows. |
| **Floating-point drift and ungrounded LLM math** — Asking a language model to sum budgets, check inclusive secondary-rate limits, or schedule multi-slot A/B tests leads to rounding errors and broken caps. | **Exact rational calculators and optimizer** — `calculators.py` and `optimizer.py` evaluate primary metrics, inclusive secondary limits (`<=`/`>=`), discrete whole-block bookings, and day-0 test cost/calendar feasibility in exact `Decimal` and `Fraction` arithmetic outside the model. |
| **Creative compliance defects hidden in media assets** — Cropped storefront signs, multi-slide carousel mismatches, or late video product demos do not show up in tabular delivery metrics. | **`sha256`-cached multimodal inspector** — `media.py` decodes stills, carousels, dynamic vertical crops (`Pillow`), and timestamp-labeled video keyframes aligned to `video_segment_metrics` (`PyAV`), caching each VLM manifest by content hash so all 88 unique assets are inspected once across 500 cases. |
| **Silent schema errors and hallucinated citations** — A single ineligible scope, mismatched budget balance, or post-cutoff citation invalidates an entire campaign plan. | **Mandatory 10-invariant final verifier** — `verifier.py` validates eligibility, exact budget and cap conservation, metric compliance, null-vs-zero semantics, citation admissibility, and rationale consistency inside `submit_campaign_plan`, escalating from fast to strong model across up to 2 bounded retries. |

---

## 📸 Screenshots

<table>
<tr>
<td width="50%" align="center"><b>Offline &amp; adversarial test suite</b><br><br><img src="assets/screenshots/1.webp" alt="Terminal output running pytest tests -v showing all 10 offline unit, 37-sample baseline, and 8 synthetic adversarial tests passing in 2.05s" width="100%"></td>
<td width="50%" align="center"><b>Online live agent run (--limit 1)</b><br><br><img src="assets/screenshots/2.webp" alt="Split view showing a live gpt-6-luna execution on case_36 ($0.0051, 11,722 tokens) passing verification alongside the generated $125 allocation plan JSON" width="100%"></td>
</tr>
<tr>
<td width="50%" align="center"><b>500-case contract validation &amp; adversarial gate</b><br><br><img src="assets/screenshots/3.webp" alt="Terminal output confirming VALIDATION PASSED with 0 errors across 500 rows and 7,170 citations alongside 8 of 8 synthetic adversarial trap passes" width="100%"></td>
<td width="50%" align="center"><b>37-sample development benchmark scorecard</b><br><br><img src="assets/screenshots/4.webp" alt="Agent results report card showing 37 of 37 worked samples with 100.0% exact allocation match ($0.00 mean L1 error) and 1.0000 comparison and creative F1" width="100%"></td>
</tr>
<tr>
<td width="50%" align="center"><b>Scored 500-case audit &amp; ablation study</b><br><br><img src="assets/screenshots/5.webp" alt="Audit report card showing 500 of 500 PASS across Evidence, Reasoning, and Decision pillars alongside the 5-variant model, vision, and verifier ablation table" width="100%"></td>
<td width="50%" align="center"><b>Token usage, cost &amp; per-case trace</b><br><br><img src="assets/screenshots/6.webp" alt="Split card pairing the $7.85 total cost and 1,027-call model breakdown across gpt-6-luna and grok-4-7 with the structured escalation trace for case_59" width="100%"></td>
</tr>
</table>

---

## 📦 Repository

| Repository | Description | Tech Stack | Deployment |
|---|---|---|---|
| [**statera**](https://github.com/faizath/statera) | Bounded multimodal campaign evaluation and budget-allocation agent with deterministic math guardrails, strict contract validator, and 500-case evaluator. | Python · Pydantic · SQLite · PyAV · Pillow | — |

---

<div align="center">
<sub>© 2026 Faiz Atharrahman</sub>
</div>
