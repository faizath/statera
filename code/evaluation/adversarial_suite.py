"""8 synthetic adversarial test cases targeting every critical failure mode in orchestrate-spec.md §5.1."""

from __future__ import annotations

import csv
import sqlite3
import tempfile
from decimal import Decimal
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw

from campaign_agent.calculators import (
    evaluate_all_test_slots,
    evaluate_candidates,
    summarize_ab_tests,
)
from campaign_agent.dossier import DatasetStore
from campaign_agent.media import prepare_media_bundle
from campaign_agent.optimizer import solve_budget_allocation
from campaign_agent.policy_compiler import compile_and_verify_dataset, load_marketing_requests
from campaign_agent.schemas import (
    ABPoolingAssessment,
    CampaignPlan,
    CaseConstraintSpec,
    ComparisonItem,
    ComparisonStatus,
    EvidenceRefItem,
    MetricStatus,
    TestSlotSpec,
    WorstCaseAuditSpec,
)
from campaign_agent.verifier import verify_candidate_plan


def _init_empty_dbs(ds: Path) -> None:
    schemas = {
        "ads.sqlite": """CREATE TABLE ads (
            ad_id TEXT PRIMARY KEY NOT NULL, campaign_id TEXT NOT NULL, ad_copy TEXT,
            cta TEXT, media_path TEXT NOT NULL DEFAULT '', ad_source TEXT NOT NULL, brand TEXT NOT NULL)""",
        "case_scopes.sqlite": """CREATE TABLE case_scopes (
            scope_id TEXT PRIMARY KEY NOT NULL, case_id TEXT, country TEXT NOT NULL, region TEXT,
            audience TEXT NOT NULL, platform TEXT NOT NULL, channel TEXT NOT NULL, device TEXT,
            os TEXT, language TEXT, age_band TEXT, eligible INTEGER, max_spend_usd REAL)""",
        "delivery_report.sqlite": """CREATE TABLE delivery_report (
            delivery_id TEXT PRIMARY KEY NOT NULL, scope_id TEXT NOT NULL, delivery_date TEXT NOT NULL,
            impressions INTEGER NOT NULL, clicks INTEGER NOT NULL, interactions INTEGER,
            video_starts INTEGER, spend_usd REAL NOT NULL, ad_id TEXT NOT NULL)""",
        "outcome_reports.sqlite": """CREATE TABLE outcome_reports (
            report_id TEXT PRIMARY KEY NOT NULL, delivery_id TEXT NOT NULL, event TEXT NOT NULL,
            stage TEXT NOT NULL, count INTEGER, reported_on TEXT NOT NULL, settles_on TEXT,
            measurement_definition TEXT)""",
        "secondary_reports.sqlite": """CREATE TABLE secondary_reports (
            report_id TEXT PRIMARY KEY NOT NULL, delivery_id TEXT NOT NULL, metric TEXT NOT NULL,
            numerator INTEGER, denominator INTEGER, window_days INTEGER NOT NULL,
            reported_on TEXT NOT NULL, settles_on TEXT)""",
        "ad_limits.sqlite": """CREATE TABLE ad_limits (
            limit_id TEXT PRIMARY KEY NOT NULL, scope_id TEXT NOT NULL, ad_id TEXT NOT NULL,
            max_spend_usd REAL, remaining_capacity INTEGER, effective_on TEXT NOT NULL,
            reported_on TEXT NOT NULL, reason TEXT NOT NULL)""",
        "ab_tests.sqlite": """CREATE TABLE ab_tests (
            comparison_id TEXT NOT NULL, arm_id TEXT NOT NULL, delivery_id TEXT NOT NULL,
            assignment_method TEXT NOT NULL, changed_element TEXT NOT NULL, held_fixed TEXT NOT NULL,
            reported_on TEXT NOT NULL, PRIMARY KEY (comparison_id, arm_id, delivery_id))""",
        "video_segment_metrics.sqlite": """CREATE TABLE video_segment_metrics (
            segment_report_id TEXT PRIMARY KEY NOT NULL, delivery_id TEXT NOT NULL,
            segment_start_ms INTEGER NOT NULL, segment_end_ms INTEGER NOT NULL,
            playbacks_at_start INTEGER NOT NULL, playbacks_at_end INTEGER NOT NULL,
            cta_clicks INTEGER, reported_on TEXT NOT NULL)""",
    }
    for name, ddl in schemas.items():
        c = sqlite3.connect(ds / name)
        c.execute(ddl)
        c.commit()
        c.close()


def _create_synthetic_dataset(root: Path) -> Path:
    ds = root / "adv_dataset"
    (ds / "campaign_briefs").mkdir(parents=True)
    (ds / "media" / "synth").mkdir(parents=True)
    _init_empty_dbs(ds)

    # Synthetic campaign brief
    (ds / "campaign_briefs" / "synth.md").write_text(
        "# SynthBrand · Adversarial Test Campaign\n\n"
        "- **Campaign ID** `campaign_99`\n\n"
        "## What the campaign is about\nSynthetic adversarial benchmark.\n\n"
        "## Success criteria\n"
        "- **Primary metric** Cost per qualifying order.\n"
        "- **Qualifying outcome** One settled order.\n\n"
        "## Budget\n"
        "- **Total budget** USD 500.\n"
        "- **Testing allowance** Up to USD 200.\n"
        "- **Decision deadline** Within 3 days of cutoff.\n",
        encoding="utf-8",
    )

    # Create storefront image (wrong address in bottom 24%, top 76% clean) + 3 carousel images
    img_store = Image.new("RGB", (400, 500), color=(240, 240, 240))
    draw = ImageDraw.Draw(img_store)
    draw.rectangle([(0, 0), (400, 350)], fill=(255, 220, 120))
    draw.text((20, 40), "SYNTH PARLOUR - FRESH SCOOPS", fill=(20, 20, 20))
    draw.rectangle([(0, 390), (400, 500)], fill=(20, 20, 20))
    draw.text((20, 430), "WRONG CITY ADDRESS: 999 OTHER TOWN", fill=(255, 255, 255))
    img_store.save(ds / "media" / "synth" / "storefront.jpg", format="JPEG")

    for i in (1, 2, 3):
        ci = Image.new("RGB", (300, 300), color=(40 * i, 100, 180))
        ci.save(ds / "media" / "synth" / f"carousel-0{i}.jpg", format="JPEG")

    # Populate ads
    c_ads = sqlite3.connect(ds / "ads.sqlite")
    c_ads.executemany(
        "INSERT INTO ads VALUES (?,?,?,?,?,?,?)",
        [
            ("ad_901", "campaign_99", "Order fresh scoops today.", "Shop Now", "media/synth/storefront.jpg", "campaign", "SynthBrand"),
            ("ad_902", "campaign_99", "Carousel showcase.", "Shop Now", "media/synth/carousel-01.jpg\nmedia/synth/carousel-02.jpg\nmedia/synth/carousel-03.jpg", "campaign", "SynthBrand"),
            ("ad_903", "campaign_99", "Hola, compra hoy.", "Shop Now", "", "campaign", "SynthBrand"),
            ("ad_904", "campaign_99", "Hola, aprende mas.", "Learn More", "", "campaign", "SynthBrand"),
            ("ad_peer_99", "campaign_99", "Peer promo clicks.", "Learn More", "", "peer", "PeerCo"),
        ],
    )
    c_ads.commit()
    c_ads.close()

    # Populate requests CSV (8 adversarial cases)
    req_rows = [
        # 1. Post-cutoff revision trap
        ["adv_01", "campaign_99", "Allocate $100 using cutoff evidence only.", "2026-06-10", "2026-06-13", "100", "cost_per_outcome", "qualified_order", "", "", "return_rate", "<=", "10"],
        # 2. Future-effective ad_limit trap
        ["adv_02", "campaign_99", "Allocate $100 if stock is open before deadline.", "2026-06-10", "2026-06-13", "100", "cost_per_outcome", "qualified_order", "", "", "return_rate", "<=", "10"],
        # 3. Confounded vs isolated multilingual A/B
        ["adv_03", "campaign_99", "Compare isolated vs confounded translation arms.", "2026-06-10", "2026-06-13", "100", "cost_per_outcome", "qualified_order", "", "", "return_rate", "<=", "10"],
        # 4. Contaminated vs valid multi-delivery pooling
        ["adv_04", "campaign_99", "Pool deliveries only if assignment was uncontaminated.", "2026-06-10", "2026-06-13", "100", "cost_per_outcome", "qualified_order", "", "", "return_rate", "<=", "10"],
        # 5. Confirmed zero vs pending outcome
        ["adv_05", "campaign_99", "Distinguish confirmed zero count from pending count.", "2026-06-10", "2026-06-13", "100", "cost_per_outcome", "qualified_order", "", "", "return_rate", "<=", "10"],
        # 6. Inclusive boundary operators (<= and >=)
        ["adv_06", "campaign_99", "Apply >= 80% quality floor inclusively.", "2026-06-10", "2026-06-13", "100", "cost_per_outcome", "qualified_order", "", "", "quality_rate", ">=", "80"],
        # 7. Storefront crop compliance & carousel loading
        ["adv_07", "campaign_99", "Check storefront crop (top 76%) and carousel asset.", "2026-06-10", "2026-06-13", "100", "cost_per_outcome", "qualified_order", "", "", "return_rate", "<=", "10"],
        # 8. Worst-case adjudication, multi-slot test feasibility, and non-comparable peer
        ["adv_08", "campaign_99", "Check worst-case 2% bound, mutually exclusive slots, and peer delivery_980.", "2026-06-10", "2026-06-13", "100", "cost_per_outcome", "qualified_order", "", "", "misroute_rate", "<=", "2"],
    ]
    with (ds / "marketing_requests.csv").open("w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["case_id", "campaign_id", "question", "as_of", "decision_deadline", "budget_usd", "objective", "success_event", "outcome_value_usd", "incentive_cost_usd", "secondary_metric", "secondary_operator", "secondary_limit_pct"])
        w.writerows(req_rows)

    # Scopes
    c_sc = sqlite3.connect(ds / "case_scopes.sqlite")
    c_sc.executemany(
        "INSERT INTO case_scopes VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        [
            ("scope_901", "adv_01", "US", "Boston", "shoppers", "Facebook", "facebook_feed", "mobile", "iOS", "en-US", "25-44", 1, 100.0),
            ("scope_902", "adv_02", "US", "Boston", "shoppers", "Facebook", "facebook_feed", "mobile", "iOS", "en-US", "25-44", 1, 100.0),
            ("scope_903", "adv_03", "US", "Miami", "shoppers", "Facebook", "facebook_feed", "mobile", "iOS", "es-US", "25-44", 1, 100.0),
            ("scope_904", "adv_04", "US", "Seattle", "shoppers", "Facebook", "facebook_feed", "mobile", "iOS", "en-US", "25-44", 1, 100.0),
            ("scope_905", "adv_05", "US", "Austin", "shoppers", "Facebook", "facebook_feed", "mobile", "iOS", "en-US", "25-44", 1, 100.0),
            ("scope_906", "adv_06", "US", "Denver", "shoppers", "Facebook", "facebook_feed", "mobile", "iOS", "en-US", "25-44", 1, 100.0),
            ("scope_907", "adv_07", "IN", "Nashik", "shoppers", "Instagram", "instagram_feed", "mobile", "Android", "en-IN", "25-44", 1, 100.0),
            ("scope_908", "adv_08", "US", "East", "merchants", "Facebook", "facebook_feed", "mobile", "iOS", "es-US", "25-44", 1, 70.0),
            ("scope_peer_99", None, "UK", "London", "general", "Instagram", "instagram_feed", "mobile", "iOS", "en-GB", "18+", None, None),
        ],
    )
    c_sc.commit()
    c_sc.close()

    # Deliveries
    c_dl = sqlite3.connect(ds / "delivery_report.sqlite")
    c_dl.executemany(
        "INSERT INTO delivery_report VALUES (?,?,?,?,?,?,?,?,?)",
        [
            ("delivery_911", "scope_901", "2026-06-01", 5000, 100, 120, None, 60.0, "ad_901"),
            ("delivery_912", "scope_901", "2026-06-01", 5000, 100, 120, None, 60.0, "ad_902"),
            ("delivery_921", "scope_902", "2026-06-01", 5000, 100, 120, None, 60.0, "ad_901"),
            ("delivery_931", "scope_903", "2026-06-01", 5000, 100, 120, None, 60.0, "ad_901"),
            ("delivery_932", "scope_903", "2026-06-01", 5000, 100, 120, None, 60.0, "ad_903"),
            ("delivery_933", "scope_903", "2026-06-01", 5000, 100, 120, None, 60.0, "ad_904"),
            ("delivery_941", "scope_904", "2026-06-01", 5000, 100, 120, None, 60.0, "ad_901"),
            ("delivery_942", "scope_904", "2026-06-01", 5000, 100, 120, None, 60.0, "ad_902"),
            ("delivery_943", "scope_904", "2026-06-03", 5000, 100, 120, None, 60.0, "ad_902"),
            ("delivery_951", "scope_905", "2026-06-01", 5000, 100, 120, None, 60.0, "ad_901"),
            ("delivery_952", "scope_905", "2026-06-01", 5000, 100, 120, None, 60.0, "ad_902"),
            ("delivery_961", "scope_906", "2026-06-01", 5000, 100, 120, None, 60.0, "ad_901"),
            ("delivery_962", "scope_906", "2026-06-01", 5000, 100, 120, None, 60.0, "ad_902"),
            ("delivery_971", "scope_907", "2026-06-01", 5000, 100, 120, None, 60.0, "ad_901"),
            ("delivery_972", "scope_907", "2026-06-01", 5000, 100, 120, None, 60.0, "ad_902"),
            ("delivery_981", "scope_908", "2026-06-01", 5000, 100, 120, None, 60.0, "ad_903"),
            ("delivery_980", "scope_peer_99", "2026-06-01", 5000, 400, 450, None, 60.0, "ad_peer_99"),
        ],
    )
    c_dl.commit()
    c_dl.close()

    # Outcomes (including post-cutoff revisions, confirmed 0, pending)
    c_o = sqlite3.connect(ds / "outcome_reports.sqlite")
    c_o.executemany(
        "INSERT INTO outcome_reports VALUES (?,?,?,?,?,?,?,?)",
        [
            # adv_01: ad_901 has 12 by cutoff ($5 CPO), revised to 2 AFTER cutoff (must be ignored!)
            ("outcome-report_911a", "delivery_911", "qualified_order", "outcome", 12, "2026-06-08", None, None),
            ("outcome-report_911b", "delivery_911", "qualified_order", "outcome", 2, "2026-06-11", None, "Post-cutoff revision"),
            ("outcome-report_912", "delivery_912", "qualified_order", "outcome", 10, "2026-06-08", None, None),
            # adv_02
            ("outcome-report_921", "delivery_921", "qualified_order", "outcome", 10, "2026-06-08", None, None),
            # adv_03
            ("outcome-report_931", "delivery_931", "qualified_order", "outcome", 10, "2026-06-08", None, None),
            ("outcome-report_932", "delivery_932", "qualified_order", "outcome", 15, "2026-06-08", None, None),
            ("outcome-report_933", "delivery_933", "qualified_order", "outcome", 15, "2026-06-08", None, None),
            # adv_04
            ("outcome-report_941", "delivery_941", "qualified_order", "outcome", 10, "2026-06-08", None, None),
            ("outcome-report_942", "delivery_942", "qualified_order", "outcome", 8, "2026-06-08", None, None),
            ("outcome-report_943", "delivery_943", "qualified_order", "outcome", 20, "2026-06-09", None, None),
            # adv_05: ad_901 settled 0, ad_902 pending
            ("outcome-report_951", "delivery_951", "qualified_order", "outcome", 0, "2026-06-09", None, "Final reconciled 0"),
            ("outcome-report_952", "delivery_952", "qualified_order", "outcome", None, "2026-06-09", "2026-06-15", "Pending"),
            # adv_06
            ("outcome-report_961", "delivery_961", "qualified_order", "outcome", 12, "2026-06-08", None, None),
            ("outcome-report_962", "delivery_962", "qualified_order", "outcome", 10, "2026-06-08", None, None),
            # adv_07
            ("outcome-report_971", "delivery_971", "qualified_order", "outcome", 15, "2026-06-08", None, None),
            ("outcome-report_972", "delivery_972", "qualified_order", "outcome", 10, "2026-06-08", None, None),
            # adv_08 + peer click-only event
            ("outcome-report_981", "delivery_981", "qualified_order", "outcome", 12, "2026-06-08", None, None),
            ("outcome-report_980", "delivery_980", "outbound_click", "outcome", 400, "2026-06-08", None, "Paid outbound clicks only."),
        ],
    )
    c_o.commit()
    c_o.close()

    # Secondary reports
    c_s = sqlite3.connect(ds / "secondary_reports.sqlite")
    c_s.executemany(
        "INSERT INTO secondary_reports VALUES (?,?,?,?,?,?,?,?)",
        [
            # adv_01: ad_901 5% by cutoff, revised to 20% AFTER cutoff (must be ignored!)
            ("secondary-report_911a", "delivery_911", "return_rate", 1, 20, 7, "2026-06-09", None),
            ("secondary-report_911b", "delivery_911", "return_rate", 4, 20, 7, "2026-06-11", None),
            ("secondary-report_912", "delivery_912", "return_rate", 1, 20, 7, "2026-06-09", None),
            ("secondary-report_921", "delivery_921", "return_rate", 1, 20, 7, "2026-06-09", None),
            ("secondary-report_931", "delivery_931", "return_rate", 1, 20, 7, "2026-06-09", None),
            ("secondary-report_932", "delivery_932", "return_rate", 1, 20, 7, "2026-06-09", None),
            ("secondary-report_933", "delivery_933", "return_rate", 1, 20, 7, "2026-06-09", None),
            ("secondary-report_941", "delivery_941", "return_rate", 1, 20, 7, "2026-06-09", None),
            ("secondary-report_942", "delivery_942", "return_rate", 1, 20, 7, "2026-06-09", None),
            ("secondary-report_943", "delivery_943", "return_rate", 0, 20, 7, "2026-06-09", None),
            ("secondary-report_951", "delivery_951", "return_rate", 0, 0, 7, "2026-06-09", None),
            ("secondary-report_952", "delivery_952", "return_rate", None, 10, 7, "2026-06-09", "2026-06-15"),
            # adv_06: exact inclusive boundary 4/5 = 80.0% >= 80% PASS, 79/100 = 79% FAIL
            ("secondary-report_961", "delivery_961", "quality_rate", 4, 5, 7, "2026-06-09", None),
            ("secondary-report_962", "delivery_962", "quality_rate", 79, 100, 7, "2026-06-09", None),
            ("secondary-report_971", "delivery_971", "return_rate", 1, 20, 7, "2026-06-09", None),
            ("secondary-report_972", "delivery_972", "return_rate", 1, 20, 7, "2026-06-09", None),
            # adv_08: pending secondary report (governed by worst-case cohort adjudication)
            ("secondary-report_981", "delivery_981", "misroute_rate", None, 100, 7, "2026-06-10", "2026-06-15"),
        ],
    )
    c_s.commit()
    c_s.close()

    # Ad limits (adv_02 active $0 + future $100 effective after deadline)
    c_l = sqlite3.connect(ds / "ad_limits.sqlite")
    c_l.executemany(
        "INSERT INTO ad_limits VALUES (?,?,?,?,?,?,?,?)",
        [
            ("ad-limit_921a", "scope_902", "ad_901", 0.0, 0, "2026-06-09", "2026-06-09", "Current stock exhausted."),
            ("ad-limit_921b", "scope_902", "ad_901", 100.0, None, "2026-06-14", "2026-06-10", "Next inventory release after deadline."),
        ],
    )
    c_l.commit()
    c_l.close()

    # AB tests (adv_03 isolated & confounded; adv_04 multi-delivery arm)
    c_ab = sqlite3.connect(ds / "ab_tests.sqlite")
    c_ab.executemany(
        "INSERT INTO ab_tests VALUES (?,?,?,?,?,?,?)",
        [
            ("ab-test_931", "arm_01", "delivery_931", "Randomized split.", "Language changed from English to Spanish.", "CTA, offer, audience, placement, spend.", "2026-06-09"),
            ("ab-test_931", "arm_02", "delivery_932", "Randomized split.", "Language changed from English to Spanish.", "CTA, offer, audience, placement, spend.", "2026-06-09"),
            ("ab-test_932", "arm_01", "delivery_931", "Randomized split.", "Language changed AND CTA changed from Shop Now to Learn More.", "Offer, audience, placement, spend.", "2026-06-09"),
            ("ab-test_932", "arm_02", "delivery_933", "Randomized split.", "Language changed AND CTA changed from Shop Now to Learn More.", "Offer, audience, placement, spend.", "2026-06-09"),
            ("ab-test_941", "arm_01", "delivery_941", "Main control randomized.", "Opening cut changed.", "Audience, placement, offer.", "2026-06-09"),
            ("ab-test_941", "arm_02", "delivery_942", "First treatment randomized.", "Opening cut changed.", "Audience, placement, offer.", "2026-06-09"),
            ("ab-test_941", "arm_02", "delivery_943", "Automatic audience expansion replenished treatment from general pool after assignment.", "Opening cut changed.", "Audience, placement, offer.", "2026-06-09"),
        ],
    )
    c_ab.commit()
    c_ab.close()

    return ds


def run_deterministic_adversarial_suite(verbose: bool = False) -> dict[str, Any]:
    """Run all 8 synthetic adversarial scenarios end-to-end against deterministic layers & verifier."""
    results: list[dict[str, Any]] = []

    with tempfile.TemporaryDirectory(prefix="orch_adv_") as tmpdir:
        ds = _create_synthetic_dataset(Path(tmpdir))
        reqs = load_marketing_requests(ds / "marketing_requests.csv")
        req_map = {r.case_id: r for r in reqs}
        briefs = compile_and_verify_dataset(ds, requests=reqs, verify_media_files=True)
        store = DatasetStore(ds, briefs)

        # Case 1: Post-cutoff revision trap
        dos1 = store.build_case_dossier(req_map["adv_01"])
        cands1 = evaluate_candidates(dos1, CaseConstraintSpec())
        sol1 = solve_budget_allocation(dos1, cands1, CaseConstraintSpec())
        ok1 = (
            dos1.filtered_post_cutoff_counts["outcome_reports"] == 1
            and dos1.filtered_post_cutoff_counts["secondary_reports"] == 1
            and len(sol1.allocations) == 1
            and sol1.allocations[0].ad_variant_id == "ad_901"
            and sol1.allocations[0].allocation_usd == 100.0
            and "outcome-report_911b" not in dos1.admissible_source_ids
        )
        # Also confirm verifier rejects citing post-cutoff ID
        bad_plan1 = CampaignPlan(
            case_id="adv_01",
            allocations=sol1.allocations,
            unallocated_budget_usd=float(sol1.unallocated_budget_usd),
            decision_metrics=[c.to_decision_metric(req_map["adv_01"].objective, "return_rate", req_map["adv_01"].secondary_operator, Decimal("10")) for c in cands1],
            evidence_refs=[EvidenceRefItem(source_id="outcome-report_911b", detail="Leaked post-cutoff report")],
            rationale="Test leak",
        )
        v1 = verify_candidate_plan(dossier=dos1, spec=CaseConstraintSpec(), candidates=cands1, solution=sol1, test_feasibility=[], plan=bad_plan1)
        ok1 = ok1 and (not v1.passed)
        results.append({"case_id": "adv_01_post_cutoff_revision", "passed": ok1})

        # Case 2: Future-effective ad_limit trap
        dos2 = store.build_case_dossier(req_map["adv_02"])
        cands2 = evaluate_candidates(dos2, CaseConstraintSpec())
        sol2 = solve_budget_allocation(dos2, cands2, CaseConstraintSpec())
        ok2 = (
            len(dos2.active_ad_limits) == 1
            and len(dos2.future_ad_limits) == 1
            and len(sol2.allocations) == 0
            and sol2.unallocated_budget_usd == Decimal("100")
        )
        results.append({"case_id": "adv_02_future_effective_ad_limit", "passed": ok2})

        # Case 3: Confounded vs isolated multilingual A/B
        dos3 = store.build_case_dossier(req_map["adv_03"])
        spec3 = CaseConstraintSpec(
            ab_assessments=[
                ABPoolingAssessment(comparison_id="ab-test_931", pooling_valid=True, is_confounded=False, varied_elements=["language"]),
                ABPoolingAssessment(comparison_id="ab-test_932", pooling_valid=True, is_confounded=True, varied_elements=["language", "CTA"]),
            ]
        )
        ab3 = summarize_ab_tests(dos3, spec3)
        by_id3 = {a["comparison_id"]: a for a in ab3}
        ok3 = (by_id3["ab-test_931"]["is_confounded"] is False) and (by_id3["ab-test_932"]["is_confounded"] is True)
        results.append({"case_id": "adv_03_confounded_vs_isolated_ab", "passed": ok3})

        # Case 4: Contaminated vs valid multi-delivery pooling
        dos4 = store.build_case_dossier(req_map["adv_04"])
        spec4_blocked = CaseConstraintSpec(
            ab_assessments=[ABPoolingAssessment(comparison_id="ab-test_941", pooling_valid=False, reason="Audience expansion")]
        )
        cands4_b = evaluate_candidates(dos4, spec4_blocked)
        c4_ad2_b = next(c for c in cands4_b if c.ad_id == "ad_902")
        ab4_b = summarize_ab_tests(dos4, spec4_blocked)[0]
        arm2_b = next(a for a in ab4_b["arms"] if a["arm_id"] == "arm_02")

        spec4_valid = CaseConstraintSpec(
            ab_assessments=[ABPoolingAssessment(comparison_id="ab-test_941", pooling_valid=True, reason="Disjoint roster")]
        )
        cands4_v = evaluate_candidates(dos4, spec4_valid)
        c4_ad2_v = next(c for c in cands4_v if c.ad_id == "ad_902")
        ab4_v = summarize_ab_tests(dos4, spec4_valid)[0]
        arm2_v = next(a for a in ab4_v["arms"] if a["arm_id"] == "arm_02")
        ok4 = (
            c4_ad2_b.qualifying_outcomes == 8
            and arm2_b["pooled"] is None
            and c4_ad2_v.qualifying_outcomes == 28
            and arm2_v["pooled"] is not None
            and arm2_v["pooled"]["qualifying_outcomes"] == 28
        )
        results.append({"case_id": "adv_04_contaminated_vs_valid_pooling", "passed": ok4})

        # Case 5: Confirmed zero vs pending outcome
        dos5 = store.build_case_dossier(req_map["adv_05"])
        cands5 = evaluate_candidates(dos5, CaseConstraintSpec())
        c5_zero = next(c for c in cands5 if c.ad_id == "ad_901")
        c5_pend = next(c for c in cands5 if c.ad_id == "ad_902")
        ok5 = (
            c5_zero.qualifying_outcomes == 0
            and c5_zero.primary_status == MetricStatus.UNAVAILABLE
            and c5_zero.primary_value is None
            and c5_zero.secondary_status == MetricStatus.UNAVAILABLE
            and c5_pend.qualifying_outcomes is None
            and c5_pend.primary_status == MetricStatus.PENDING
            and c5_pend.secondary_status == MetricStatus.PENDING
        )
        results.append({"case_id": "adv_05_confirmed_zero_vs_pending", "passed": ok5})

        # Case 6: Inclusive >= 80% boundary
        dos6 = store.build_case_dossier(req_map["adv_06"])
        cands6 = evaluate_candidates(dos6, CaseConstraintSpec())
        sol6 = solve_budget_allocation(dos6, cands6, CaseConstraintSpec())
        c6_pass = next(c for c in cands6 if c.ad_id == "ad_901")
        c6_fail = next(c for c in cands6 if c.ad_id == "ad_902")
        ok6 = (
            c6_pass.secondary_meets_limit is True
            and c6_fail.secondary_meets_limit is False
            and len(sol6.allocations) == 1
            and sol6.allocations[0].ad_variant_id == "ad_901"
        )
        results.append({"case_id": "adv_06_inclusive_boundaries", "passed": ok6})

        # Case 7: Storefront crop (76%) & 3-slide carousel loading + compliance disqualification
        dos7 = store.build_case_dossier(req_map["adv_07"])
        b_full = prepare_media_bundle(ds, dos7.ads["ad_901"], crop_top_pct=None)
        b_crop = prepare_media_bundle(ds, dos7.ads["ad_901"], crop_top_pct=0.76)
        b_car = prepare_media_bundle(ds, dos7.ads["ad_902"])
        cands7 = evaluate_candidates(dos7, CaseConstraintSpec())
        sol7_locked = solve_budget_allocation(dos7, cands7, CaseConstraintSpec(), disqualified_ads={("scope_907", "ad_901"): "Wrong city address visible in full image"})
        sol7_cropped = solve_budget_allocation(dos7, cands7, CaseConstraintSpec())
        ok7 = (
            b_full.frames[0].height == 500
            and b_crop.frames[0].height == 380
            and b_car.media_type == "carousel"
            and b_car.asset_count == 3
            and len(b_car.frames) == 3
            and sol7_locked.allocations[0].ad_variant_id == "ad_902"
            and sol7_cropped.allocations[0].ad_variant_id == "ad_901"
        )
        results.append({"case_id": "adv_07_crop_compliance_and_carousel", "passed": ok7})

        # Case 8: Worst-case cohort adjudication (pass vs fail) + mutually exclusive test slots + peer non-comparability
        dos8 = store.build_case_dossier(req_map["adv_08"])
        spec8_pass = CaseConstraintSpec(
            worst_case_audit=WorstCaseAuditSpec(target_ad_id="ad_903", cohort_size=100, adjudicated_count=98, unresolved_count=2, observed_events=0),
            test_slots=[
                TestSlotSpec(slot_name="Standard", start_date="2026-06-11", total_cost_usd=Decimal("28"), required_per_arm=24, available_pool_per_arm=30, daily_assign_per_arm=12, review_days=2, result_deadline="2026-06-15"),
                TestSlotSpec(slot_name="Accelerated", start_date="2026-06-11", total_cost_usd=Decimal("22"), required_per_arm=16, available_pool_per_arm=13, daily_assign_per_arm=16, review_days=2, result_deadline="2026-06-15"),
            ],
        )
        cands8_p = evaluate_candidates(dos8, spec8_pass)
        sol8_p = solve_budget_allocation(dos8, cands8_p, spec8_pass)
        feas8 = evaluate_all_test_slots(spec8_pass.test_slots, sol8_p.unallocated_budget_usd)

        spec8_fail = CaseConstraintSpec(
            worst_case_audit=WorstCaseAuditSpec(target_ad_id="ad_903", cohort_size=100, adjudicated_count=98, unresolved_count=2, observed_events=1),
        )
        cands8_f = evaluate_candidates(dos8, spec8_fail)
        sol8_f = solve_budget_allocation(dos8, cands8_f, spec8_fail)

        # Peer non-comparability
        peer8 = store.get_peer_delivery_bundle("delivery_980", req_map["adv_08"].as_of)
        peer_events = [o["event"] for o in (peer8["outcomes"] if peer8 else [])]

        ok8 = (
            cands8_p[0].worst_case_max_pct == 2.0
            and cands8_p[0].worst_case_passes is True
            and len(sol8_p.allocations) == 1
            and sol8_p.unallocated_budget_usd == Decimal("30")
            and feas8[0]["overall_feasible"] is True
            and feas8[0]["result_date"] == "2026-06-15"
            and feas8[1]["pool_sufficient"] is False
            and feas8[1]["overall_feasible"] is False
            and cands8_f[0].worst_case_max_pct == 3.0
            and cands8_f[0].worst_case_passes is False
            and len(sol8_f.allocations) == 0
            and "qualified_order" not in peer_events
        )
        results.append({"case_id": "adv_08_worst_case_slots_and_peer", "passed": ok8})

        store.close_thread_connections()

    passed_n = sum(1 for r in results if r["passed"])
    summary = {
        "total": len(results),
        "passed": passed_n,
        "pass_rate": round(passed_n / max(1, len(results)), 4),
        "cases": results,
    }
    if verbose:
        print(f"\n=== ADVERSARIAL SUITE ({passed_n}/{len(results)} PASSED) ===")
        for r in results:
            print(f"  [{'PASS' if r['passed'] else 'FAIL'}] {r['case_id']}")
    return summary
