"""Option B: one call to the agent, then the deterministic checks in the Function.

Standalone version of foundry/agent/classify_tool.py from the Zenon build. Two
things are stripped, and nothing else: the OpenTelemetry spans, which are replaced
by a plain diagnostics dictionary the assessment harness records, and the import
of the application's redaction module, whose constants live in optionb/contract.py
here. The verification logic and the output floor are byte-for-byte the build's.

THE SHAPE

  1. Build the message. Short emails go whole; a long email is refused, or split
     into overlapping blocks if that is explicitly allowed. The Function decides,
     not the model, because the model was measured deciding badly.
  2. One call to the published tool-carrying agent. The agent calls Azure AI
     Language from inside Foundry.
  3. Verify. optionb/tool_evidence.py reads Foundry's OWN record of the tool call
     and proves the whole email was redacted, or raises.
  4. Floor the output. optionb/output_floor.py checks what the model wrote against
     the values the service reported and against identifier shapes.
  5. Decision gate, on the same confidence threshold the build uses.

WHAT THIS SHAPE CANNOT DO, AND WHY THE ASSESSMENT MATTERS. The email is the
model's turn-one input, so the model reads every real value in it and the raw
email enters the prompt the platform retains. No check placed after the call
changes that. The three questions the WAB run is meant to settle are in README.md.
"""

from __future__ import annotations

import os
from time import perf_counter
from typing import Any, Optional

from azure.ai.projects import AIProjectClient
from azure.identity import AzureCliCredential, DefaultAzureCredential
from pydantic import ValidationError

from optionb.classification_output import ClassificationOutput
from optionb.contract import DOCUMENT_CHUNK_SIZE, RedactionConfigError, _text_chunks
from optionb.diagnose import diagnose
from optionb.output_floor import assert_output_clean
from optionb.tool_evidence import (
    SERVICE_DOCUMENTS_PER_REQUEST,
    ToolRedactionEvidence,
    verify_tool_redaction,
)


DEFAULT_TOOL_AGENT_NAME = "wab-case-intake-classifier-langtool"

# The confidence operating point from the build. A stand-in value there too; it is
# here only so the decision gate behaves the same way and the assessment's
# create-versus-no-case counts are comparable.
CONFIDENCE_THRESHOLD = 0.5

# The largest message that fits in ONE redaction document, and therefore the
# largest this shape handles with every guarantee intact.
SINGLE_DOCUMENT_LIMIT = DOCUMENT_CHUNK_SIZE

# Splitting a long email across documents works and its coverage is verified, but
# the service numbers entities PER DOCUMENT, so [PERSON-1] in the second block is
# a different person from [PERSON-1] in the first. Off by default: the email is
# refused and a person handles it. On the Zenon side, enabling it did not rescue
# long emails anyway; the agent dropped or mis-copied blocks on every run.
ALLOW_CHUNKED_ENV = "WAB_TOOL_REDACTION_ALLOW_CHUNKED"


def _credential():
    """AzureCliCredential by default; the full chain when asked.

    The default chain cannot reliably subprocess-invoke az on Windows, which is
    why the build pins the CLI credential off-pipeline. Set
    USE_DEFAULT_AZURE_CREDENTIAL=1 to use the chain instead, which is what a
    pipeline or a managed-identity host wants.
    """
    if os.environ.get("USE_DEFAULT_AZURE_CREDENTIAL") == "1":
        return DefaultAzureCredential()
    return AzureCliCredential(process_timeout=60)


def _require_env(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise RuntimeError(f"Environment variable '{name}' is not set.")
    return value


def _gateway_base_url(direct_base_url: str) -> Optional[str]:
    """The API Management route for the Foundry call, when one is configured.

    Mirrors src/integration/gateway.py from the build, including the one thing
    that broke on the Zenon side: THE GATEWAY REPLACES THE HOST AND THE PROJECT
    PATH, NOT THE INTERFACE PATH. The client library's base address ends with the
    segment that selects which surface on the project is being called, and
    dropping it sends the request to the project root, which answers "Missing
    required query parameter: api-version".

    Unset means the call goes direct and nothing is rewritten.
    """
    base = os.environ.get("AZURE_AI_GATEWAY_ENDPOINT", "").strip().rstrip("/")
    if not base:
        return None
    path = os.environ.get("AZURE_AI_GATEWAY_FOUNDRY_PATH", "foundry").strip().strip("/")
    if not path:
        return None
    tail = direct_base_url.rstrip("/")
    suffix = ""
    for candidate in ("/openai/v1", "/openai"):
        if tail.endswith(candidate):
            suffix = candidate
            break
    return f"{base}/{path}{suffix}"


def build_agent_input(subject: Optional[str], body_text: str) -> tuple[str, int]:
    """The message sent to the agent, and how many redaction blocks it carries.

    Raises RedactionConfigError when the message is too long for one document and
    splitting is not enabled, so the run fails closed BEFORE the model is called
    and no unredacted text leaves the Function.
    """
    required = f"Subject: {subject}\n\n{body_text}" if subject else body_text

    if len(required) <= SINGLE_DOCUMENT_LIMIT:
        return required, 1

    allowed = os.environ.get(ALLOW_CHUNKED_ENV, "").strip().casefold() in (
        "1",
        "true",
        "yes",
    )
    if not allowed:
        error = RedactionConfigError(
            f"This email is {len(required)} characters, above the "
            f"{SINGLE_DOCUMENT_LIMIT} that fit in one redaction document. Splitting "
            f"it costs placeholder identity, because the redaction service numbers "
            f"entities per document, so the email is not classified. Set "
            f"{ALLOW_CHUNKED_ENV}=1 to accept that trade."
        )
        # Named so the harness reports the size ceiling rather than falling back to
        # a generic cause. This is the most common refusal and the one a reader
        # most needs to recognise on sight, because it is a known limit rather
        # than something going wrong.
        error.check = "too_long_for_one_document"  # type: ignore[attr-defined]
        error.detail = f"{len(required)}chars/limit{SINGLE_DOCUMENT_LIMIT}"  # type: ignore[attr-defined]
        raise error

    chunks = [text for _, text in _text_chunks(required)]
    lines = [
        f"This email is supplied below in {len(chunks)} overlapping blocks, because "
        f"it is longer than one redaction document.",
        "",
        "Submit EVERY block, verbatim, as its own document. The blocks deliberately "
        "repeat text where they meet: do not remove the repetition, do not merge "
        "blocks, and do not leave a block out. The redaction service accepts at "
        f"most {SERVICE_DOCUMENTS_PER_REQUEST} documents per call, so make more than "
        "one call if there are more blocks than that.",
        "",
    ]
    for index, chunk in enumerate(chunks, start=1):
        lines.append(f"[BLOCK {index} OF {len(chunks)}]")
        lines.append(chunk)
        lines.append(f"[END BLOCK {index} OF {len(chunks)}]")
        lines.append("")
    return "\n".join(lines), len(chunks)


def _evidence_record(evidence: ToolRedactionEvidence) -> dict:
    """The redaction audit record. Counts and versions only, never content."""
    return {
        "tool_calls": evidence.tool_calls,
        "redaction_count": evidence.redaction_count,
        "category_counts": dict(evidence.category_counts),
        "model_version": evidence.model_version,
        "submitted_documents": evidence.submitted_documents,
        "estimated_billable_text_records": evidence.estimated_billable_text_records,
        "numbering_consistent": evidence.numbering_consistent,
    }


def make_client() -> Any:
    """The OpenAI-compatible client for the project, gateway-routed if configured."""
    endpoint = _require_env("AZURE_AI_PROJECT_ENDPOINT")
    project = AIProjectClient(endpoint=endpoint, credential=_credential())
    client = project.get_openai_client()
    routed = _gateway_base_url(str(client.base_url))
    if routed:
        client.base_url = routed if routed.endswith("/") else routed + "/"
    return client


def classify_email_via_tool_agent(
    subject: Optional[str] = None,
    body_text: str = "",
    correlation_id: Optional[str] = None,
    client: Any = None,
) -> dict:
    """Classify one email in a single call, verifying the redaction that happened.

    ``subject`` and ``body_text`` are the NORMALIZED, UNREDACTED text: under this
    shape the Function must send the real text, because the redaction happens on
    the far side of the call.

    Returns the classification plus a ``diagnostics`` block for the assessment.
    Raises on the fail-closed path, and every raise is a RedactionError subclass
    that the deployed spine already maps to its redaction-failed status:

      RedactionConfigError    the email is too long for this shape
      RedactionEvidenceError  the platform's record does not prove redaction
      RedactionServiceError   the redaction service errored inside the call
      OutputFloorError        the model's own text carries an identifier
    """
    agent_name = os.environ.get("AZURE_AI_TOOL_AGENT_NAME") or DEFAULT_TOOL_AGENT_NAME
    agent_version = os.environ.get("AZURE_AI_TOOL_AGENT_VERSION")

    # Raises before the client exists if the email cannot be handled.
    model_input, block_count = build_agent_input(subject, body_text)

    diagnostics: dict[str, Any] = {
        "agent_name": agent_name,
        "agent_version": agent_version,
        "input_characters": len(model_input),
        "blocks_supplied": block_count,
        "gateway_routed": bool(os.environ.get("AZURE_AI_GATEWAY_ENDPOINT", "").strip()),
    }

    if client is None:
        client = make_client()

    agent_reference: dict[str, str] = {"type": "agent_reference", "name": agent_name}
    if agent_version:
        agent_reference["version"] = agent_version

    started = perf_counter()
    try:
        completion = client.responses.create(
            input=[{"role": "user", "content": model_input, "type": "message"}],
            extra_body={"agent_reference": agent_reference},
        )
    except BaseException as exc:  # noqa: BLE001 - the failure IS a measurement
        diagnostics["elapsed_ms"] = (perf_counter() - started) * 1000.0
        diagnostics["diagnosis"] = diagnose(exc).as_dict()
        # Carried on the exception so the harness records the guardrail detail
        # even though the exception itself propagates untouched.
        setattr(exc, "optionb_diagnostics", diagnostics)
        raise
    elapsed_ms = (perf_counter() - started) * 1000.0
    diagnostics["elapsed_ms"] = elapsed_ms

    usage = getattr(completion, "usage", None)
    diagnostics["input_tokens"] = getattr(usage, "input_tokens", None)
    diagnostics["output_tokens"] = getattr(usage, "output_tokens", None)
    # The join key to the Foundry-side trace. Record it: this is how a reviewer
    # finds the turn-one prompt and confirms for themselves what it contained.
    diagnostics["response_id"] = getattr(completion, "id", None)
    diagnostics["response_status"] = getattr(completion, "status", None)
    diagnostics["output_item_types"] = [
        str(getattr(item, "type", "")) for item in (getattr(completion, "output", []) or [])
    ]
    # A content filter can also arrive as a finish reason rather than an
    # exception, in which case the call "succeeded" and produced nothing usable.
    diagnostics["incomplete_details"] = str(
        getattr(completion, "incomplete_details", None) or ""
    )

    # THE FLOOR. Before anything is read out of the response, prove the redaction
    # happened and covered this email.
    evidence = verify_tool_redaction(
        subject, body_text, getattr(completion, "output", []) or [], elapsed_ms=elapsed_ms
    )
    diagnostics["redaction"] = _evidence_record(evidence)

    raw_text = completion.output_text or ""
    try:
        parsed = ClassificationOutput.model_validate_json(raw_text)
    except ValidationError:
        parsed = None
    if parsed is None:
        raise RuntimeError(
            f"Agent returned no parsed structured output (output length {len(raw_text)})"
        )

    # THE SECOND FLOOR, on the output side, because the model read the email.
    report = assert_output_clean(
        parsed.description, parsed.reasoning, forbidden_values=evidence.detected_values
    )
    diagnostics["output_floor"] = {
        "checked_characters": report.checked_characters,
        "clean": report.clean,
    }

    proceed = parsed.confidence >= CONFIDENCE_THRESHOLD and parsed.is_actual_work
    return {
        "decision_gate": "create_case" if proceed else "no_case_branch",
        "category": parsed.category,
        "priority": parsed.priority,
        "description": parsed.description,
        "confidence": parsed.confidence,
        "reasoning": parsed.reasoning,
        "is_actual_work": parsed.is_actual_work,
        "diagnostics": diagnostics,
    }
