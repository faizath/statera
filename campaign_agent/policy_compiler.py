"""Startup data-driven policy & dataset integrity compiler (fails loudly on unseen rules/schema drift)."""

from __future__ import annotations

import csv
import re
import sqlite3
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path

from .schemas import CampaignBrief, MarketingRequest, ObjectiveType, SecondaryOperator


REQUIRED_SQLITE_COLUMNS: dict[str, tuple[str, set[str]]] = {
    "ads.sqlite": ("ads", {"ad_id", "campaign_id", "ad_copy", "cta", "media_path", "ad_source", "brand"}),
    "case_scopes.sqlite": (
        "case_scopes",
        {
            "scope_id",
            "case_id",
            "country",
            "region",
            "audience",
            "platform",
            "channel",
            "device",
            "os",
            "language",
            "age_band",
            "eligible",
            "max_spend_usd",
        },
    ),
    "delivery_report.sqlite": (
        "delivery_report",
        {"delivery_id", "scope_id", "delivery_date", "impressions", "clicks", "interactions", "video_starts", "spend_usd", "ad_id"},
    ),
    "outcome_reports.sqlite": (
        "outcome_reports",
        {"report_id", "delivery_id", "event", "stage", "count", "reported_on", "settles_on", "measurement_definition"},
    ),
    "secondary_reports.sqlite": (
        "secondary_reports",
        {"report_id", "delivery_id", "metric", "numerator", "denominator", "window_days", "reported_on", "settles_on"},
    ),
    "ad_limits.sqlite": (
        "ad_limits",
        {"limit_id", "scope_id", "ad_id", "max_spend_usd", "remaining_capacity", "effective_on", "reported_on", "reason"},
    ),
    "ab_tests.sqlite": (
        "ab_tests",
        {"comparison_id", "arm_id", "delivery_id", "assignment_method", "changed_element", "held_fixed", "reported_on"},
    ),
    "video_segment_metrics.sqlite": (
        "video_segment_metrics",
        {
            "segment_report_id",
            "delivery_id",
            "segment_start_ms",
            "segment_end_ms",
            "playbacks_at_start",
            "playbacks_at_end",
            "cta_clicks",
            "reported_on",
        },
    ),
}


def _parse_iso_date(raw: str, field_name: str, case_id: str) -> str:
    val = (raw or "").strip()
    try:
        date.fromisoformat(val)
    except ValueError as exc:
        raise ValueError(f"Invalid ISO date for {field_name} in {case_id}: {raw!r}") from exc
    return val


def _parse_decimal(raw: str, field_name: str, case_id: str, allow_empty: bool = False) -> Decimal | None:
    val = (raw or "").strip()
    if val == "":
        if allow_empty:
            return None
        raise ValueError(f"Missing required numeric field {field_name} in {case_id}")
    try:
        return Decimal(val)
    except InvalidOperation as exc:
        raise ValueError(f"Invalid decimal for {field_name} in {case_id}: {raw!r}") from exc


def load_marketing_requests(csv_path: Path) -> list[MarketingRequest]:
    """Load and strictly validate marketing request CSV; fail loudly on unknown objectives/operators."""
    if not csv_path.is_file():
        raise FileNotFoundError(f"Requests CSV not found: {csv_path}")

    requests: list[MarketingRequest] = []
    seen_ids: set[str] = set()

    with csv_path.open("r", encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        required_cols = {
            "case_id",
            "campaign_id",
            "question",
            "as_of",
            "decision_deadline",
            "budget_usd",
            "objective",
            "success_event",
            "outcome_value_usd",
            "incentive_cost_usd",
            "secondary_metric",
            "secondary_operator",
            "secondary_limit_pct",
        }
        actual_cols = set(reader.fieldnames or [])
        missing_cols = required_cols - actual_cols
        if missing_cols:
            raise ValueError(f"Requests CSV {csv_path} missing required columns: {sorted(missing_cols)}")

        for row in reader:
            cid = (row["case_id"] or "").strip()
            if not cid:
                raise ValueError(f"Empty case_id encountered in {csv_path}")
            if cid in seen_ids:
                raise ValueError(f"Duplicate case_id {cid!r} in {csv_path}")
            seen_ids.add(cid)

            raw_obj = (row["objective"] or "").strip()
            try:
                objective = ObjectiveType(raw_obj)
            except ValueError as exc:
                raise ValueError(
                    f"Unrecognized objective {raw_obj!r} in {cid}; allowed={[e.value for e in ObjectiveType]}"
                ) from exc

            raw_op = (row["secondary_operator"] or "").strip()
            try:
                operator = SecondaryOperator(raw_op)
            except ValueError as exc:
                raise ValueError(
                    f"Unrecognized secondary_operator {raw_op!r} in {cid}; allowed={[e.value for e in SecondaryOperator]}"
                ) from exc

            budget = _parse_decimal(row["budget_usd"], "budget_usd", cid)
            assert budget is not None
            if budget < 0:
                raise ValueError(f"Negative budget_usd {budget} in {cid}")

            limit_pct = _parse_decimal(row["secondary_limit_pct"], "secondary_limit_pct", cid)
            assert limit_pct is not None

            requests.append(
                MarketingRequest(
                    case_id=cid,
                    campaign_id=(row["campaign_id"] or "").strip(),
                    question=(row["question"] or "").strip(),
                    as_of=_parse_iso_date(row["as_of"], "as_of", cid),
                    decision_deadline=_parse_iso_date(row["decision_deadline"], "decision_deadline", cid),
                    budget_usd=budget,
                    objective=objective,
                    success_event=(row["success_event"] or "").strip(),
                    outcome_value_usd=_parse_decimal(row["outcome_value_usd"], "outcome_value_usd", cid, allow_empty=True),
                    incentive_cost_usd=_parse_decimal(row["incentive_cost_usd"], "incentive_cost_usd", cid, allow_empty=True),
                    secondary_metric=(row["secondary_metric"] or "").strip(),
                    secondary_operator=operator,
                    secondary_limit_pct=limit_pct,
                )
            )

    if not requests:
        raise ValueError(f"Requests CSV {csv_path} contains zero rows")
    return requests


def compile_campaign_briefs(briefs_dir: Path) -> dict[str, CampaignBrief]:
    """Dynamically parse all dataset/campaign_briefs/*.md files; fail loudly on missing sections."""
    if not briefs_dir.is_dir():
        raise FileNotFoundError(f"Campaign briefs directory not found: {briefs_dir}")

    briefs: dict[str, CampaignBrief] = {}
    md_files = sorted(briefs_dir.glob("*.md"))
    if not md_files:
        raise ValueError(f"Zero campaign brief markdown files found in {briefs_dir}")

    for path in md_files:
        text = path.read_text(encoding="utf-8")
        title_m = re.search(r"^#\s+(.+)$", text, flags=re.MULTILINE)
        cid_m = re.search(r"\*\*Campaign ID\*\*\s*`([^`]+)`", text)
        about_m = re.search(r"##\s+What the campaign is about\s+(.+?)(?=\n##\s+|\Z)", text, flags=re.DOTALL)
        pm_m = re.search(r"\*\*Primary metric\*\*\s*(.+)", text)
        qo_m = re.search(r"\*\*Qualifying outcome\*\*\s*(.+)", text)
        tb_m = re.search(r"\*\*Total budget\*\*\s*(.+)", text)
        ta_m = re.search(r"\*\*Testing allowance\*\*\s*(.+)", text)
        dd_m = re.search(r"\*\*Decision deadline\*\*\s*(.+)", text)

        missing = [
            name
            for name, m in (
                ("title", title_m),
                ("campaign_id", cid_m),
                ("about", about_m),
                ("primary_metric", pm_m),
                ("qualifying_outcome", qo_m),
                ("total_budget", tb_m),
                ("testing_allowance", ta_m),
                ("decision_deadline", dd_m),
            )
            if m is None
        ]
        if missing:
            raise ValueError(f"Campaign brief {path.name} missing required fields: {missing}")

        cid = cid_m.group(1).strip()  # type: ignore[union-attr]
        if cid in briefs:
            raise ValueError(f"Duplicate campaign_id {cid!r} across briefs ({briefs[cid].file_name}, {path.name})")

        briefs[cid] = CampaignBrief(
            campaign_id=cid,
            brand_title=title_m.group(1).strip(),  # type: ignore[union-attr]
            file_name=path.name,
            about=about_m.group(1).strip(),  # type: ignore[union-attr]
            primary_metric_text=pm_m.group(1).strip(),  # type: ignore[union-attr]
            qualifying_outcome_text=qo_m.group(1).strip(),  # type: ignore[union-attr]
            total_budget_text=tb_m.group(1).strip(),  # type: ignore[union-attr]
            testing_allowance_text=ta_m.group(1).strip(),  # type: ignore[union-attr]
            decision_deadline_text=dd_m.group(1).strip(),  # type: ignore[union-attr]
            raw_text=text,
        )

    return briefs


def split_media_paths(media_path: str | None) -> list[str]:
    """Split newline-delimited carousel media paths into clean relative paths."""
    if not media_path:
        return []
    return [line.strip() for line in media_path.splitlines() if line.strip()]


def compile_and_verify_dataset(
    dataset_dir: Path,
    requests: list[MarketingRequest] | None = None,
    verify_media_files: bool = True,
) -> dict[str, CampaignBrief]:
    """Startup compiler: verify all SQLite schemas, campaign briefs, and media path resolution."""
    briefs = compile_campaign_briefs(dataset_dir / "campaign_briefs")

    # 1. Verify all 8 SQLite DBs & required columns
    for db_name, (table_name, req_cols) in REQUIRED_SQLITE_COLUMNS.items():
        db_path = dataset_dir / db_name
        if not db_path.is_file():
            raise FileNotFoundError(f"Required SQLite database missing: {db_path}")
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            cur = conn.execute(f'PRAGMA table_info("{table_name}")')
            cols = {row[1] for row in cur.fetchall()}
            if not cols:
                raise ValueError(f"Required table {table_name!r} missing in {db_name}")
            missing_cols = req_cols - cols
            if missing_cols:
                raise ValueError(f"Table {db_name}:{table_name} missing columns: {sorted(missing_cols)}")
        finally:
            conn.close()

    # 2. Verify all request campaign_ids resolve to compiled briefs
    if requests is not None:
        missing_briefs = sorted({r.campaign_id for r in requests if r.campaign_id not in briefs})
        if missing_briefs:
            raise ValueError(f"Requests reference campaign_ids with no campaign brief: {missing_briefs}")

    # 3. Verify all media paths in ads.sqlite resolve after splitting \n carousels
    if verify_media_files:
        conn = sqlite3.connect(f"file:{dataset_dir / 'ads.sqlite'}?mode=ro", uri=True)
        try:
            rows = conn.execute("SELECT ad_id, media_path FROM ads").fetchall()
        finally:
            conn.close()
        missing_media: list[tuple[str, str]] = []
        for ad_id, raw_mp in rows:
            for rel_path in split_media_paths(raw_mp):
                full_path = dataset_dir / rel_path
                if not full_path.is_file():
                    missing_media.append((ad_id, rel_path))
        if missing_media:
            raise FileNotFoundError(
                f"ads.sqlite references {len(missing_media)} missing media asset(s); first 5: {missing_media[:5]}"
            )

    return briefs
