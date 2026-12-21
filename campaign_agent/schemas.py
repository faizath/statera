"""Strict Pydantic v2 schemas for internal IR, multimodal manifests, output CSV cells, and traces."""

from __future__ import annotations

from decimal import Decimal
from enum import Enum
from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator


class ObjectiveType(str, Enum):
    COST_PER_OUTCOME = "cost_per_outcome"
    NET_VALUE = "net_value"
    MAX_CONFIRMED_OUTCOMES = "max_confirmed_outcomes"


class SecondaryOperator(str, Enum):
    LTE = "<="
    GTE = ">="


class MetricStatus(str, Enum):
    CONFIRMED = "confirmed"
    PENDING = "pending"
    UNAVAILABLE = "unavailable"
    PARTIAL_WINDOW = "partial_window"
    PROJECTED = "projected"


class ComparisonStatus(str, Enum):
    ANALYZED = "analyzed"
    PROPOSED = "proposed"


# --- Startup Compiled Models ---


class CampaignBrief(BaseModel):
    campaign_id: str
    brand_title: str
    file_name: str
    about: str
    primary_metric_text: str
    qualifying_outcome_text: str
    total_budget_text: str
    testing_allowance_text: str
    decision_deadline_text: str
    raw_text: str


class MarketingRequest(BaseModel):
    case_id: str
    campaign_id: str
    question: str
    as_of: str  # YYYY-MM-DD
    decision_deadline: str  # YYYY-MM-DD
    budget_usd: Decimal
    objective: ObjectiveType
    success_event: str
    outcome_value_usd: Optional[Decimal] = None
    incentive_cost_usd: Optional[Decimal] = None
    secondary_metric: str
    secondary_operator: SecondaryOperator
    secondary_limit_pct: Decimal


# --- Layer 2: Multimodal Creative Manifest ---


class SegmentVisualSummary(BaseModel):
    start_sec: float
    end_sec: float
    visual_description: str
    on_screen_text: list[str] = Field(default_factory=list)


class CreativeManifest(BaseModel):
    ad_id: str
    ad_source: str
    brand: str
    media_type: Literal["text_only", "image", "carousel", "video"]
    asset_count: int = 0
    duration_sec: Optional[float] = None
    crop_top_pct: Optional[float] = None
    time_window_ms: Optional[tuple[int, int]] = None
    visual_summary: str
    visible_text: list[str] = Field(default_factory=list)
    detected_copy_language: str = "en"
    visible_addresses_or_locations: list[str] = Field(default_factory=list)
    key_visual_elements: list[str] = Field(default_factory=list)
    segment_visuals: list[SegmentVisualSummary] = Field(default_factory=list)
    compliance_findings: dict[str, Any] = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)


# --- Layer 3A: Unstructured Constraint Extraction IR ---


class TestSlotSpec(BaseModel):
    slot_name: str = "default"
    source_id: Optional[str] = None
    start_date: Optional[str] = None  # ISO YYYY-MM-DD
    total_cost_usd: Optional[Decimal] = None
    media_per_arm_usd: Optional[Decimal] = None
    one_time_fee_usd: Decimal = Decimal("0")
    required_per_arm: Optional[int] = None
    available_pool_per_arm: Optional[int] = None
    daily_assign_per_arm: Optional[int] = None
    review_days: Optional[int] = None
    talent_clearance_date: Optional[str] = None
    result_deadline: Optional[str] = None  # Populate ONLY if request/limit specifies a test result deadline
    mutually_exclusive_group: Optional[str] = None
    notes: str = ""


class WorstCaseAuditSpec(BaseModel):
    target_ad_id: Optional[str] = None
    target_scope_id: Optional[str] = None
    target_language_or_label: Optional[str] = None
    cohort_size: int
    adjudicated_count: int
    unresolved_count: int
    observed_events: int
    max_additional_per_unresolved: int = 1
    require_worst_case_pass: bool = True


class CropRuleSpec(BaseModel):
    ad_ids: list[str] = Field(default_factory=list)
    crop_approved: bool = False
    crop_top_pct: Optional[float] = None  # e.g., 0.76 for "top 76%"
    prohibited_visual_content: str = ""
    required_visual_content: str = ""


class ABPoolingAssessment(BaseModel):
    comparison_id: str
    pooling_valid: bool = True
    is_confounded: bool = False
    varied_elements: list[str] = Field(default_factory=list)
    held_fixed_elements: list[str] = Field(default_factory=list)
    reason: str = ""


class PerAdContributionTerm(BaseModel):
    ad_id: str
    unit_value_usd: Decimal
    effective_on: Optional[str] = None
    approved_for_current_booking: bool = True
    already_net_of_incentive: bool = False
    source_id: Optional[str] = None


class CaseConstraintSpec(BaseModel):
    """Structured IR compiled from request.question, campaign_brief, ad_limits.reason, and ab_tests."""

    per_ad_contributions: list[PerAdContributionTerm] = Field(default_factory=list)
    discrete_whole_blocks_only: bool = False
    max_blocks: Optional[int] = None
    project_outcomes_by_block_budget: bool = False
    round_projected_outcomes_down: bool = True
    require_positive_net_value: bool = False
    min_confirmed_outcomes: Optional[int] = None
    worst_case_audit: Optional[WorstCaseAuditSpec] = None
    crop_rules: list[CropRuleSpec] = Field(default_factory=list)
    visual_compliance_rules: list[str] = Field(default_factory=list)
    playback_window_check_required: bool = False
    conditional_test_only_if_settled_zero_ad: Optional[str] = None
    test_slots: list[TestSlotSpec] = Field(default_factory=list)
    needs_creative_recommendation: bool = False
    needs_new_creative_brief: bool = False
    needs_proposed_test: bool = False
    needs_peer_benchmark_check: bool = False
    peer_delivery_ids: list[str] = Field(default_factory=list)
    peer_brands_mentioned: list[str] = Field(default_factory=list)
    ab_assessments: list[ABPoolingAssessment] = Field(default_factory=list)
    explicit_ad_ids_mentioned: list[str] = Field(default_factory=list)
    special_instructions_summary: str = ""


# --- Layer 3C & Output CSV Models ---


class ScopeRef(BaseModel):
    model_config = ConfigDict(extra="allow")
    scope_id: str


class AllocationItem(BaseModel):
    ad_variant_id: str
    scope: ScopeRef
    allocation_usd: float

    @field_validator("allocation_usd")
    @classmethod
    def check_positive(cls, v: float) -> float:
        if v <= 0:
            raise ValueError("allocation_usd must be strictly positive")
        return v


class PrimaryMetricOut(BaseModel):
    model_config = ConfigDict(extra="allow")
    name: str
    value: Optional[float]
    unit: Literal["USD", "count"]
    status: MetricStatus


class SecondaryMetricOut(BaseModel):
    model_config = ConfigDict(extra="allow")
    name: str
    value: Optional[float]
    unit: str = "percent"
    status: MetricStatus
    operator: SecondaryOperator
    limit: float
    meets_limit: Optional[bool]
    numerator: Optional[int] = None
    denominator: Optional[int] = None


class DecisionMetricItem(BaseModel):
    model_config = ConfigDict(extra="allow")
    ad_variant_id: str
    scope: ScopeRef
    spend_usd: Optional[float] = None
    qualifying_outcomes: Optional[int] = None
    primary: PrimaryMetricOut
    secondary: SecondaryMetricOut


class CreativeRecommendationItem(BaseModel):
    model_config = ConfigDict(extra="allow")
    ad_variant_id: Optional[str]
    element: str
    proposed_change: str
    reference: Optional[str] = None
    reason: Optional[str] = None
    source_id: Optional[str] = None


class ComparisonItem(BaseModel):
    model_config = ConfigDict(extra="allow")
    status: ComparisonStatus
    comparison_id: Optional[str]
    arms: list[str]
    varied: list[str]
    held_fixed: list[str]
    finding: Optional[str] = None
    decision_rule: Optional[str] = None
    estimated_cost_usd: Optional[float] = None
    available_for_test_usd: Optional[float] = None
    fits_budget: Optional[bool] = None
    fits_deadline: Optional[bool] = None


class EvidenceRefItem(BaseModel):
    source_id: str
    detail: str


class QualitativePlanDraft(BaseModel):
    """LLM-synthesized qualitative portions of the final plan (grounded to deterministic calculations)."""

    creative_recommendations: list[CreativeRecommendationItem] = Field(default_factory=list)
    comparisons: list[ComparisonItem] = Field(default_factory=list)
    evidence_refs: list[EvidenceRefItem] = Field(default_factory=list)
    rationale: str


class CampaignPlan(BaseModel):
    case_id: str
    allocations: list[AllocationItem] = Field(default_factory=list)
    unallocated_budget_usd: float
    decision_metrics: list[DecisionMetricItem] = Field(default_factory=list)
    creative_recommendations: list[CreativeRecommendationItem] = Field(default_factory=list)
    comparisons: list[ComparisonItem] = Field(default_factory=list)
    evidence_refs: list[EvidenceRefItem] = Field(default_factory=list)
    rationale: str


# --- Trace & Verification Models ---


class ToolCallTrace(BaseModel):
    step: int
    tool_name: str
    arguments: dict[str, Any]
    result_summary: dict[str, Any]
    duration_ms: int = 0


class VerificationResult(BaseModel):
    passed: bool
    errors: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class CaseTrace(BaseModel):
    case_id: str
    campaign_id: str
    as_of: str
    decision_deadline: str
    model_tier_used: str
    models_called: list[str] = Field(default_factory=list)
    escalation_reasons: list[str] = Field(default_factory=list)
    constraint_spec: Optional[CaseConstraintSpec] = None
    tool_calls: list[ToolCallTrace] = Field(default_factory=list)
    verifier_attempts: list[VerificationResult] = Field(default_factory=list)
    fallback_triggered: bool = False
    needs_human_review: bool = False
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cached_tokens: int = 0
    estimated_cost_usd: float = 0.0
    elapsed_sec: float = 0.0
