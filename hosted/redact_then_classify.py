"""The privacy boundary, as application code.

THE ONE THING THIS FILE EXISTS TO GUARANTEE

    No raw email subject or body reaches any generative model. Redaction
    completes before the classifier request is built. If redaction fails,
    classification does not run.

That is a property of the control flow here, not of a prompt and not of a model's
choice. The superseded shape put Azure AI Language behind a tool on a prompt
agent, which meant the model received the raw email as its turn-one input and then
decided whether to call the tool. Verification after the fact could prove the
redaction happened, but by then the model had already read the email. Here the
model is called on line ~120, with redacted text, and there is no path to it that
skips line ~100.

WHAT RUNS AFTER, AND WHY IT IS STILL WORTH RUNNING

The output floor from the build is kept. The boundary above stops raw text going
IN; the floor checks what the model wrote coming OUT. A model given [PERSON-1] can
still hallucinate a plausible-looking account number, and a floor that checks
identifier shapes catches that. Composite safety: the deterministic sequencing is
the floor, and the output check is the second check that catches what the
sequencing cannot.
"""

from __future__ import annotations

import os
from time import perf_counter
from typing import Any, Optional

from optionb.contract import RedactionConfigError, RedactionError
from optionb.output_floor import assert_output_clean

from hosted.redaction import RedactionResult, redact

# The confidence operating point from the build, so the create-versus-no-case
# counts stay comparable with every other measurement in this package.
CONFIDENCE_THRESHOLD = 0.5


class InvalidRequest(ValueError):
    """The request could not be parsed. Distinct from a redaction failure."""


def parse_request(payload: Any) -> dict[str, Any]:
    """Validate the invocation body BEFORE any Azure work is done.

    Doing this first means a malformed request costs nothing and, more to the
    point, cannot reach the classifier through some half-populated path.
    """
    if not isinstance(payload, dict):
        raise InvalidRequest("request body must be a JSON object")

    activity_id = payload.get("activity_id")
    if not isinstance(activity_id, str) or not activity_id.strip():
        raise InvalidRequest("activity_id is required and must be a non-empty string")

    body = payload.get("body")
    if not isinstance(body, str) or not body.strip():
        raise InvalidRequest("body is required and must be a non-empty string")

    subject = payload.get("subject", "")
    if subject is None:
        subject = ""
    if not isinstance(subject, str):
        raise InvalidRequest("subject must be a string when present")

    correlation_id = payload.get("correlation_id")
    if correlation_id is not None and not isinstance(correlation_id, str):
        raise InvalidRequest("correlation_id must be a string when present")

    return {
        "activity_id": activity_id,
        "subject": subject,
        "body": body,
        "correlation_id": correlation_id,
    }


def classify_redacted(redacted_text: str, client: Any = None) -> dict[str, Any]:
    """Call the classifier with redacted text and nothing else.

    store=False so the platform retains no copy of the turn.

    ON "PINNED". The prompt and the response schema are pinned: they ship inside
    the deployment package, so they change only when a new agent version is
    deployed and the package digest changes with them. AZURE_AI_PROJECT_DEPLOYMENT
    is a model DEPLOYMENT NAME, not a versioned agent reference, so model
    behaviour can still move if that deployment is updated in place. Pin the
    model version on the deployment itself if that matters for your environment.
    """
    from optionb.classification_output import ClassificationOutput
    from optionb.instructions import base_instructions

    deployment = os.environ.get("AZURE_AI_PROJECT_DEPLOYMENT")
    if not deployment:
        raise RedactionConfigError("AZURE_AI_PROJECT_DEPLOYMENT is not set")

    if client is None:
        client = _project_client()

    started = perf_counter()
    completion = client.responses.parse(
        model=deployment,
        input=[
            {"role": "system", "content": base_instructions(), "type": "message"},
            {"role": "user", "content": redacted_text, "type": "message"},
        ],
        text_format=ClassificationOutput,
        store=False,
    )
    elapsed_ms = (perf_counter() - started) * 1000.0

    parsed = completion.output_parsed
    if parsed is None:
        raise RuntimeError("model returned no parsed structured output")

    usage = getattr(completion, "usage", None)
    return {
        "category": parsed.category,
        "priority": parsed.priority,
        "description": parsed.description,
        "confidence": parsed.confidence,
        "reasoning": parsed.reasoning,
        "is_actual_work": parsed.is_actual_work,
        "_diagnostics": {
            "elapsed_ms": round(elapsed_ms, 1),
            "input_tokens": getattr(usage, "input_tokens", None),
            "output_tokens": getattr(usage, "output_tokens", None),
            "response_id": getattr(completion, "id", None),
        },
    }


def handle(payload: Any, *, client: Any = None) -> dict[str, Any]:
    """Parse, redact, classify, floor, gate. In that order, always.

    Raises InvalidRequest for a bad request and RedactionError for anything that
    means the boundary could not be guaranteed. The caller maps those to sanitized
    HTTP failures; neither carries source text.
    """
    request = parse_request(payload)

    # 1. Redact. Nothing generative has been touched at this point.
    result: RedactionResult = redact(request["subject"], request["body"])

    # 2. Classify the redacted text. This is the first and only model call, and
    #    the raw email is not in scope for it.
    classification = classify_redacted(result.redacted_text, client=client)
    diagnostics = classification.pop("_diagnostics")

    # 3. Floor the output against the values the service actually found.
    assert_output_clean(
        classification["description"],
        classification["reasoning"] or "",
        forbidden_values=result.detected_values,
    )

    # 4. Decision gate, on the build's operating point.
    classification["decision_gate"] = (
        "create_case"
        if classification["confidence"] >= CONFIDENCE_THRESHOLD
        and classification["is_actual_work"]
        else "no_case_branch"
    )
    classification["activity_id"] = request["activity_id"]

    return {
        "classification": classification,
        "redaction": result.evidence(),
        "diagnostics": diagnostics,
    }


def _project_client() -> Any:
    """An OpenAI-shaped client bound to the project endpoint.

    Inside the container the agent's own identity is used, and the doc is explicit
    that model inferencing through the project endpoint is implicit access needing
    no role assignment. Language is NOT proxied this way, which is why redaction.py
    goes to the account endpoint directly with its own token.
    """
    from azure.ai.projects import AIProjectClient
    from azure.identity import DefaultAzureCredential

    endpoint = os.environ.get("FOUNDRY_PROJECT_ENDPOINT")
    if not endpoint:
        raise RedactionConfigError("FOUNDRY_PROJECT_ENDPOINT is not set")

    project = AIProjectClient(endpoint=endpoint, credential=DefaultAzureCredential())
    return project.get_openai_client()


__all__ = [
    "CONFIDENCE_THRESHOLD",
    "InvalidRequest",
    "RedactionError",
    "classify_redacted",
    "handle",
    "parse_request",
]
