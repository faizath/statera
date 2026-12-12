"""Cutoff-enforcing SQLite data layer (NOW = request.as_of enforced inside every SQL query)."""

from __future__ import annotations

import re
import sqlite3
import threading
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .policy_compiler import split_media_paths
from .schemas import CampaignBrief, MarketingRequest


DB_NAMES = (
    "ads",
    "case_scopes",
    "delivery_report",
    "outcome_reports",
    "secondary_reports",
    "ad_limits",
    "ab_tests",
    "video_segment_metrics",
)


@dataclass
class AdRecord:
    ad_id: str
    campaign_id: str
    ad_copy: str
    cta: str
    media_paths: list[str]
    ad_source: str  # 'campaign' | 'peer'
    brand: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "ad_id": self.ad_id,
            "campaign_id": self.campaign_id,
            "ad_copy": self.ad_copy,
            "cta": self.cta,
            "media_paths": self.media_paths,
            "ad_source": self.ad_source,
            "brand": self.brand,
        }


@dataclass
class CaseDossier:
    """Point-in-time admissible (<= as_of) evidence bundle for a single marketing request."""

    request: MarketingRequest
    brief: CampaignBrief
    eligible_scopes: list[dict[str, Any]]
    ineligible_scopes: list[dict[str, Any]]
    deliveries: list[dict[str, Any]]  # Only delivery_date <= as_of
    ads: dict[str, AdRecord]  # Campaign + relevant peer ads
    latest_outcomes: dict[tuple[str, str], dict[str, Any]]  # (delivery_id, event) -> latest <= as_of
    all_admissible_outcomes: list[dict[str, Any]]
    superseded_outcome_ids: dict[tuple[str, str], list[str]]
    latest_secondary: dict[tuple[str, str], dict[str, Any]]  # (delivery_id, metric) -> latest <= as_of
    all_admissible_secondary: list[dict[str, Any]]
    superseded_secondary_ids: dict[tuple[str, str], list[str]]
    active_ad_limits: list[dict[str, Any]]  # reported_on <= as_of AND effective_on <= decision_deadline
    future_ad_limits: list[dict[str, Any]]  # reported_on <= as_of AND effective_on > decision_deadline
    governing_ad_limits: dict[tuple[str, str], dict[str, Any]]  # (scope_id, ad_id) -> active governing limit
    ab_tests: dict[str, list[dict[str, Any]]]  # comparison_id -> admissible arm-delivery rows
    video_segments: dict[str, list[dict[str, Any]]]  # delivery_id -> admissible segments ordered by start_ms
    peer_references: list[dict[str, Any]] = field(default_factory=list)
    filtered_post_cutoff_counts: dict[str, int] = field(default_factory=dict)
    admissible_source_ids: dict[str, dict[str, Any]] = field(default_factory=dict)

    def scope_by_id(self, scope_id: str) -> dict[str, Any] | None:
        for sc in self.eligible_scopes + self.ineligible_scopes:
            if sc["scope_id"] == scope_id:
                return sc
        return None


class DatasetStore:
    """Thread-safe read-only SQLite store enforcing temporal cutoffs inside SQL boundaries."""

    def __init__(self, dataset_dir: Path, briefs: dict[str, CampaignBrief]) -> None:
        self.dataset_dir = dataset_dir.resolve()
        self.briefs = briefs
        self._local = threading.local()

    def _conn(self, name: str) -> sqlite3.Connection:
        conns: dict[str, sqlite3.Connection] = getattr(self._local, "conns", None)
        if conns is None:
            conns = {}
            self._local.conns = conns
        if name not in conns:
            db_path = self.dataset_dir / f"{name}.sqlite"
            c = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
            c.row_factory = sqlite3.Row
            conns[name] = c
        return conns[name]

    def close_thread_connections(self) -> None:
        conns: dict[str, sqlite3.Connection] = getattr(self._local, "conns", {})
        for c in conns.values():
            c.close()
        self._local.conns = {}

    def get_ad(self, ad_id: str) -> AdRecord | None:
        row = self._conn("ads").execute("SELECT * FROM ads WHERE ad_id = ?", (ad_id,)).fetchone()
        if not row:
            return None
        return AdRecord(
            ad_id=row["ad_id"],
            campaign_id=row["campaign_id"],
            ad_copy=row["ad_copy"] or "",
            cta=row["cta"] or "",
            media_paths=split_media_paths(row["media_path"]),
            ad_source=row["ad_source"],
            brand=row["brand"],
        )

    def get_campaign_ads(self, campaign_id: str) -> list[AdRecord]:
        rows = self._conn("ads").execute(
            "SELECT * FROM ads WHERE campaign_id = ? ORDER BY ad_id", (campaign_id,)
        ).fetchall()
        return [
            AdRecord(
                ad_id=r["ad_id"],
                campaign_id=r["campaign_id"],
                ad_copy=r["ad_copy"] or "",
                cta=r["cta"] or "",
                media_paths=split_media_paths(r["media_path"]),
                ad_source=r["ad_source"],
                brand=r["brand"],
            )
            for r in rows
        ]

    def _is_next_cycle_unapproved(self, reason: str) -> bool:
        low = (reason or "").lower()
        return (
            "not approved for the current booking" in low
            or "next-cycle" in low
            or "next cycle" in low
        )

    def build_case_dossier(self, req: MarketingRequest) -> CaseDossier:
        """Assemble strictly <= as_of evidence dossier for a single case_id."""
        as_of = req.as_of
        deadline = req.decision_deadline
        brief = self.briefs[req.campaign_id]

        # 1. Scopes for this case_id
        scope_rows = [
            dict(r)
            for r in self._conn("case_scopes")
            .execute("SELECT * FROM case_scopes WHERE case_id = ? ORDER BY scope_id", (req.campaign_id if False else req.case_id,))
            .fetchall()
        ]
        eligible_scopes = [s for s in scope_rows if s["eligible"] == 1]
        ineligible_scopes = [s for s in scope_rows if s["eligible"] != 1]
        scope_ids = [s["scope_id"] for s in scope_rows]

        # 2. Ads for this campaign (both campaign & peer ads linked to campaign_id)
        ads_map: dict[str, AdRecord] = {a.ad_id: a for a in self.get_campaign_ads(req.campaign_id)}

        # 3. Deliveries for these scopes strictly <= as_of
        deliveries: list[dict[str, Any]] = []
        filtered_counts = {"deliveries": 0, "outcome_reports": 0, "secondary_reports": 0, "ad_limits": 0, "ab_tests": 0, "video_segments": 0}
        if scope_ids:
            placeholders = ",".join("?" for _ in scope_ids)
            total_del = self._conn("delivery_report").execute(
                f"SELECT COUNT(*) FROM delivery_report WHERE scope_id IN ({placeholders})", scope_ids
            ).fetchone()[0]
            deliveries = [
                dict(r)
                for r in self._conn("delivery_report")
                .execute(
                    f"SELECT * FROM delivery_report WHERE scope_id IN ({placeholders}) AND delivery_date <= ? ORDER BY delivery_id",
                    [*scope_ids, as_of],
                )
                .fetchall()
            ]
            filtered_counts["deliveries"] = total_del - len(deliveries)

        # Ensure every delivered ad_id is present in ads_map
        for d in deliveries:
            if d["ad_id"] not in ads_map:
                ad_rec = self.get_ad(d["ad_id"])
                if ad_rec:
                    ads_map[ad_rec.ad_id] = ad_rec

        delivery_ids = [d["delivery_id"] for d in deliveries]

        # 4. Outcome reports strictly <= as_of + latest-snapshot superseding
        all_admissible_outcomes: list[dict[str, Any]] = []
        latest_outcomes: dict[tuple[str, str], dict[str, Any]] = {}
        superseded_outcome_ids: dict[tuple[str, str], list[str]] = defaultdict(list)
        if delivery_ids:
            ph = ",".join("?" for _ in delivery_ids)
            total_o = self._conn("outcome_reports").execute(
                f"SELECT COUNT(*) FROM outcome_reports WHERE delivery_id IN ({ph})", delivery_ids
            ).fetchone()[0]
            all_admissible_outcomes = [
                dict(r)
                for r in self._conn("outcome_reports")
                .execute(
                    f"SELECT * FROM outcome_reports WHERE delivery_id IN ({ph}) AND reported_on <= ? "
                    f"ORDER BY reported_on ASC, report_id ASC",
                    [*delivery_ids, as_of],
                )
                .fetchall()
            ]
            filtered_counts["outcome_reports"] = total_o - len(all_admissible_outcomes)
            by_key_o: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
            for row in all_admissible_outcomes:
                by_key_o[(row["delivery_id"], row["event"])].append(row)
            for key, snaps in by_key_o.items():
                latest_outcomes[key] = snaps[-1]
                if len(snaps) > 1:
                    superseded_outcome_ids[key] = [s["report_id"] for s in snaps[:-1]]

        # 5. Secondary reports strictly <= as_of + latest-snapshot superseding
        all_admissible_secondary: list[dict[str, Any]] = []
        latest_secondary: dict[tuple[str, str], dict[str, Any]] = {}
        superseded_secondary_ids: dict[tuple[str, str], list[str]] = defaultdict(list)
        if delivery_ids:
            ph = ",".join("?" for _ in delivery_ids)
            total_s = self._conn("secondary_reports").execute(
                f"SELECT COUNT(*) FROM secondary_reports WHERE delivery_id IN ({ph})", delivery_ids
            ).fetchone()[0]
            all_admissible_secondary = [
                dict(r)
                for r in self._conn("secondary_reports")
                .execute(
                    f"SELECT * FROM secondary_reports WHERE delivery_id IN ({ph}) AND reported_on <= ? "
                    f"ORDER BY reported_on ASC, report_id ASC",
                    [*delivery_ids, as_of],
                )
                .fetchall()
            ]
            filtered_counts["secondary_reports"] = total_s - len(all_admissible_secondary)
            by_key_s: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
            for row in all_admissible_secondary:
                by_key_s[(row["delivery_id"], row["metric"])].append(row)
            for key, snaps in by_key_s.items():
                latest_secondary[key] = snaps[-1]
                if len(snaps) > 1:
                    superseded_secondary_ids[key] = [s["report_id"] for s in snaps[:-1]]

        # 6. Ad limits strictly reported_on <= as_of, partitioned by effective_on <= decision_deadline
        active_ad_limits: list[dict[str, Any]] = []
        future_ad_limits: list[dict[str, Any]] = []
        governing_ad_limits: dict[tuple[str, str], dict[str, Any]] = {}
        if scope_ids:
            ph = ",".join("?" for _ in scope_ids)
            total_l = self._conn("ad_limits").execute(
                f"SELECT COUNT(*) FROM ad_limits WHERE scope_id IN ({ph})", scope_ids
            ).fetchone()[0]
            admissible_limits = [
                dict(r)
                for r in self._conn("ad_limits")
                .execute(
                    f"SELECT * FROM ad_limits WHERE scope_id IN ({ph}) AND reported_on <= ? "
                    f"ORDER BY reported_on ASC, effective_on ASC, limit_id ASC",
                    [*scope_ids, as_of],
                )
                .fetchall()
            ]
            filtered_counts["ad_limits"] = total_l - len(admissible_limits)
            for lim in admissible_limits:
                if lim["effective_on"] <= deadline and not self._is_next_cycle_unapproved(lim["reason"]):
                    active_ad_limits.append(lim)
                    # Latest active reported_on <= as_of governs the spend cap for (scope_id, ad_id)
                    governing_ad_limits[(lim["scope_id"], lim["ad_id"])] = lim
                else:
                    future_ad_limits.append(lim)

        # 7. A/B tests strictly reported_on <= as_of
        ab_tests: dict[str, list[dict[str, Any]]] = defaultdict(list)
        if delivery_ids:
            ph = ",".join("?" for _ in delivery_ids)
            total_ab = self._conn("ab_tests").execute(
                f"SELECT COUNT(*) FROM ab_tests WHERE delivery_id IN ({ph})", delivery_ids
            ).fetchone()[0]
            ab_rows = [
                dict(r)
                for r in self._conn("ab_tests")
                .execute(
                    f"SELECT * FROM ab_tests WHERE delivery_id IN ({ph}) AND reported_on <= ? "
                    f"ORDER BY comparison_id ASC, arm_id ASC, delivery_id ASC",
                    [*delivery_ids, as_of],
                )
                .fetchall()
            ]
            filtered_counts["ab_tests"] = total_ab - len(ab_rows)
            for row in ab_rows:
                ab_tests[row["comparison_id"]].append(row)

        # 8. Video segment metrics strictly reported_on <= as_of
        video_segments: dict[str, list[dict[str, Any]]] = defaultdict(list)
        if delivery_ids:
            ph = ",".join("?" for _ in delivery_ids)
            total_vs = self._conn("video_segment_metrics").execute(
                f"SELECT COUNT(*) FROM video_segment_metrics WHERE delivery_id IN ({ph})", delivery_ids
            ).fetchone()[0]
            vs_rows = [
                dict(r)
                for r in self._conn("video_segment_metrics")
                .execute(
                    f"SELECT * FROM video_segment_metrics WHERE delivery_id IN ({ph}) AND reported_on <= ? "
                    f"ORDER BY delivery_id ASC, segment_start_ms ASC",
                    [*delivery_ids, as_of],
                )
                .fetchall()
            ]
            filtered_counts["video_segments"] = total_vs - len(vs_rows)
            for row in vs_rows:
                video_segments[row["delivery_id"]].append(row)

        # 9. Detect explicit peer/reference delivery_ids mentioned in question
        explicit_deliv_ids = sorted(set(re.findall(r"\bdelivery_\d+\b", req.question)) - set(delivery_ids))
        peer_refs: list[dict[str, Any]] = []
        for pdid in explicit_deliv_ids:
            peer_bundle = self.get_peer_delivery_bundle(pdid, as_of)
            if peer_bundle is not None:
                peer_refs.append(peer_bundle)
                if peer_bundle["ad"] and peer_bundle["ad"]["ad_id"] not in ads_map:
                    ad_rec = self.get_ad(peer_bundle["ad"]["ad_id"])
                    if ad_rec:
                        ads_map[ad_rec.ad_id] = ad_rec

        # 10. Build admissible source_id registry for deterministic verification
        admissible_ids: dict[str, dict[str, Any]] = {
            req.case_id: {"type": "case", "date": as_of},
            req.campaign_id: {"type": "campaign", "date": as_of},
        }
        for s in scope_rows:
            admissible_ids[s["scope_id"]] = {"type": "scope", "date": as_of, "eligible": s["eligible"]}
        for a in ads_map.values():
            admissible_ids[a.ad_id] = {"type": "ad", "date": as_of, "ad_source": a.ad_source}
        for d in deliveries:
            admissible_ids[d["delivery_id"]] = {"type": "delivery", "date": d["delivery_date"]}
        for o in all_admissible_outcomes:
            admissible_ids[o["report_id"]] = {"type": "outcome_report", "date": o["reported_on"]}
        for s in all_admissible_secondary:
            admissible_ids[s["report_id"]] = {"type": "secondary_report", "date": s["reported_on"]}
        for lim in active_ad_limits + future_ad_limits:
            admissible_ids[lim["limit_id"]] = {"type": "ad_limit", "date": lim["reported_on"], "effective_on": lim["effective_on"]}
        for cid_ab, rows_ab in ab_tests.items():
            max_ab_date = max(r["reported_on"] for r in rows_ab)
            admissible_ids[cid_ab] = {"type": "ab_test", "date": max_ab_date}
        for segs in video_segments.values():
            for seg in segs:
                admissible_ids[seg["segment_report_id"]] = {"type": "video_segment", "date": seg["reported_on"]}
        for pref in peer_refs:
            admissible_ids[pref["delivery"]["delivery_id"]] = {"type": "peer_delivery", "date": pref["delivery"]["delivery_date"]}
            if pref["scope"]:
                admissible_ids[pref["scope"]["scope_id"]] = {"type": "peer_scope", "date": as_of}
            if pref["ad"]:
                admissible_ids[pref["ad"]["ad_id"]] = {"type": "peer_ad", "date": as_of}
            for o in pref["outcomes"]:
                admissible_ids[o["report_id"]] = {"type": "peer_outcome_report", "date": o["reported_on"]}
            for s in pref["secondary"]:
                admissible_ids[s["report_id"]] = {"type": "peer_secondary_report", "date": s["reported_on"]}

        return CaseDossier(
            request=req,
            brief=brief,
            eligible_scopes=eligible_scopes,
            ineligible_scopes=ineligible_scopes,
            deliveries=deliveries,
            ads=ads_map,
            latest_outcomes=latest_outcomes,
            all_admissible_outcomes=all_admissible_outcomes,
            superseded_outcome_ids=dict(superseded_outcome_ids),
            latest_secondary=latest_secondary,
            all_admissible_secondary=all_admissible_secondary,
            superseded_secondary_ids=dict(superseded_secondary_ids),
            active_ad_limits=active_ad_limits,
            future_ad_limits=future_ad_limits,
            governing_ad_limits=governing_ad_limits,
            ab_tests=dict(ab_tests),
            video_segments=dict(video_segments),
            peer_references=peer_refs,
            filtered_post_cutoff_counts=filtered_counts,
            admissible_source_ids=admissible_ids,
        )

    def get_peer_delivery_bundle(self, delivery_id: str, as_of: str) -> dict[str, Any] | None:
        """Fetch an admissible (<= as_of) peer or reference delivery bundle by delivery_id."""
        d_row = self._conn("delivery_report").execute(
            "SELECT * FROM delivery_report WHERE delivery_id = ? AND delivery_date <= ?",
            (delivery_id, as_of),
        ).fetchone()
        if not d_row:
            return None
        d = dict(d_row)
        sc_row = self._conn("case_scopes").execute(
            "SELECT * FROM case_scopes WHERE scope_id = ?", (d["scope_id"],)
        ).fetchone()
        ad_rec = self.get_ad(d["ad_id"])
        outcomes = [
            dict(r)
            for r in self._conn("outcome_reports")
            .execute(
                "SELECT * FROM outcome_reports WHERE delivery_id = ? AND reported_on <= ? ORDER BY reported_on ASC, report_id ASC",
                (delivery_id, as_of),
            )
            .fetchall()
        ]
        secondary = [
            dict(r)
            for r in self._conn("secondary_reports")
            .execute(
                "SELECT * FROM secondary_reports WHERE delivery_id = ? AND reported_on <= ? ORDER BY reported_on ASC, report_id ASC",
                (delivery_id, as_of),
            )
            .fetchall()
        ]
        segments = [
            dict(r)
            for r in self._conn("video_segment_metrics")
            .execute(
                "SELECT * FROM video_segment_metrics WHERE delivery_id = ? AND reported_on <= ? ORDER BY segment_start_ms ASC",
                (delivery_id, as_of),
            )
            .fetchall()
        ]
        return {
            "delivery": d,
            "scope": dict(sc_row) if sc_row else None,
            "ad": ad_rec.to_dict() if ad_rec else None,
            "outcomes": outcomes,
            "secondary": secondary,
            "video_segments": segments,
        }

    def find_peer_bundles_for_campaign(self, campaign_id: str, as_of: str, brand_hint: str | None = None) -> list[dict[str, Any]]:
        """Find all admissible peer ads (ad_source='peer') linked to a campaign_id or matching a brand."""
        peer_ads = [a for a in self.get_campaign_ads(campaign_id) if a.ad_source == "peer"]
        if brand_hint:
            bh = brand_hint.strip().lower()
            extra = self._conn("ads").execute(
                "SELECT * FROM ads WHERE ad_source = 'peer' AND lower(brand) LIKE ?", (f"%{bh}%",)
            ).fetchall()
            seen = {a.ad_id for a in peer_ads}
            for r in extra:
                if r["ad_id"] not in seen:
                    peer_ads.append(
                        AdRecord(
                            ad_id=r["ad_id"],
                            campaign_id=r["campaign_id"],
                            ad_copy=r["ad_copy"] or "",
                            cta=r["cta"] or "",
                            media_paths=split_media_paths(r["media_path"]),
                            ad_source=r["ad_source"],
                            brand=r["brand"],
                        )
                    )
                    seen.add(r["ad_id"])

        bundles: list[dict[str, Any]] = []
        for pa in peer_ads:
            d_rows = self._conn("delivery_report").execute(
                "SELECT delivery_id FROM delivery_report WHERE ad_id = ? AND delivery_date <= ? ORDER BY delivery_id",
                (pa.ad_id, as_of),
            ).fetchall()
            if not d_rows:
                bundles.append({"delivery": None, "scope": None, "ad": pa.to_dict(), "outcomes": [], "secondary": [], "video_segments": []})
            else:
                for dr in d_rows:
                    b = self.get_peer_delivery_bundle(dr["delivery_id"], as_of)
                    if b:
                        bundles.append(b)
        return bundles

    def lookup_source_record_date(self, source_id: str) -> tuple[str | None, str | None]:
        """Global lookup for strict validator: returns (record_type, temporal_date_or_None)."""
        if source_id.startswith("outcome-report_"):
            r = self._conn("outcome_reports").execute("SELECT reported_on FROM outcome_reports WHERE report_id = ?", (source_id,)).fetchone()
            return ("outcome_report", r["reported_on"]) if r else (None, None)
        if source_id.startswith("secondary-report_"):
            r = self._conn("secondary_reports").execute("SELECT reported_on FROM secondary_reports WHERE report_id = ?", (source_id,)).fetchone()
            return ("secondary_report", r["reported_on"]) if r else (None, None)
        if source_id.startswith("ad-limit_"):
            r = self._conn("ad_limits").execute("SELECT reported_on FROM ad_limits WHERE limit_id = ?", (source_id,)).fetchone()
            return ("ad_limit", r["reported_on"]) if r else (None, None)
        if source_id.startswith("delivery_"):
            r = self._conn("delivery_report").execute("SELECT delivery_date FROM delivery_report WHERE delivery_id = ?", (source_id,)).fetchone()
            return ("delivery", r["delivery_date"]) if r else (None, None)
        if source_id.startswith("ab-test_"):
            r = self._conn("ab_tests").execute("SELECT MAX(reported_on) AS d FROM ab_tests WHERE comparison_id = ?", (source_id,)).fetchone()
            return ("ab_test", r["d"]) if (r and r["d"]) else (None, None)
        if source_id.startswith("video-segment_"):
            r = self._conn("video_segment_metrics").execute("SELECT reported_on FROM video_segment_metrics WHERE segment_report_id = ?", (source_id,)).fetchone()
            return ("video_segment", r["reported_on"]) if r else (None, None)
        if source_id.startswith("scope_"):
            r = self._conn("case_scopes").execute("SELECT scope_id FROM case_scopes WHERE scope_id = ?", (source_id,)).fetchone()
            return ("scope", None) if r else (None, None)
        if source_id.startswith("ad_"):
            r = self._conn("ads").execute("SELECT ad_id FROM ads WHERE ad_id = ?", (source_id,)).fetchone()
            return ("ad", None) if r else (None, None)
        if source_id.startswith("campaign_"):
            return ("campaign", None) if source_id in self.briefs else (None, None)
        if source_id.startswith("case_"):
            return ("case", None)
        return (None, None)
