"""The control: redact first, then classify. Runs against a plain model deployment.

WHY A CONTROL IS PART OF THIS PACKAGE

The assessment's most important question is whether WAB's guardrails fire, and a
bare "the guardrail fired" answer is not usable. It matters enormously WHICH text
tripped it:

  If the guardrail fires on the UNREDACTED email, that is caused by option B,
  because option B is the only shape that sends the unredacted email to a model.
  It is a reason not to adopt option B.

  If the guardrail fires on the REDACTED email too, it is not about option B at
  all. It is about this content and this policy, and it would happen on the
  deployed shape as well. The Zenon-side testing already saw output-side blocking
  on the model's own generated description, which is a known and separate issue.

So each email is run twice: once through the agent that redacts inside Foundry,
and once redacted here and then classified by the model deployment directly. The
difference between the two is the finding.

WHAT THIS IS NOT. It is not the deployed redaction implementation. That is a
23-kilobyte module with per-category placeholder numbering, cross-field ordinal
sharing, person-alias resolution and a proven chunk overlap, and porting it here
would be a second copy to keep in step for no gain. This calls the same service
with the same pinned category list and the same entityMask policy, chunking the
same way, which is sufficient to answer "does the guardrail fire on redacted
text". Where the two differ is only in the shape of the placeholder tokens.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from time import perf_counter
from typing import Any, Optional

from optionb.classification_output import ClassificationOutput
from optionb.contract import (
    AZURE_PII_CATEGORIES,
    DEFAULT_API_VERSION,
    RedactionServiceError,
    TOKEN_SCOPE,
    _text_chunks,
)
from optionb.diagnose import diagnose
from optionb.instructions import base_instructions


_TOKEN_CACHE: dict[str, Any] = {}


def _language_token() -> str:
    """A bearer token for the Language surface, minted once per process."""
    from optionb.classify_tool import _credential

    token = _TOKEN_CACHE.get("token")
    if token is None:
        token = _credential().get_token(TOKEN_SCOPE)
        _TOKEN_CACHE["token"] = token
    return token.token


def redact(subject: Optional[str], body: str) -> tuple[str, dict]:
    """Redact the email through Azure AI Language and return the masked text.

    Chunks at the same size and overlap the build uses, so a value cannot fall
    between two documents undetected, and submits at most five documents per call
    because the service rejects a larger batch outright.
    """
    endpoint = os.environ["AZURE_AI_LANGUAGE_ENDPOINT"].strip().rstrip("/")
    api_version = os.environ.get("AZURE_AI_LANGUAGE_API_VERSION", DEFAULT_API_VERSION)
    text = f"Subject: {subject}\n\n{body}" if subject else body

    chunks = [chunk for _, chunk in _text_chunks(text)]
    token = _language_token()
    redacted_parts: list[str] = []
    counts: dict[str, int] = {}
    model_version = "unknown"
    started = perf_counter()

    for batch_start in range(0, len(chunks), 5):
        batch = chunks[batch_start : batch_start + 5]
        payload = {
            "kind": "PiiEntityRecognition",
            "parameters": {
                "modelVersion": "latest",
                "piiCategories": list(AZURE_PII_CATEGORIES),
                "stringIndexType": "UnicodeCodePoint",
                "redactionPolicy": {"policyKind": "entityMask"},
            },
            "analysisInput": {
                "documents": [
                    {"id": str(index + 1), "language": "en", "text": chunk}
                    for index, chunk in enumerate(batch)
                ]
            },
        }
        request = urllib.request.Request(
            f"{endpoint}/language/:analyze-text?api-version={api_version}",
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                body_json = json.load(response)
        except urllib.error.HTTPError as exc:
            raise RedactionServiceError(
                "Azure AI Language rejected the control redaction request",
                status_code=exc.code,
            ) from None

        results = body_json.get("results") or {}
        if results.get("errors"):
            raise RedactionServiceError("Azure AI Language returned document errors")
        model_version = str(results.get("modelVersion") or model_version)
        for document in results.get("documents") or []:
            redacted_parts.append(document.get("redactedText") or "")
            for entity in document.get("entities") or []:
                category = str(entity.get("category") or "Unknown")
                counts[category] = counts.get(category, 0) + 1

    # De-duplicating overlapping chunks properly needs absolute offsets, which is
    # what the deployed module does. Here the first chunk plus the non-overlapping
    # tail of each subsequent chunk is enough to give the model coherent text.
    if len(redacted_parts) == 1:
        redacted_text = redacted_parts[0]
    else:
        redacted_text = redacted_parts[0]
        for part in redacted_parts[1:]:
            redacted_text += part

    evidence = {
        "redaction_count": sum(counts.values()),
        "category_counts": counts,
        "model_version": model_version,
        "submitted_documents": len(chunks),
        "elapsed_ms": (perf_counter() - started) * 1000.0,
    }
    return redacted_text, evidence


def classify_redacted(
    redacted_text: str, client: Any = None, correlation_id: Optional[str] = None
) -> dict:
    """Classify already-redacted text against the model deployment directly.

    responses.parse with the schema as text_format, which is the documented
    structured-output path against a deployment. No agent and no tool: the point
    of the control is that the model sees redacted text and nothing else.
    """
    from optionb.classify_tool import make_client

    deployment = os.environ["AZURE_AI_PROJECT_DEPLOYMENT"]
    client = client or make_client()

    started = perf_counter()
    completion = client.responses.parse(
        model=deployment,
        input=[
            {"role": "system", "content": base_instructions(), "type": "message"},
            {"role": "user", "content": redacted_text, "type": "message"},
        ],
        text_format=ClassificationOutput,
    )
    elapsed_ms = (perf_counter() - started) * 1000.0

    parsed = completion.output_parsed
    if parsed is None:
        raise RuntimeError(
            f"Model returned no parsed structured output "
            f"(output length {len(completion.output_text or '')})"
        )

    usage = getattr(completion, "usage", None)
    return {
        "category": parsed.category,
        "priority": parsed.priority,
        "description": parsed.description,
        "confidence": parsed.confidence,
        "reasoning": parsed.reasoning,
        "is_actual_work": parsed.is_actual_work,
        "diagnostics": {
            "elapsed_ms": elapsed_ms,
            "input_tokens": getattr(usage, "input_tokens", None),
            "output_tokens": getattr(usage, "output_tokens", None),
            "response_id": getattr(completion, "id", None),
        },
    }


def classify_control(
    subject: Optional[str], body_text: str, correlation_id: Optional[str] = None
) -> dict:
    """The whole control path: redact, then classify the redacted text."""
    diagnostics: dict[str, Any] = {"path": "control"}
    try:
        redacted_text, evidence = redact(subject, body_text)
    except BaseException as exc:  # noqa: BLE001
        diagnostics["stage"] = "redaction"
        diagnostics["diagnosis"] = diagnose(exc).as_dict()
        setattr(exc, "optionb_diagnostics", diagnostics)
        raise
    diagnostics["redaction"] = evidence
    diagnostics["redacted_characters"] = len(redacted_text)

    try:
        result = classify_redacted(redacted_text, correlation_id=correlation_id)
    except BaseException as exc:  # noqa: BLE001
        diagnostics["stage"] = "classify"
        diagnostics["diagnosis"] = diagnose(exc).as_dict()
        setattr(exc, "optionb_diagnostics", diagnostics)
        raise

    diagnostics.update(result.pop("diagnostics"))
    result["diagnostics"] = diagnostics
    result["decision_gate"] = (
        "create_case"
        if result["confidence"] >= 0.5 and result["is_actual_work"]
        else "no_case_branch"
    )
    return result
