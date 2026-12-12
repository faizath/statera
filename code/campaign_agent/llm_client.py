"""OpenAI-compatible LLM/VLM client with UsageTracker telemetry, structured JSON validation, and bounded retries."""

from __future__ import annotations

import json
import re
import threading
from dataclasses import dataclass, field
from typing import Any, TypeVar

from openai import APIConnectionError, APIStatusError, APITimeoutError, OpenAI, RateLimitError
from pydantic import BaseModel, ValidationError
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential

from .config import AgentConfig
from .media import EncodedMediaFrame


T = TypeVar("T", bound=BaseModel)


class BudgetExceededError(RuntimeError):
    """Raised if cumulative estimated USD spend exceeds configured max_cost_usd."""


@dataclass
class ModelUsageStats:
    provider: str
    model: str
    calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cached_tokens: int = 0
    cost_usd: float = 0.0


class UsageTracker:
    """Thread-safe ledger accumulating exact API call counts, token counts, and estimated USD cost."""

    def __init__(self, config: AgentConfig) -> None:
        self._config = config
        self._lock = threading.Lock()
        self._by_model: dict[str, ModelUsageStats] = {}
        self._by_case: dict[str, dict[str, Any]] = {}

    def _compute_cost(self, model: str, prompt_tokens: int, completion_tokens: int, cached_tokens: int) -> float:
        p = self._config.price_for(model)
        uncached_prompt = max(0, prompt_tokens - cached_tokens)
        return (
            (uncached_prompt * p.input_per_1m)
            + (cached_tokens * p.cached_input_per_1m)
            + (completion_tokens * p.output_per_1m)
        ) / 1_000_000.0

    def check_budget(self) -> None:
        with self._lock:
            total = sum(s.cost_usd for s in self._by_model.values())
        if total >= self._config.max_cost_usd:
            raise BudgetExceededError(
                f"Estimated run cost ${total:.4f} reached configured max_cost_usd=${self._config.max_cost_usd:.2f}"
            )

    def record(
        self,
        *,
        case_id: str,
        model: str,
        prompt_tokens: int,
        completion_tokens: int,
        cached_tokens: int = 0,
    ) -> float:
        cost = self._compute_cost(model, prompt_tokens, completion_tokens, cached_tokens)
        with self._lock:
            st = self._by_model.get(model)
            if st is None:
                st = ModelUsageStats(provider=self._config.provider, model=model)
                self._by_model[model] = st
            st.calls += 1
            st.prompt_tokens += prompt_tokens
            st.completion_tokens += completion_tokens
            st.cached_tokens += cached_tokens
            st.cost_usd += cost

            c = self._by_case.setdefault(
                case_id,
                {"models": set(), "by_model": {}, "calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "cached_tokens": 0, "cost_usd": 0.0},
            )
            c["models"].add(model)
            bm = c["by_model"].setdefault(model, {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "cached_tokens": 0})
            bm["calls"] += 1
            bm["prompt_tokens"] += prompt_tokens
            bm["completion_tokens"] += completion_tokens
            bm["cached_tokens"] += cached_tokens
            c["calls"] += 1
            c["prompt_tokens"] += prompt_tokens
            c["completion_tokens"] += completion_tokens
            c["cached_tokens"] += cached_tokens
            c["cost_usd"] += cost
        return cost

    def case_summary(self, case_id: str) -> dict[str, Any]:
        with self._lock:
            c = self._by_case.get(case_id)
            if not c:
                return {"models": [], "by_model": {}, "calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "cached_tokens": 0, "cost_usd": 0.0}
            return {
                "models": sorted(c["models"]),
                "by_model": {k: dict(v) for k, v in c["by_model"].items()},
                "calls": c["calls"],
                "prompt_tokens": c["prompt_tokens"],
                "completion_tokens": c["completion_tokens"],
                "cached_tokens": c["cached_tokens"],
                "cost_usd": round(c["cost_usd"], 6),
            }

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            models = [
                {
                    "provider": s.provider,
                    "model": s.model,
                    "calls": s.calls,
                    "prompt_tokens": s.prompt_tokens,
                    "completion_tokens": s.completion_tokens,
                    "cached_tokens": s.cached_tokens,
                    "total_tokens": s.prompt_tokens + s.completion_tokens,
                    "cost_usd": round(s.cost_usd, 6),
                }
                for s in sorted(self._by_model.values(), key=lambda x: x.model)
            ]
        tot_calls = sum(m["calls"] for m in models)
        tot_in = sum(m["prompt_tokens"] for m in models)
        tot_out = sum(m["completion_tokens"] for m in models)
        tot_cached = sum(m["cached_tokens"] for m in models)
        tot_cost = round(sum(m["cost_usd"] for m in models), 6)
        return {
            "provider": self._config.provider,
            "models": models,
            "total_calls": tot_calls,
            "total_prompt_tokens": tot_in,
            "total_completion_tokens": tot_out,
            "total_cached_tokens": tot_cached,
            "total_tokens": tot_in + tot_out,
            "total_cost_usd": tot_cost,
        }


def extract_json_object(raw_text: str) -> str:
    """Extract a clean JSON object string from raw LLM output (handles optional markdown fences)."""
    txt = (raw_text or "").strip()
    if not txt:
        raise ValueError("LLM returned empty response text")
    # Strip fenced ```json ... ``` blocks if present
    fence = re.search(r"```(?:json)?\s*(\{.*\})\s*```", txt, flags=re.DOTALL | re.IGNORECASE)
    if fence:
        return fence.group(1).strip()
    # Direct JSON object
    if txt.startswith("{") and txt.endswith("}"):
        return txt
    # Find outermost balanced JSON object
    start = txt.find("{")
    if start == -1:
        raise ValueError(f"No JSON object found in model output: {txt[:200]!r}")
    depth = 0
    in_str = False
    esc = False
    for i in range(start, len(txt)):
        ch = txt[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
        else:
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return txt[start : i + 1]
    raise ValueError(f"Unbalanced JSON object in model output: {txt[:200]!r}")


def _extract_usage(resp: Any) -> tuple[int, int, int]:
    usage = getattr(resp, "usage", None)
    if usage is None:
        return 0, 0, 0
    p_tok = int(getattr(usage, "prompt_tokens", 0) or 0)
    c_tok = int(getattr(usage, "completion_tokens", 0) or 0)
    cached = 0
    details = getattr(usage, "prompt_tokens_details", None)
    if details is not None:
        cached = int(getattr(details, "cached_tokens", 0) or 0)
    return p_tok, c_tok, cached


class LLMClient:
    """Bounded OpenAI-compatible client supporting structured Pydantic JSON, tool calls, and vision."""

    def __init__(self, config: AgentConfig, tracker: UsageTracker) -> None:
        self.config = config
        self.tracker = tracker
        self._client = OpenAI(
            base_url=config.base_url or None,
            api_key=config.api_key,
            timeout=config.timeout_seconds,
            max_retries=0,
        )

    @retry(
        retry=retry_if_exception_type((RateLimitError, APITimeoutError, APIConnectionError, APIStatusError)),
        wait=wait_exponential(multiplier=1.0, min=1.0, max=12.0),
        stop=stop_after_attempt(3),
        reraise=True,
    )
    def _create_completion(self, **kwargs: Any) -> Any:
        self.tracker.check_budget()
        return self._client.chat.completions.create(**kwargs)

    def call_structured(
        self,
        *,
        case_id: str,
        model: str,
        system_prompt: str,
        user_prompt: str,
        response_model: type[T],
        max_tokens: int = 2500,
        max_schema_retries: int = 2,
    ) -> T:
        """Call LLM and strictly parse/validate into a Pydantic BaseModel with bounded error-feedback retry."""
        schema_json = json.dumps(response_model.model_json_schema(), separators=(",", ":"))
        sys_full = (
            f"{system_prompt}\n\n"
            "OUTPUT FORMAT REQUIREMENT:\n"
            "Return ONLY a single valid JSON object conforming strictly to this JSON Schema. "
            "No prose, no markdown fences outside the JSON.\n"
            f"Schema: {schema_json}"
        )
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": sys_full},
            {"role": "user", "content": user_prompt},
        ]

        last_err: Exception | None = None
        for attempt in range(max_schema_retries + 1):
            kwargs: dict[str, Any] = {
                "model": model,
                "temperature": self.config.temperature,
                "messages": messages,
                "max_tokens": max_tokens,
            }
            # Request JSON object mode safely (compatible across both grok-4-7 and gpt-6-luna)
            kwargs["response_format"] = {"type": "json_object"}
            try:
                resp = self._create_completion(**kwargs)
            except APIStatusError:
                # Some endpoints reject response_format on certain models; retry without it
                kwargs.pop("response_format", None)
                resp = self._create_completion(**kwargs)

            p_tok, c_tok, cached = _extract_usage(resp)
            self.tracker.record(
                case_id=case_id,
                model=model,
                prompt_tokens=p_tok,
                completion_tokens=c_tok,
                cached_tokens=cached,
            )

            content = (resp.choices[0].message.content or "").strip()
            try:
                json_str = extract_json_object(content)
                return response_model.model_validate_json(json_str)
            except (ValueError, ValidationError) as exc:
                last_err = exc
                if attempt < max_schema_retries:
                    messages.append({"role": "assistant", "content": content or "{}"})
                    messages.append(
                        {
                            "role": "user",
                            "content": (
                                f"Your JSON failed schema validation with error:\n{str(exc)[:1200]}\n\n"
                                "Fix every field and return ONLY a single valid JSON object matching the schema."
                            ),
                        }
                    )

        raise ValueError(f"Structured output failed after {max_schema_retries + 1} attempts: {last_err}")

    def call_vision_structured(
        self,
        *,
        case_id: str,
        model: str,
        system_prompt: str,
        text_prompt: str,
        frames: list[EncodedMediaFrame],
        response_model: type[T],
        max_tokens: int = 1800,
        max_schema_retries: int = 2,
    ) -> T:
        """Send multimodal text + base64 JPEG image/keyframe attachments and validate into Pydantic BaseModel."""
        schema_json = json.dumps(response_model.model_json_schema(), separators=(",", ":"))
        sys_full = (
            f"{system_prompt}\n\n"
            "OUTPUT FORMAT REQUIREMENT:\n"
            "Return ONLY a single valid JSON object conforming strictly to this JSON Schema.\n"
            f"Schema: {schema_json}"
        )

        content_parts: list[dict[str, Any]] = [{"type": "text", "text": text_prompt}]
        for fr in frames:
            caption = f"Attachment [{fr.label}] ({fr.width}x{fr.height})"
            if fr.timestamp_sec is not None:
                caption += f" at t={fr.timestamp_sec:.2f}s from start of original video"
            content_parts.append({"type": "text", "text": caption})
            content_parts.append(
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:image/jpeg;base64,{fr.base64_jpeg}"},
                }
            )

        messages: list[dict[str, Any]] = [
            {"role": "system", "content": sys_full},
            {"role": "user", "content": content_parts},
        ]

        last_err: Exception | None = None
        for attempt in range(max_schema_retries + 1):
            kwargs: dict[str, Any] = {
                "model": model,
                "temperature": self.config.temperature,
                "messages": messages,
                "max_tokens": max_tokens,
            }
            if "grok" in model.lower():
                kwargs["response_format"] = {"type": "json_object"}
            try:
                resp = self._create_completion(**kwargs)
            except APIStatusError:
                kwargs.pop("response_format", None)
                resp = self._create_completion(**kwargs)

            p_tok, c_tok, cached = _extract_usage(resp)
            self.tracker.record(
                case_id=case_id,
                model=model,
                prompt_tokens=p_tok,
                completion_tokens=c_tok,
                cached_tokens=cached,
            )

            content = (resp.choices[0].message.content or "").strip()
            try:
                json_str = extract_json_object(content)
                return response_model.model_validate_json(json_str)
            except (ValueError, ValidationError) as exc:
                last_err = exc
                if attempt < max_schema_retries:
                    messages.append({"role": "assistant", "content": content or "{}"})
                    messages.append(
                        {
                            "role": "user",
                            "content": f"Validation error: {str(exc)[:1000]}. Return ONLY valid JSON matching the schema.",
                        }
                    )

        raise ValueError(f"Vision structured output failed after {max_schema_retries + 1} attempts: {last_err}")

    def call_tool_turn(
        self,
        *,
        case_id: str,
        model: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        max_tokens: int = 4096,
        tool_choice: Any = "auto",
        reasoning_effort: str | None = None,
    ) -> tuple[str, list[dict[str, Any]]]:
        """Execute one bounded tool-calling turn; returns (assistant_text, parsed_tool_calls)."""
        kwargs: dict[str, Any] = {
            "model": model,
            "temperature": self.config.temperature,
            "messages": messages,
            "tools": tools,
            "tool_choice": tool_choice,
            "max_tokens": max_tokens,
        }
        if reasoning_effort:
            kwargs["reasoning_effort"] = reasoning_effort
        try:
            resp = self._create_completion(**kwargs)
        except APIStatusError:
            if "reasoning_effort" in kwargs:
                kwargs.pop("reasoning_effort")
                resp = self._create_completion(**kwargs)
            else:
                raise
        p_tok, c_tok, cached = _extract_usage(resp)
        self.tracker.record(
            case_id=case_id,
            model=model,
            prompt_tokens=p_tok,
            completion_tokens=c_tok,
            cached_tokens=cached,
        )

        msg = resp.choices[0].message
        text = msg.content or ""
        tcs_out: list[dict[str, Any]] = []
        for tc in msg.tool_calls or []:
            raw_args = tc.function.arguments or "{}"
            try:
                parsed_args = json.loads(raw_args)
                if not isinstance(parsed_args, dict):
                    parsed_args = {"_json_decode_error": "Tool arguments did not decode to a JSON object."}
            except json.JSONDecodeError as exc:
                parsed_args = {
                    "_json_decode_error": f"Tool call JSON arguments were malformed/truncated ({exc}). Retry with valid concise JSON."
                }
            tcs_out.append(
                {
                    "id": tc.id,
                    "name": tc.function.name,
                    "arguments_raw": raw_args,
                    "arguments": parsed_args,
                }
            )
        return text, tcs_out
