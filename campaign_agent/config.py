"""Configuration loading and path resolution."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv


CODE_ROOT = Path(__file__).resolve().parent.parent


@dataclass(frozen=True)
class ModelPricing:
    input_per_1m: float
    output_per_1m: float
    cached_input_per_1m: float


@dataclass
class AgentConfig:
    provider: str = "openai_compatible"
    base_url: str = ""
    api_key: str = ""
    fast_model: str = "gpt-6-luna"
    strong_model: str = "grok-4-7"
    vision_model: str = "gpt-6-luna"
    temperature: float = 0.0
    timeout_seconds: int = 120
    max_tool_turns: int = 6
    max_retries: int = 2
    concurrency: int = 6
    max_cost_usd: float = 10.0
    video_frames_per_segment: int = 2
    video_overview_frames: int = 4
    image_max_side_px: int = 1024
    pricing: dict[str, ModelPricing] = field(default_factory=dict)

    def price_for(self, model: str) -> ModelPricing:
        if model in self.pricing:
            return self.pricing[model]
        return self.pricing.get("default", ModelPricing(1.0, 3.0, 0.25))


def resolve_dataset_dir(explicit: str | Path | None = None) -> Path:
    """Locate dataset directory from explicit path, STATERA_DATASET_DIR, or standard local paths."""
    if explicit is not None:
        p = Path(explicit).expanduser().resolve()
        if not p.is_dir():
            raise FileNotFoundError(f"Dataset directory does not exist: {p}")
        return p

    env_override = os.environ.get("STATERA_DATASET_DIR") or os.environ.get("DATASET_DIR")
    if env_override:
        p = Path(env_override).expanduser().resolve()
        if not p.is_dir():
            raise FileNotFoundError(f"Dataset directory from environment does not exist: {p}")
        return p

    candidates = [
        Path.cwd() / "dataset",
        CODE_ROOT / "dataset",
        CODE_ROOT.parent / "dataset",
    ]
    for cand in candidates:
        if cand.is_dir() and (cand / "marketing_requests.csv").is_file():
            return cand.resolve()

    raise FileNotFoundError(
        "Could not locate dataset/ directory (checked ./dataset, ../dataset). "
        "Set STATERA_DATASET_DIR or pass --dataset /path/to/dataset explicitly."
    )


def load_config(config_path: str | Path | None = None, require_api_key: bool = True) -> AgentConfig:
    """Load configuration from YAML + .env + environment overrides."""
    # Load local .env from cwd or repo root if present (never override explicit shell exports)
    for env_cand in (Path.cwd() / ".env", CODE_ROOT.parent / ".env", CODE_ROOT / ".env"):
        if env_cand.is_file():
            load_dotenv(env_cand, override=False)
            break

    raw: dict[str, Any] = {}
    chosen_yaml: Path | None = None
    if config_path is not None:
        chosen_yaml = Path(config_path).expanduser().resolve()
        if not chosen_yaml.is_file():
            raise FileNotFoundError(f"Config file not found: {chosen_yaml}")
    else:
        for cand in (CODE_ROOT / "config.yaml", CODE_ROOT / "config.example.yaml"):
            if cand.is_file():
                chosen_yaml = cand
                break

    if chosen_yaml is not None:
        with chosen_yaml.open("r", encoding="utf-8") as fh:
            raw = yaml.safe_load(fh) or {}

    base_url_env = raw.get("base_url_env", "LLM_BASE_URL")
    api_key_env = raw.get("api_key_env", "LLM_API_KEY")
    model_env = raw.get("model_env", "LLM_MODEL")

    base_url = os.environ.get(base_url_env) or os.environ.get("OPENAI_BASE_URL") or raw.get("base_url", "")
    api_key = os.environ.get(api_key_env) or os.environ.get("OPENAI_API_KEY") or ""
    default_model = os.environ.get(model_env) or raw.get("fast_model", "gpt-6-luna")

    fast_model = os.environ.get("LLM_FAST_MODEL") or raw.get("fast_model") or default_model
    strong_model = os.environ.get("LLM_STRONG_MODEL") or raw.get("strong_model") or default_model
    vision_model = os.environ.get("LLM_VISION_MODEL") or raw.get("vision_model") or fast_model

    if require_api_key and not api_key:
        raise RuntimeError(
            f"Missing API credentials: set {api_key_env} (or OPENAI_API_KEY) in environment or local .env."
        )

    pricing_map: dict[str, ModelPricing] = {}
    for m_name, p_dict in (raw.get("pricing_per_1m_usd") or {}).items():
        pricing_map[str(m_name)] = ModelPricing(
            input_per_1m=float(p_dict.get("input", 1.0)),
            output_per_1m=float(p_dict.get("output", 3.0)),
            cached_input_per_1m=float(p_dict.get("cached_input", 0.25)),
        )

    return AgentConfig(
        provider=str(raw.get("provider", "openai_compatible")),
        base_url=str(base_url).strip(),
        api_key=str(api_key).strip(),
        fast_model=str(fast_model).strip(),
        strong_model=str(strong_model).strip(),
        vision_model=str(vision_model).strip(),
        temperature=float(raw.get("temperature", 0.0)),
        timeout_seconds=int(raw.get("timeout_seconds", 120)),
        max_tool_turns=int(raw.get("max_tool_turns", 6)),
        max_retries=int(raw.get("max_retries", 2)),
        concurrency=int(raw.get("concurrency", 6)),
        max_cost_usd=float(raw.get("max_cost_usd", 10.0)),
        video_frames_per_segment=int(raw.get("video_frames_per_segment", 2)),
        video_overview_frames=int(raw.get("video_overview_frames", 4)),
        image_max_side_px=int(raw.get("image_max_side_px", 1024)),
        pricing=pricing_map,
    )
