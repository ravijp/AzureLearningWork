"""The pieces this package shares with the Zenon-side build, copied verbatim.

WHY THIS FILE EXISTS. On the Zenon side these symbols live in
src/guardrails/masking.py, which is a 23-kilobyte module that also carries the
whole application-side redaction implementation. This assessment package does not
need that implementation, so the shared constants, the exception family and the
chunker are lifted here and nothing else is. tool_evidence.py and
output_floor.py are otherwise byte-for-byte the modules from the build, with only
their import line changed, so a finding here is a finding about the same code.

If any value here is changed, the assessment stops being comparable to the
measurements taken on the Zenon side. Treat it as fixed.

Source of truth: src/guardrails/masking.py on branch explore/language-single-call
of the wab_north_star_design repository.
"""

from __future__ import annotations


# The seventeen personal-data categories the design pins and sends to the service
# on every call, so the service narrows to this list rather than returning
# whatever it happens to recognise. All seventeen validated against Microsoft
# documentation: 2026-08-20.
AZURE_PII_CATEGORIES = (
    "Person",
    "PhoneNumber",
    "Address",
    "Email",
    "IPAddress",
    "Age",
    "ABARoutingNumber",
    "CreditCardNumber",
    "InternationalBankingAccountNumber",
    "USBankAccountNumber",
    "EUDebitCardNumber",
    "CABankAccountNumber",
    "AUBankAccountNumber",
    "USSocialSecurityNumber",
    "USDriversLicenseNumber",
    "USIndividualTaxpayerIdentification",
    "USUKPassportNumber",
)

# The service's stable API version.
DEFAULT_API_VERSION = "2026-05-01"

# The token scope for the Language surface on a multi-service Foundry account.
# NOT the same audience the Foundry project agent surface accepts, which is
# https://ai.azure.com and refuses this one outright.
TOKEN_SCOPE = "https://cognitiveservices.azure.com/.default"

DOCUMENT_CHUNK_SIZE = 5_000

# Consecutive chunks overlap by this much. A value escapes two adjacent chunks
# only if it starts before the next begins and ends after this one stops, which
# needs a length of at least the overlap plus two; so every value of the overlap
# plus one character or shorter is presented to the service whole, for any text
# and at any position.
DOCUMENT_CHUNK_OVERLAP = 1_000


class RedactionError(RuntimeError):
    """Base error that prevents unredacted content from reaching Foundry."""


class RedactionConfigError(RedactionError):
    """Redaction configuration is missing or invalid."""


class RedactionAuthenticationError(RedactionError):
    """Azure authentication failed."""


class RedactionServiceError(RedactionError):
    """Azure AI Language could not safely complete redaction."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        error_code: str | None = None,
        request_id: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error_code = error_code
        self.request_id = request_id


def _text_chunks(text: str) -> list[tuple[int, str]]:
    """Split ``text`` into overlapping chunks, cutting at whitespace where it can.

    Copied verbatim from the build. Returns (absolute start offset, chunk text).
    """
    chunks: list[tuple[int, str]] = []
    start = 0
    while start < len(text):
        end = min(start + DOCUMENT_CHUNK_SIZE, len(text))
        if end < len(text):
            boundary = max(text.rfind("\n", start, end), text.rfind(" ", start, end))
            if boundary >= start + DOCUMENT_CHUNK_SIZE // 2:
                end = boundary + 1
        chunks.append((start, text[start:end]))
        if end >= len(text):
            break
        # Step back so the next chunk re-reads the tail of this one. max() keeps
        # forward progress if a chunk ever comes out shorter than the overlap.
        start = max(start + 1, end - DOCUMENT_CHUNK_OVERLAP)
    return chunks
