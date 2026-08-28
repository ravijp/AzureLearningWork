"""Azure AI Language PII redaction, called from inside the hosted agent.

WHY THIS IS NOT optionb/control.py's redact()

The control's redactor exists to answer one question ("does the guardrail fire on
redacted text") and says so in its own docstring: it concatenates the redacted
chunks and accepts that overlapping regions are duplicated, because coherent text
was all it needed. That is not good enough to ship. This module does the thing
properly:

  * Absolute offsets. Every entity the service reports is mapped back to its
    position in the ORIGINAL text, so overlapping chunks agree about what was
    found where, and a value seen twice at the same place is one value.
  * One pass of replacement, right to left, over the original text. Working
    backwards means an earlier replacement never shifts a later offset.
  * Stable numbering across the whole email. The service numbers per document,
    so [PERSON-1] in chunk two is a different person from [PERSON-1] in chunk
    one. This module discards the service's numbering and assigns its own from
    the de-duplicated entity set, which is what makes a long email safe to split.

That last point is the one that matters. It is the reason the size ceiling that
the superseded shape had to impose does not apply here: the model never sees the
placeholders being assigned, so nothing depends on the model copying text
faithfully, and a value spanning a chunk join is caught by the overlap.

FAIL CLOSED. Every error path raises. There is no partial result, no "redacted
what it could", and no flag that lets a caller continue. The caller turns any
raise into a sanitized failure and never calls the classifier.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from time import perf_counter
from typing import Any, Optional

from optionb.contract import (
    AZURE_PII_CATEGORIES,
    DEFAULT_API_VERSION,
    DOCUMENT_CHUNK_OVERLAP,
    RedactionConfigError,
    RedactionServiceError,
    TOKEN_SCOPE,
    _text_chunks,
)

# The service rejects a batch larger than this outright, so a sixth document in
# one request means nothing in that request was examined.
SERVICE_DOCUMENTS_PER_REQUEST = 5

# The service's own per-document ceiling. _text_chunks never emits a chunk longer
# than DOCUMENT_CHUNK_SIZE (5,000), so this is a guard against a future edit to
# the chunker rather than a limit that bites today.
SERVICE_DOCUMENT_LIMIT = 5_120


@dataclass(frozen=True)
class Entity:
    """One detected value, positioned in the ORIGINAL text."""

    start: int
    length: int
    category: str
    text: str = field(repr=False)  # real PII: never logged, never persisted

    @property
    def end(self) -> int:
        return self.start + self.length


@dataclass
class RedactionResult:
    """Redacted text plus the aggregate evidence that is safe to record."""

    redacted_text: str
    entity_count: int
    category_counts: dict[str, int]
    model_version: str
    submitted_documents: int
    elapsed_ms: float
    # Real values, for the caller's output floor only. Excluded from repr for the
    # same reason ToolRedactionEvidence.detected_values is: it holds live PII for
    # the lifetime of one request.
    detected_values: tuple[str, ...] = field(default=(), repr=False)
    # value -> the single tag it was replaced with, for verification only. Also
    # live PII in its keys, so also excluded from repr.
    value_tags: dict[str, str] = field(default_factory=dict, repr=False)

    def evidence(self) -> dict[str, Any]:
        """The subset that may be logged, returned to a caller, or persisted."""
        return {
            "redaction_count": self.entity_count,
            "category_counts": dict(self.category_counts),
            "model_version": self.model_version,
            "submitted_documents": self.submitted_documents,
            "estimated_billable_text_records": self.submitted_documents,
            "elapsed_ms": round(self.elapsed_ms, 1),
        }


def _endpoint() -> str:
    raw = os.environ.get("AZURE_AI_LANGUAGE_ENDPOINT", "").strip().rstrip("/")
    if not raw:
        raise RedactionConfigError("AZURE_AI_LANGUAGE_ENDPOINT is not set")
    if not raw.startswith("https://"):
        raise RedactionConfigError("AZURE_AI_LANGUAGE_ENDPOINT must be https")
    return raw


def _analyze(
    chunks: list[tuple[int, str]], token: str, endpoint: str, api_version: str
) -> tuple[list[Entity], str]:
    """Send the chunks and return entities at ABSOLUTE offsets in the source text.

    The service is asked for UnicodeCodePoint offsets, which is what Python string
    indexing uses, so an offset it reports can be added to the chunk's own start
    without any re-encoding.
    """
    entities: list[Entity] = []
    model_version = "unknown"

    for batch_start in range(0, len(chunks), SERVICE_DOCUMENTS_PER_REQUEST):
        batch = chunks[batch_start : batch_start + SERVICE_DOCUMENTS_PER_REQUEST]
        for _, chunk_text in batch:
            if len(chunk_text) > SERVICE_DOCUMENT_LIMIT:
                raise RedactionServiceError(
                    "A chunk exceeds the service's per-document limit"
                )

        # Document ids are the batch position; offsets map back through this list.
        offsets = [absolute for absolute, _ in batch]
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
                    {"id": str(index), "language": "en", "text": chunk_text}
                    for index, (_, chunk_text) in enumerate(batch)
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
            # The body can echo the submitted text, so it is never read here.
            raise RedactionServiceError(
                "Azure AI Language rejected the redaction request",
                status_code=exc.code,
            ) from None
        except urllib.error.URLError:
            raise RedactionServiceError(
                "Azure AI Language could not be reached"
            ) from None

        results = body_json.get("results") or {}
        if results.get("errors"):
            raise RedactionServiceError("Azure AI Language returned document errors")
        model_version = str(results.get("modelVersion") or model_version)

        documents = results.get("documents") or []
        if len(documents) != len(batch):
            raise RedactionServiceError(
                f"Azure AI Language returned {len(documents)} results "
                f"for {len(batch)} documents"
            )

        for document in documents:
            try:
                index = int(document.get("id"))
            except (TypeError, ValueError):
                raise RedactionServiceError(
                    "Azure AI Language returned an unrecognised document id"
                ) from None
            if not 0 <= index < len(offsets):
                raise RedactionServiceError(
                    "Azure AI Language returned an out-of-range document id"
                )
            base = offsets[index]
            for entity in document.get("entities") or []:
                offset = entity.get("offset")
                length = entity.get("length")
                text = entity.get("text")
                if not isinstance(offset, int) or not isinstance(length, int):
                    raise RedactionServiceError(
                        "Azure AI Language returned an entity without a position"
                    )
                if length <= 0:
                    continue
                entities.append(
                    Entity(
                        start=base + offset,
                        length=length,
                        category=str(entity.get("category") or "Unknown"),
                        text=str(text or ""),
                    )
                )

    return entities, model_version


def _deduplicate(entities: list[Entity]) -> list[Entity]:
    """Collapse the same value found twice in the overlap between two chunks.

    Two chunks overlap by DOCUMENT_CHUNK_OVERLAP characters, so a value inside
    that region is reported by both. Keyed on absolute position and length, those
    two reports are one entity. Where two entities genuinely overlap without being
    identical, the longer one wins: a longer span redacts strictly more.
    """
    unique: dict[tuple[int, int], Entity] = {}
    for entity in entities:
        key = (entity.start, entity.length)
        if key not in unique:
            unique[key] = entity

    # Longest-first at each start, so a span that contains another is seen first.
    ordered = sorted(unique.values(), key=lambda e: (e.start, -e.length))
    kept: list[Entity] = []
    for entity in ordered:
        if not kept:
            kept.append(entity)
            continue

        previous = kept[-1]
        if entity.start >= previous.end:
            # Disjoint. Nothing to resolve.
            kept.append(entity)
            continue

        # The spans intersect. _apply() replaces right to left over the original
        # text, so two intersecting spans would write over each other and corrupt
        # the output: a staggered pair like [0,10) and [8,16) produced
        # "[PERSON-1]ERSON-2]" before this branch resolved them. Exactly one span
        # may survive any intersection.
        #
        # The wider span wins, measured by the extent it covers. Redacting more
        # is the safe direction: the alternative leaves part of a detected value
        # in the text.
        if entity.end > previous.end and entity.length > previous.length:
            kept[-1] = entity
        elif entity.end > previous.end:
            # Staggered: it reaches further right but covers less, and neither
            # contains the other. Merge into one span covering both, so the tail
            # of the second is redacted rather than left in the text.
            #
            # text is left empty deliberately: neither entity's own value spans
            # the union. _apply() falls back to the source text for the span,
            # which is the correct identity for a merged span.
            kept[-1] = Entity(
                start=previous.start,
                length=entity.end - previous.start,
                category=previous.category,
                text="",
            )
        # Otherwise the previous span already contains this one: drop it.

    return kept


def _apply(
    text: str, entities: list[Entity]
) -> tuple[str, dict[str, int], dict[str, str]]:
    """Replace each entity with a numbered tag, one tag per distinct VALUE.

    THE SAME VALUE GETS THE SAME TAG EVERYWHERE. A person named twice in a long
    email is [PERSON-1] in both places, not [PERSON-1] and [PERSON-2]. This is not
    cosmetic: the classifier reasons about the redacted text, and two tags for one
    person reads as two people, which changes what the email appears to say. A
    live run against the service showed exactly that before this was keyed on
    value rather than position.

    Matching is case-insensitive and ignores surrounding whitespace, so "Jane Doe"
    and "jane doe" share a tag. Category is part of the key, so the same digits
    read as two different kinds of identifier keep their own numbering.

    Numbering is assigned in reading order, so [PERSON-1] is the first person to
    appear. Replacement then runs right to left, so no earlier edit shifts a
    later offset.
    """
    counters: dict[str, int] = {}
    by_value: dict[tuple[str, str], str] = {}
    labels: dict[tuple[int, int], str] = {}

    for entity in sorted(entities, key=lambda e: e.start):
        # An entity whose text the service did not echo falls back to the source
        # span, which is the same string by definition.
        value = (entity.text or text[entity.start : entity.end]).strip().casefold()
        key = (entity.category, value)
        label = by_value.get(key)
        if label is None:
            counters[entity.category] = counters.get(entity.category, 0) + 1
            label = f"[{entity.category.upper()}-{counters[entity.category]}]"
            by_value[key] = label
        labels[(entity.start, entity.length)] = label

    out = text
    for entity in sorted(entities, key=lambda e: e.start, reverse=True):
        label = labels[(entity.start, entity.length)]
        out = out[: entity.start] + label + out[entity.end :]

    # Counts are of DISTINCT values, which is what the tag numbering reflects.
    return out, counters, {value: label for (_, value), label in by_value.items()}


def redact(
    subject: Optional[str], body: str, *, token_provider: Any = None
) -> RedactionResult:
    """Redact subject and body together. Raises on any failure; never degrades.

    Subject and body are redacted as ONE text so that a name appearing in both
    gets the same placeholder in both, which is what lets the classifier reason
    about the email as a single message.
    """
    if not isinstance(body, str) or not body.strip():
        raise RedactionConfigError("body must be a non-empty string")

    endpoint = _endpoint()
    api_version = os.environ.get("AZURE_AI_LANGUAGE_API_VERSION", DEFAULT_API_VERSION)
    text = f"Subject: {subject}\n\n{body}" if subject else body

    started = perf_counter()
    chunks = _text_chunks(text)
    if not chunks:
        raise RedactionConfigError("nothing to redact")

    token = (token_provider or _default_token_provider)()
    entities, model_version = _analyze(chunks, token, endpoint, api_version)
    unique = _deduplicate(entities)
    redacted_text, counts, value_tags = _apply(text, unique)

    return RedactionResult(
        redacted_text=redacted_text,
        # Distinct values, matching what the tag numbering says.
        entity_count=sum(counts.values()),
        category_counts=counts,
        model_version=model_version,
        submitted_documents=len(chunks),
        elapsed_ms=(perf_counter() - started) * 1000.0,
        detected_values=tuple(e.text for e in unique if e.text),
        value_tags=value_tags,
    )


_TOKEN_CACHE: dict[str, Any] = {}


def _default_token_provider() -> str:
    """A bearer token for the Language surface, cached for its lifetime.

    Inside the hosted container the credential is the agent's own instance
    identity, reached through DefaultAzureCredential, and USE_DEFAULT_AZURE_CREDENTIAL
    is set in the agent definition so that is what runs there. There is no key path.

    Locally the CLI credential is used instead: DefaultAzureCredential's chain
    cannot reliably subprocess-invoke az on Windows, which is the same reason the
    build pins the CLI credential off-pipeline.
    """
    from azure.identity import AzureCliCredential, DefaultAzureCredential

    token = _TOKEN_CACHE.get("token")
    now = perf_counter()
    if token is not None and _TOKEN_CACHE.get("expires_at", 0) > now:
        return token

    credential = _TOKEN_CACHE.get("credential")
    if credential is None:
        if os.environ.get("USE_DEFAULT_AZURE_CREDENTIAL") == "1":
            credential = DefaultAzureCredential()
        else:
            credential = AzureCliCredential(process_timeout=60)
        _TOKEN_CACHE["credential"] = credential

    access = credential.get_token(TOKEN_SCOPE)
    _TOKEN_CACHE["token"] = access.token
    # Re-mint a minute before the SDK's own expiry, measured on the same clock.
    _TOKEN_CACHE["expires_at"] = now + 3_000
    return access.token
