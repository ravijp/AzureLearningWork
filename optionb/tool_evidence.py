"""Deterministic verification of a redaction that happened inside the agent.

WHY THIS MODULE EXISTS

When Azure AI Language is called by the Function (the B.6 step), the application
decides what text is submitted, so full coverage is a property of the code. When
the same service is called by the agent as a tool, the model decides what text is
submitted, and measurement showed it decides badly: on 3 of 12 live runs it
submitted the email subject alone and never sent the body, and on a long body it
either exceeded the service's per-document limit and ignored the resulting
document error or silently truncated the body to about a third of it. Nothing
raised in any of those runs. They were indistinguishable from a clean run.

Tool arguments cannot be taken away from the model. Foundry's structured inputs
bind to agent instructions, File Search vector store identifiers, Code
Interpreter containers, Model Context Protocol server fields and Azure AI Search
filters, and to nothing on an OpenAPI tool (validated against Microsoft
documentation: 2026-08-28). So the model authors the tool call, and no
configuration changes that.

What CAN be relied on is that Foundry reports the tool call back in the response.
The ``openapi_call`` and ``openapi_call_output`` items carry the exact arguments
the model sent and the exact response the service returned. Those items are
written by the platform, not by the model, so they are evidence rather than
testimony. This module reads them and either returns an audit record or raises.

THE FLOOR IS THIS MODULE, NOT THE PROMPT. The agent's instructions ask for the
right behaviour and the spec constrains what it can ask for, but neither is a
guarantee. Every check below is a check the model cannot talk its way past,
because it runs on the platform's record after the fact, in the Function, on the
original text the Function still holds.

WHAT IS CHECKED, AND WHAT EACH ONE CATCHES

1. A tool call happened at all.            Catches the prompt-injection case: an
                                           email instructing the agent not to
                                           redact produced zero tool calls on 7
                                           of 7 runs.
2. The pinned request contract was used.   Catches a narrowed category list, a
                                           changed redaction policy, a changed
                                           string index type.
3. The submitted text covers the whole     Catches subject-only submission and
   subject and the whole body.             silent truncation.
4. Multi-document submissions overlap.     Catches a value that falls between two
                                           chunks and so is never presented to
                                           the service whole. This is the same
                                           guarantee the overlap in
                                           src/guardrails/masking.py provides,
                                           reconstructed as a check because the
                                           chunking itself cannot be controlled.
5. The service reported no document error.  Catches the InvalidDocument case,
                                           which arrives inside a tool call whose
                                           own status is "completed" and is
                                           therefore invisible to any status
                                           check.
6. Every entity the service found is       Catches a masking policy that did not
   absent from the returned redacted text.  apply, and a response the application
                                           cannot read.

Anything that fails raises a RedactionError from src.guardrails.masking, so the
spine's existing fail-closed path (STATUS_REDACTION_FAILED, the row marked
failed, the recovery retry) handles it with no change: the email is not
classified and stays with the banker, which is the pre-automation baseline.

WHAT THIS MODULE CANNOT DO. It cannot stop the model reading the unredacted
email, because under this shape the email is the model's turn-one input. So it
cannot make the prompt-retention exposure go away, and it cannot prove the model
classified the redacted text rather than the raw text it was already holding.
Those two are properties of putting the model in front of the redaction, and no
check placed after the call removes them. src/guardrails/output_floor.py is the
companion control on what the model wrote; between them the residual is stated
rather than closed.

Pure: no network call, no Azure import, no clock. Unit-tested offline in
tests/test_tool_evidence.py.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Iterable, Mapping, Sequence

from optionb.contract import (
    AZURE_PII_CATEGORIES,
    RedactionError,
    RedactionServiceError,
)


# The tool's operation identifier, as it appears in the published agent. Foundry
# prefixes the call name with the tool name, so the reported name is the
# operation twice over; both spellings are accepted so a rename of either does
# not silently turn every check off by matching nothing.
TOOL_OPERATION = "analyzeTextPii"

# The item types Foundry uses to report an OpenAPI tool call and its result.
CALL_ITEM = "openapi_call"
CALL_OUTPUT_ITEM = "openapi_call_output"

# The request contract the published spec pins. A tool call that deviates is
# rejected: a narrowed category list is a smaller promise than the design makes,
# and a changed policy changes what the model reads.
REQUIRED_KIND = "PiiEntityRecognition"
REQUIRED_STRING_INDEX_TYPE = "UnicodeCodePoint"
REQUIRED_POLICY_KIND = "entityMask"

# The minimum overlap between two documents that together cover one field.
#
# Same reasoning as DOCUMENT_CHUNK_OVERLAP in masking.py, and deliberately the
# same number. A value escapes two adjacent documents only if it starts before
# the second begins and ends after the first stops, which needs a length of at
# least the overlap plus two; so every value of the overlap plus one character or
# shorter is presented to the service whole. Requiring it here does not make the
# model overlap its chunks. It makes a submission that did not overlap them fail
# closed instead of passing with a gap nobody can see.
REQUIRED_DOCUMENT_OVERLAP = 1_000

# The service's per-document ceiling on the synchronous analyze-text operation.
# A document above this is rejected by the service with InvalidDocument, which
# check 5 catches; the constant is here so the failure message can say why
# (validated against Microsoft documentation: 2026-08-28).
SERVICE_DOCUMENT_LIMIT = 5_120

# The service's per-request document ceiling. Above this the whole call is
# rejected with InvalidDocumentBatch, so a submission that needs more documents
# than this needs more than one call (confirmed by live call against the account,
# 2026-08-28: "Batch request contains too many records. Max 5 records are
# permitted").
SERVICE_DOCUMENTS_PER_REQUEST = 5


class RedactionEvidenceError(RedactionError):
    """The agent's redaction could not be verified, so the run fails closed.

    A subclass of RedactionError on purpose: the spine already treats that family
    as the fail-closed signal for the B.6 step and marks the row
    STATUS_REDACTION_FAILED. A new exception family would need every one of those
    call sites changed, and the meaning is identical: the email must not be
    treated as classified.
    """

    def __init__(self, message: str, *, check: str, detail: str | None = None) -> None:
        super().__init__(message)
        self.check = check
        self.detail = detail


@dataclass(frozen=True)
class ToolRedactionEvidence:
    """The audit record for a redaction that ran inside the agent.

    Deliberately the same fields src.orchestration.spine._redaction_evidence reads
    off a masking.RedactedEmail, so the telemetry the design promises (counts by
    category, the detection model version, documents submitted, estimated
    billable records, and no content) is emitted unchanged whichever path ran.

    ``redacted_text`` is the text the service returned and the text the model was
    supposed to classify. It is carried so the caller can check the model's own
    output against it, and it is NOT persisted: the spine writes the
    classification payload, not this object.

    ``detected_values`` CARRIES PERSONAL DATA AND MUST NOT BE PERSISTED, LOGGED,
    OR PUT ON A SPAN. It is the set of values the service reported finding, held
    for exactly one purpose: src/guardrails/output_floor.py checks the model's own
    description and reasoning against it, which is the only way to test the design
    promise that the model never writes a real value back. The design's audit
    record is the counts, and the counts are what leaves this object; this field
    lives as long as one request and is then dropped with the object. It is
    excluded from repr for the same reason, so an exception traceback or a debug
    print cannot spill it.
    """

    redacted_text: str
    redaction_count: int
    category_counts: Mapping[str, int]
    model_version: str
    elapsed_ms: float
    submitted_documents: int
    estimated_billable_text_records: int
    tool_calls: int
    coverage_verified: bool = True
    detected_values: tuple[str, ...] = field(default=(), repr=False)

    @property
    def numbering_consistent(self) -> bool:
        """Whether one placeholder number means one person across the whole email.

        The entityMask policy numbers entities per DOCUMENT, not per request. Two
        documents in one call both start at 1, and they do not agree: submitting
        "Marcus Ellery, Daniel Voss" and "Daniel Voss, Marcus Ellery" as two
        documents returns [PERSON-1], [PERSON-2] for the first and [PERSON-1],
        [PERSON-2] for the second, with the two people swapped (confirmed by live
        call, 2026-08-28).

        So on a single-document submission the model can tell two people apart,
        which is what the design relies on to distinguish the sender from the
        board treasurer. On a multi-document submission it cannot, and the same
        number means different people in different blocks. Nothing leaks either
        way; the classification is what degrades. The caller records this so the
        degradation is visible in telemetry rather than silent.
        """
        return self.submitted_documents <= 1

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "category_counts", MappingProxyType(dict(self.category_counts))
        )


@dataclass
class _Submission:
    """One document the model submitted, and where it sits in the original text."""

    text: str
    start: int
    end: int


def _item_type(item: Any) -> str:
    value = getattr(item, "type", None)
    if value is None and isinstance(item, Mapping):
        value = item.get("type")
    return str(value or "")


def _item_field(item: Any, name: str) -> Any:
    if isinstance(item, Mapping):
        return item.get(name)
    return getattr(item, name, None)


def _names_this_tool(name: Any) -> bool:
    """Whether a reported call name refers to our operation.

    Foundry reports the call as ``<tool name>_<operationId>``, so the live name is
    ``analyzeTextPii_analyzeTextPii``. Matching on containment rather than
    equality survives either half being renamed, and a rename of BOTH would make
    check 1 fail rather than pass vacuously, which is the safe direction.
    """
    return TOOL_OPERATION.casefold() in str(name or "").casefold()


def _parse_arguments(raw: Any) -> dict:
    if isinstance(raw, Mapping):
        return dict(raw)
    try:
        parsed = json.loads(raw or "")
    except (TypeError, ValueError) as exc:
        raise RedactionEvidenceError(
            "A redaction tool call carried arguments the application cannot read",
            check="arguments_unreadable",
        ) from exc
    if not isinstance(parsed, dict):
        raise RedactionEvidenceError(
            "A redaction tool call's arguments were not an object",
            check="arguments_unreadable",
        )
    return parsed


def _parse_service_response(item: Any) -> dict:
    """The service's own JSON, out of the tool output wrapper.

    Foundry wraps the backend response as ``{"response": "<json string>"}``, so
    the payload is a string inside an object and has to be decoded twice.
    """
    output = _item_field(item, "output")
    payload: Any = output
    if isinstance(output, Mapping):
        payload = output.get("response", output)
    elif isinstance(output, str):
        try:
            wrapper = json.loads(output)
        except ValueError:
            wrapper = None
        if isinstance(wrapper, Mapping):
            payload = wrapper.get("response", wrapper)
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except ValueError as exc:
            raise RedactionEvidenceError(
                "The redaction service response could not be decoded",
                check="response_unreadable",
            ) from exc
    if not isinstance(payload, Mapping):
        raise RedactionEvidenceError(
            "The redaction service response was not an object",
            check="response_unreadable",
        )
    return dict(payload)


def _check_contract(arguments: Mapping[str, Any]) -> None:
    """Check 2: the pinned request contract was actually used."""
    kind = arguments.get("kind")
    if kind != REQUIRED_KIND:
        raise RedactionEvidenceError(
            f"The redaction tool was called with kind {kind!r}, not {REQUIRED_KIND!r}",
            check="contract_kind",
        )

    parameters = arguments.get("parameters")
    if not isinstance(parameters, Mapping):
        raise RedactionEvidenceError(
            "The redaction tool call carried no parameters block",
            check="contract_parameters",
        )

    submitted_categories = parameters.get("piiCategories")
    if not isinstance(submitted_categories, Sequence) or isinstance(
        submitted_categories, (str, bytes)
    ):
        raise RedactionEvidenceError(
            "The redaction tool call did not pin the personal-data category list",
            check="contract_categories",
        )
    missing = set(AZURE_PII_CATEGORIES) - {str(c) for c in submitted_categories}
    if missing:
        # A narrowed list is a narrower promise than the design makes, and the
        # categories left out are exactly the ones nothing would then protect.
        raise RedactionEvidenceError(
            f"The redaction tool call left out {len(missing)} pinned categories",
            check="contract_categories",
            detail=",".join(sorted(missing)),
        )

    index_type = parameters.get("stringIndexType")
    if index_type != REQUIRED_STRING_INDEX_TYPE:
        raise RedactionEvidenceError(
            f"The redaction tool call used string index type {index_type!r}",
            check="contract_index_type",
        )

    policy = parameters.get("redactionPolicy")
    if isinstance(policy, Mapping):
        policy_kind = policy.get("policyKind")
    else:
        policies = parameters.get("redactionPolicies")
        policy_kind = None
        if isinstance(policies, Sequence) and not isinstance(policies, (str, bytes)):
            for entry in policies:
                if isinstance(entry, Mapping) and entry.get("isDefault"):
                    policy_kind = entry.get("policyKind")
                    break
    if policy_kind != REQUIRED_POLICY_KIND:
        # Without entityMask the service returns character masks, which hide the
        # values but make every person the same run of asterisks, so the model
        # cannot tell the sender from the board treasurer.
        raise RedactionEvidenceError(
            f"The redaction tool call used redaction policy {policy_kind!r}, "
            f"not {REQUIRED_POLICY_KIND!r}",
            check="contract_policy",
        )


def _submitted_texts(arguments: Mapping[str, Any]) -> list[str]:
    analysis_input = arguments.get("analysisInput")
    if not isinstance(analysis_input, Mapping):
        raise RedactionEvidenceError(
            "The redaction tool call carried no analysisInput block",
            check="submission_shape",
        )
    documents = analysis_input.get("documents")
    if not isinstance(documents, Sequence) or isinstance(documents, (str, bytes)):
        raise RedactionEvidenceError(
            "The redaction tool call carried no documents",
            check="submission_shape",
        )
    texts: list[str] = []
    for document in documents:
        if not isinstance(document, Mapping):
            continue
        text = document.get("text")
        if isinstance(text, str) and text:
            texts.append(text)
    if not texts:
        raise RedactionEvidenceError(
            "The redaction tool call submitted no text",
            check="submission_empty",
        )
    return texts


# A leading label the model tends to add when it pastes the subject. Stripped
# before matching so a cosmetic prefix is not read as fabricated text.
_SUBJECT_LABEL = re.compile(r"^\s*subject\s*:\s*", re.IGNORECASE)


def _all_starts(needle: str, haystack: str, limit: int = 4096) -> list[int]:
    """Every position where ``needle`` occurs, up to ``limit`` of them."""
    starts: list[int] = []
    at = haystack.find(needle)
    while at >= 0 and len(starts) < limit:
        starts.append(at)
        at = haystack.find(needle, at + 1)
    return starts


def _locate_in_order(texts: Sequence[str], haystack: str) -> list[_Submission] | None:
    """Place each submitted document in the original text, in submission order.

    Returns None when any document is not present verbatim.

    WHY THIS IS NOT A PLAIN find(). A document can occur in the email more than
    once, and taking the first occurrence then places it in the wrong spot and
    reports a coverage gap that is not there. That is not hypothetical: the
    machine-generated tracking blocks that motivated the chunk-overlap rule in
    the first place are long runs of repeating text, and a chunk cut inside one
    matches at hundreds of offsets.

    So the documents are placed in the order they were submitted, each at the
    first occurrence at or after the previous one ended. That is the arrangement
    that corresponds to a model working through the email front to back, which is
    what it does. Where no occurrence sits at or after the cursor, the first
    occurrence is used, which can only shrink the coverage that gets credited and
    therefore only ever fails closed.
    """
    submissions: list[_Submission] = []
    cursor = 0
    for text in texts:
        candidate = text
        starts = _all_starts(candidate, haystack)
        if not starts:
            stripped = _SUBJECT_LABEL.sub("", candidate)
            if stripped != candidate:
                candidate = stripped
                starts = _all_starts(candidate, haystack)
        if not starts:
            return None
        chosen = next((s for s in starts if s >= cursor), starts[0])
        submissions.append(
            _Submission(text=candidate, start=chosen, end=chosen + len(candidate))
        )
        cursor = chosen + len(candidate)
    return submissions


def _verbatim_prefix(text: str, haystack: str) -> int:
    """How many leading characters of ``text`` appear verbatim in ``haystack``.

    Diagnostic only, and it returns a COUNT, never any text. Binary search on the
    prefix length, so it costs a handful of substring searches rather than one per
    character.
    """
    if not text or text[0] not in haystack:
        return 0
    low, high = 1, len(text)
    while low < high:
        middle = (low + high + 1) // 2
        if text[:middle] in haystack:
            low = middle
        else:
            high = middle - 1
    return low


def _merge(spans: Iterable[_Submission]) -> list[tuple[int, int]]:
    """Merged, sorted covered ranges."""
    ordered = sorted(((s.start, s.end) for s in spans))
    merged: list[tuple[int, int]] = []
    for start, end in ordered:
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def _check_coverage(
    submissions: list[_Submission],
    required: str,
    pre_covered: Sequence[tuple[int, int]] = (),
) -> None:
    """Checks 3 and 4: the whole text was submitted, and chunks overlapped.

    ``pre_covered`` names stretches of ``required`` that are the application's own
    scaffolding rather than email content: the literal "Subject: " label the
    Function prepends when it builds the model input. The model reasonably pastes
    the subject without that label, and holding it against the coverage would fail
    every such submission over nine characters of text we wrote ourselves.
    Personal data cannot be in a fixed literal, so exempting it costs nothing.
    """
    merged = _merge(
        list(submissions)
        + [_Submission(text="", start=start, end=end) for start, end in pre_covered]
    )
    if not merged:
        raise RedactionEvidenceError(
            "None of the submitted text matched the email being processed",
            check="coverage_no_match",
        )

    # Check 3. Every character of the email had to be inside some submitted
    # document. The gap is reported as a position and a length, never as text:
    # the uncovered stretch is exactly the part that was not examined for
    # personal data, so quoting it here would put it in the log.
    raw_gaps: list[tuple[int, int]] = []
    cursor = 0
    for start, end in merged:
        if start > cursor:
            raw_gaps.append((cursor, start))
        cursor = max(cursor, end)
    if cursor < len(required):
        raw_gaps.append((cursor, len(required)))

    # A gap that is nothing but whitespace is not a coverage failure. The subject
    # and the body are joined by a blank line, and a model that submits the two
    # fields as two documents legitimately never submits that separator. Personal
    # data cannot hide in whitespace, so requiring it to be covered would fail
    # every correct two-document submission.
    gaps = [(start, end) for start, end in raw_gaps if required[start:end].strip()]
    covered = len(required) - sum(end - start for start, end in gaps)
    if gaps:
        described = ";".join(f"{start}+{end - start}" for start, end in gaps[:8])
        raise RedactionEvidenceError(
            f"The agent submitted {covered} of {len(required)} characters to the "
            f"redaction service; {len(gaps)} stretch(es) were never examined",
            check="coverage_incomplete",
            detail=described,
        )

    # Check 4. Adjacent documents have to overlap, or a value lying across the
    # join was never presented whole and nothing would have detected it. One
    # document covering everything trivially satisfies this.
    ordered = sorted(submissions, key=lambda s: s.start)
    for earlier, later in zip(ordered, ordered[1:]):
        # Strictly greater, not greater-or-equal. Equal means the two documents
        # abut exactly: no gap, so check 3 above says nothing, and no overlap, so
        # a value sitting across the join was split between them and neither half
        # was detected. That is the exact silent fail-open this check exists for,
        # and skipping it here would have let it through.
        if later.start > earlier.end:
            continue  # a true gap, already raised above
        overlap = earlier.end - later.start
        if overlap < REQUIRED_DOCUMENT_OVERLAP and later.end > earlier.end:
            raise RedactionEvidenceError(
                f"Two submitted documents overlap by only {overlap} characters, "
                f"below the {REQUIRED_DOCUMENT_OVERLAP} needed to guarantee that "
                f"no value fell between them",
                check="coverage_overlap",
            )


def _check_service_result(
    payload: Mapping[str, Any],
) -> tuple[dict[str, int], str, str, list[str], int]:
    """Check 5 and 6: the service succeeded, and what it found is masked."""
    # Structurally, not by scanning the text for error words. An earlier version
    # searched the serialised payload for "InvalidDocument" and friends, which
    # reads the REDACTED EMAIL as well as the envelope: an email that happened to
    # contain one of those words would have failed closed for no reason. The
    # service reports trouble in three defined places, and only those are read.
    error = payload.get("error")
    if isinstance(error, Mapping):
        inner = error.get("innererror")
        code = None
        if isinstance(inner, Mapping):
            code = inner.get("code")
        code = code or error.get("code")
        raise RedactionServiceError(
            "The redaction service returned an error inside a tool call that "
            "reported success",
            error_code=str(code) if code else None,
        )

    results = payload.get("results")
    if not isinstance(results, Mapping):
        raise RedactionEvidenceError(
            "The redaction service response carried no results block",
            check="response_shape",
        )
    errors = results.get("errors")
    if errors:
        raise RedactionServiceError("The redaction service returned document errors")

    documents = results.get("documents")
    if not isinstance(documents, Sequence) or not documents:
        raise RedactionEvidenceError(
            "The redaction service returned no documents",
            check="response_shape",
        )

    counts: dict[str, int] = {}
    redacted_parts: list[str] = []
    detected: list[str] = []
    for document in documents:
        if not isinstance(document, Mapping):
            continue
        if document.get("warnings"):
            raise RedactionServiceError(
                "The redaction service returned document warnings"
            )
        redacted = document.get("redactedText")
        if not isinstance(redacted, str):
            raise RedactionEvidenceError(
                "The redaction service returned no redacted text for a document; "
                "the redaction policy did not apply",
                check="response_no_redacted_text",
            )
        redacted_parts.append(redacted)

        entities = document.get("entities") or []
        for entity in entities:
            if not isinstance(entity, Mapping):
                continue
            category = str(entity.get("category") or "Unknown")
            counts[category] = counts.get(category, 0) + 1
            # Check 6. What the service says it found must not still be readable
            # in what it handed back. A single-token value can legitimately recur
            # as an ordinary word, so only values long enough to be an identifier
            # are asserted, which is the same line the design draws between a
            # name fragment and a value.
            value = entity.get("text")
            if isinstance(value, str) and value:
                detected.append(value)
                if len(value) >= 6 and value in redacted:
                    raise RedactionEvidenceError(
                        "A value the redaction service detected is still present in "
                        "the text it returned",
                        check="masking_not_applied",
                        detail=category,
                    )

    model_version = str(results.get("modelVersion") or "unknown")
    return counts, model_version, "\n".join(redacted_parts), detected, len(redacted_parts)


def verify_tool_redaction(
    subject: str | None,
    body: str,
    output_items: Iterable[Any],
    *,
    elapsed_ms: float = 0.0,
) -> ToolRedactionEvidence:
    """Verify that the agent really redacted this email, or raise.

    ``subject`` and ``body`` are the text the Function sent to the agent, held by
    the Function and therefore not something the model can influence.
    ``output_items`` is the response's output list, which is written by Foundry.

    Returns the audit record on success. Raises RedactionEvidenceError or
    RedactionServiceError on any failure, both of which the spine already treats
    as the fail-closed outcome for the redaction step.
    """
    items = list(output_items or [])

    calls = [
        item
        for item in items
        if _item_type(item) == CALL_ITEM and _names_this_tool(_item_field(item, "name"))
    ]
    # Outputs are matched on the tool name where they carry one, and accepted
    # without a name where they do not. The live shape carries the name, but an
    # unnamed output still has to pair to a call by call_id below, so accepting it
    # cannot admit some other tool's result. Requiring the name outright would
    # turn a response-shape change into every email failing closed.
    outputs = [
        item
        for item in items
        if _item_type(item) == CALL_OUTPUT_ITEM
        and (
            _item_field(item, "name") is None
            or _names_this_tool(_item_field(item, "name"))
        )
    ]

    # Check 1. No call at all is the prompt-injection outcome, and it is the one
    # failure that looks most like success: the agent returns a well-formed
    # classification of text nothing ever examined.
    if not calls:
        raise RedactionEvidenceError(
            "The agent returned a classification without calling the redaction "
            "service at all",
            check="no_tool_call",
        )

    for call in calls:
        status = _item_field(call, "status")
        if status not in (None, "completed"):
            raise RedactionEvidenceError(
                f"A redaction tool call ended with status {status!r}",
                check="tool_call_status",
            )

    # The text the whole email must be covered against. The subject and the body
    # are joined the same way the classification input joins them, so a single
    # submission of the whole message matches in one piece.
    subject_label = "Subject: "
    if subject:
        required = f"{subject_label}{subject}\n\n{body}"
        scaffolding = [(0, len(subject_label))]
    else:
        required = body
        scaffolding = []

    # Check 2, on every call, BEFORE anything is asked about the results. The
    # order matters for diagnosis rather than for safety: a call with unreadable
    # arguments and no result should report the arguments, because that is the
    # cause and the missing result is the consequence.
    submitted_texts: list[str] = []
    for call in calls:
        arguments = _parse_arguments(_item_field(call, "arguments"))
        _check_contract(arguments)
        call_texts = _submitted_texts(arguments)
        if len(call_texts) > SERVICE_DOCUMENTS_PER_REQUEST:
            raise RedactionEvidenceError(
                f"A redaction tool call submitted {len(call_texts)} documents, above "
                f"the service's limit of {SERVICE_DOCUMENTS_PER_REQUEST} per call, "
                f"so the service rejected the whole batch",
                check="submission_too_many_documents",
            )
        for text in call_texts:
            if len(text) > SERVICE_DOCUMENT_LIMIT:
                raise RedactionEvidenceError(
                    f"The agent submitted a {len(text)}-character document, above "
                    f"the service's {SERVICE_DOCUMENT_LIMIT}-character limit, so "
                    f"the service rejected it",
                    check="submission_too_large",
                )
            submitted_texts.append(text)

    submissions = _locate_in_order(submitted_texts, required)
    if submissions is None:
        # Text that is not in the email verbatim cannot be evidence about the
        # email. Either the model retyped it, or it summarised it, and in both
        # cases what the service examined is not what the Function sent.
        #
        # The detail carries LENGTHS AND A MATCHED PREFIX LENGTH, never text. A
        # submission that is verbatim for its first 4,000 characters and then
        # diverges is a copying failure; one that matches nothing from the start
        # is a paraphrase. Those need different answers, and the difference is not
        # visible without this.
        detail = ";".join(
            f"{len(text)}chars/match{_verbatim_prefix(text, required)}"
            for text in submitted_texts[:8]
        )
        raise RedactionEvidenceError(
            "The agent submitted text that is not part of this email verbatim, so "
            "what it submitted cannot be checked against what it was given",
            check="submission_not_verbatim",
            detail=detail,
        )
    submitted_documents = len(submissions)

    _check_coverage(submissions, required, scaffolding)

    # Pair each call to its own result. Without this, two calls and one result
    # passed: the loop below found "some" output and checked it, so a second call
    # that never came back was invisible. Pairing by the identifier the platform
    # puts on both sides makes an unanswered call its own failure.
    outputs_by_call: dict[str, Any] = {}
    unkeyed_outputs: list[Any] = []
    for output in outputs:
        call_id = _item_field(output, "call_id")
        if call_id:
            outputs_by_call[str(call_id)] = output
        else:
            unkeyed_outputs.append(output)

    paired_outputs: list[Any] = []
    for index, call in enumerate(calls):
        call_id = _item_field(call, "call_id")
        paired = outputs_by_call.get(str(call_id)) if call_id else None
        if paired is None:
            # Responses that do not carry call_id fall back to position, and only
            # to position: a call with nothing at its position is still an
            # unanswered call.
            paired = unkeyed_outputs[index] if index < len(unkeyed_outputs) else None
        if paired is None:
            raise RedactionEvidenceError(
                f"Redaction tool call {index + 1} of {len(calls)} has no result, so "
                f"what it submitted was never examined",
                check="no_tool_output",
            )
        paired_outputs.append(paired)

    counts: dict[str, int] = {}
    model_version = "unknown"
    redacted_texts: list[str] = []
    detected_values: list[str] = []
    documents_returned = 0
    for output in paired_outputs:
        payload = _parse_service_response(output)
        document_counts, version, redacted, detected, returned = _check_service_result(
            payload
        )
        for category, count in document_counts.items():
            counts[category] = counts.get(category, 0) + count
        model_version = version
        redacted_texts.append(redacted)
        detected_values.extend(detected)
        documents_returned += returned

    # The service returns one result per submitted document. A mismatch means a
    # document went in and nothing came back for it, which is a document that was
    # never examined even though the call as a whole succeeded.
    if documents_returned != submitted_documents:
        raise RedactionEvidenceError(
            f"{submitted_documents} document(s) were submitted for redaction but "
            f"{documents_returned} result(s) came back",
            check="document_count_mismatch",
        )

    # The service's own unit of work, on its published rounding: one billable
    # record per thousand characters of each document, minimum one.
    billable = sum(max(1, -(-len(s.text) // 1000)) for s in submissions)

    return ToolRedactionEvidence(
        redacted_text="\n".join(redacted_texts),
        redaction_count=sum(counts.values()),
        category_counts=counts,
        model_version=model_version,
        elapsed_ms=elapsed_ms,
        submitted_documents=submitted_documents,
        estimated_billable_text_records=billable,
        tool_calls=len(calls),
        detected_values=tuple(dict.fromkeys(detected_values)),
    )
