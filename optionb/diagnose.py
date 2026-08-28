"""Turn a failed call into a named cause, with the guardrail detail if there is one.

THIS IS THE HEART OF THE ASSESSMENT. The question "do the guardrails get hit on
the WAB side" cannot be answered by "the call failed". It needs to distinguish:

  guardrail_input     WAB's content filter rejected the PROMPT. Under this shape
                      the prompt is the unredacted email, so a hit here is caused
                      by the shape and would not happen on the deployed shape.
  guardrail_output    WAB's content filter rejected what the MODEL WROTE. A hit
                      here can happen on either shape; the deployed build already
                      saw this, and it was the reason the model tier mattered.
  guardrail_tool      A tool-call or tool-response intervention point fired.
                      These exist only for agents and only in preview, so a hit
                      here is specific to this shape and worth reporting upward.
  tool_error          Foundry rejected the tool call before it left the platform,
                      or the backend refused it. Includes the case where the
                      model omitted a required parameter, and the case where the
                      Foundry account cannot reach the Language endpoint at all,
                      which is the one to watch on a network-restricted landing
                      zone.
  auth                A token or role problem. Names which side.
  rate_limit          Quota. Not a finding about either shape.
  transport           Timeout, connection reset, gateway error.
  other               Anything left, with its type recorded so it can be chased.

Every field returned here is a code, a category name or a boolean. NO EMAIL TEXT
AND NO PROMPT TEXT IS EVER RETURNED, because these records are written to a
results file that will be attached to a report. Where a provider message would
carry content, only its shape is recorded.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any


# Category names Azure content filtering uses. Matched case-insensitively against
# whatever structure the provider returns, because the envelope has changed shape
# more than once and the category names have not.
FILTER_CATEGORIES = (
    "hate",
    "sexual",
    "violence",
    "self_harm",
    "jailbreak",
    "indirect_attack",
    "profanity",
    "protected_material_text",
    "protected_material_code",
    "custom_blocklists",
    "pii",
    "personally_identifiable_information",
    "groundedness",
    "task_adherence",
)


@dataclass
class Diagnosis:
    """A named cause plus the guardrail detail, if any. No content."""

    cause: str
    exception_type: str
    status_code: int | None = None
    provider_code: str | None = None
    # Filter categories the provider said were filtered, lower-cased.
    filtered_categories: tuple[str, ...] = ()
    # Severity per category where the provider gave one.
    severities: dict[str, str] = field(default_factory=dict)
    # Which side the filter fired on, where the provider says: prompt or output.
    filter_side: str | None = None
    # The tool operation named in a tool error, when there is one.
    tool_name: str | None = None
    # A short, content-free summary of the provider message. Digits are masked so
    # a message that quotes a value cannot carry it into the record.
    message_shape: str = ""

    def as_dict(self) -> dict:
        return {
            "cause": self.cause,
            "exception_type": self.exception_type,
            "status_code": self.status_code,
            "provider_code": self.provider_code,
            "filtered_categories": list(self.filtered_categories),
            "severities": dict(self.severities),
            "filter_side": self.filter_side,
            "tool_name": self.tool_name,
            "message_shape": self.message_shape,
        }


def _redact_message(text: str, limit: int = 400) -> str:
    """A provider message with every digit run and quoted span masked.

    A content-filter message can quote the offending span, and a tool error can
    echo the request. Neither may reach the results file, so digits become # and
    anything in double quotes longer than a few characters becomes an ellipsis.
    """
    masked = re.sub(r"\d", "#", text)
    masked = re.sub(r'"[^"]{12,}"', '"..."', masked)
    return " ".join(masked.split())[:limit]


def _walk(obj: Any, depth: int = 0):
    """Yield every (key, value) pair in a nested structure. Bounded depth."""
    if depth > 8:
        return
    if isinstance(obj, dict):
        for key, value in obj.items():
            yield str(key), value
            yield from _walk(value, depth + 1)
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            yield from _walk(item, depth + 1)


def _payload(exc: BaseException) -> dict:
    """Whatever structured body the exception carries, as a plain dict."""
    for attribute in ("body", "response", "error"):
        candidate = getattr(exc, attribute, None)
        if isinstance(candidate, dict):
            return candidate
        if isinstance(candidate, str):
            try:
                parsed = json.loads(candidate)
            except ValueError:
                continue
            if isinstance(parsed, dict):
                return parsed
    # Last resort: the message often contains the JSON body.
    text = str(exc)
    start = text.find("{")
    if start >= 0:
        try:
            parsed = json.loads(text[start:])
            if isinstance(parsed, dict):
                return parsed
        except ValueError:
            pass
    return {}


def _filter_details(payload: dict, raw: str) -> tuple[tuple[str, ...], dict, str | None]:
    """Which categories were filtered, at what severity, and on which side."""
    categories: list[str] = []
    severities: dict[str, str] = {}

    for key, value in _walk(payload):
        lowered = key.casefold()
        if lowered in FILTER_CATEGORIES and isinstance(value, dict):
            if value.get("filtered") or value.get("detected"):
                categories.append(lowered)
                severity = value.get("severity")
                if isinstance(severity, str):
                    severities[lowered] = severity

    # Some envelopes name the category in prose rather than as a key.
    if not categories:
        lowered_raw = raw.casefold()
        for category in FILTER_CATEGORIES:
            if category in lowered_raw:
                categories.append(category)

    side = None
    lowered_raw = raw.casefold()
    if "prompt" in lowered_raw and "response" not in lowered_raw:
        side = "prompt"
    elif "completion" in lowered_raw or "response was filtered" in lowered_raw:
        side = "output"
    for key, value in _walk(payload):
        if key.casefold() == "prompt_filter_results":
            side = "prompt"
        if key.casefold() in ("content_filter_results", "output_filter_results"):
            side = side or "output"

    return tuple(dict.fromkeys(categories)), severities, side


def diagnose(exc: BaseException) -> Diagnosis:
    """Name the cause of a failed classification call. Never raises."""
    try:
        return _diagnose(exc)
    except Exception:  # noqa: BLE001 - diagnosis must never mask the real failure
        return Diagnosis(
            cause="other",
            exception_type=type(exc).__name__,
            message_shape="(diagnosis failed)",
        )


def _diagnose(exc: BaseException) -> Diagnosis:
    name = type(exc).__name__
    raw = str(exc)
    payload = _payload(exc)
    status = getattr(exc, "status_code", None)
    if not isinstance(status, int):
        status = None

    code = None
    for key, value in _walk(payload):
        if key.casefold() == "code" and isinstance(value, str):
            code = value
            break

    tool_name = None
    for key, value in _walk(payload):
        if key.casefold() in ("func_call_name", "tool_name", "spec_id") and isinstance(
            value, str
        ):
            tool_name = value
            break

    categories, severities, side = _filter_details(payload, raw)
    shape = _redact_message(raw)

    lowered = raw.casefold()
    lowered_code = (code or "").casefold()

    def build(cause: str) -> Diagnosis:
        return Diagnosis(
            cause=cause,
            exception_type=name,
            status_code=status,
            provider_code=code,
            filtered_categories=categories,
            severities=severities,
            filter_side=side,
            tool_name=tool_name,
            message_shape=shape,
        )

    if name == "RateLimitError" or status == 429 or "rate_limit" in lowered_code:
        return build("rate_limit")

    # A tool failure is checked BEFORE the content filter, because Foundry reports
    # a tool problem with its own code and a filter hit inside a tool call carries
    # the tool name as well; taking them in the other order would label a plain
    # parameter mistake as a guardrail hit.
    if "tool_user_error" in lowered_code or (tool_name and "content_filter" not in lowered_code):
        return build("guardrail_tool" if categories else "tool_error")

    if "content_filter" in lowered_code or "responsibleai" in lowered_code or categories:
        if side == "prompt":
            return build("guardrail_input")
        if side == "output":
            return build("guardrail_output")
        # Side unknown. Under this shape the prompt is the unredacted email, so an
        # unattributed filter hit is reported as unknown rather than guessed at;
        # the trace on the Foundry side settles it.
        return build("guardrail_unattributed")

    if status in (401, 403) or "unauthorized" in lowered or "forbidden" in lowered:
        return build("auth")
    if name in ("APITimeoutError", "APIConnectionError") or status in (502, 503, 504):
        return build("transport")

    return build("other")
