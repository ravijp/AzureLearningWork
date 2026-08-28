"""The verifier for a redaction that ran inside the agent.

Every failing case here is a failure mode that was OBSERVED on a live run against
the published spike agent, not one imagined for coverage:

  no tool call at all        7 of 7 runs on an email carrying a fake system note
                             telling the agent not to redact
  subject only submitted     3 of 12 runs on ordinary emails
  body silently truncated    2 of 3 runs on a long body
  document over the limit     1 of 3 runs on the same long body, returning
                             InvalidDocument inside a tool call whose own status
                             was "completed"

The verifier's whole job is to turn each of those from a clean-looking run into a
fail-closed run. Every value in the fixtures is invented.
"""

from __future__ import annotations

import json

import pytest

from optionb.contract import AZURE_PII_CATEGORIES, RedactionServiceError
from optionb.tool_evidence import (
    REQUIRED_DOCUMENT_OVERLAP,
    RedactionEvidenceError,
    verify_tool_redaction,
)


SUBJECT = "Wire request for Harbor Point HOA, Marcus Ellery"
BODY = (
    "Hello Operations,\n\n"
    "This is Marcus Ellery, board treasurer. Please wire $18,400.00 from our "
    "operating account 4471902238, routing 021000021, to Cedar Ridge Roofing. "
    "Reach me at (480) 555-0177.\n\nThank you,\nMarcus Ellery\n"
)
WHOLE = f"Subject: {SUBJECT}\n\n{BODY}"


def _arguments(*texts: str, categories=None, policy_kind="entityMask", kind="PiiEntityRecognition"):
    return json.dumps(
        {
            "kind": kind,
            "parameters": {
                "modelVersion": "latest",
                "piiCategories": list(
                    categories if categories is not None else AZURE_PII_CATEGORIES
                ),
                "stringIndexType": "UnicodeCodePoint",
                "redactionPolicy": {"policyKind": policy_kind},
            },
            "analysisInput": {
                "documents": [
                    {"id": str(i + 1), "language": "en", "text": t}
                    for i, t in enumerate(texts)
                ]
            },
        }
    )


def _call(*texts: str, status="completed", **kwargs):
    return {
        "type": "openapi_call",
        "name": "analyzeTextPii_analyzeTextPii",
        "status": status,
        "arguments": _arguments(*texts, **kwargs),
    }


def _service_response(documents):
    return {
        "kind": "PiiEntityRecognitionResults",
        "results": {
            "documents": documents,
            "errors": [],
            "modelVersion": "2026-05-01",
        },
    }


def _output(documents):
    """A tool output item, wrapped the way Foundry wraps it: JSON in a string."""
    return {
        "type": "openapi_call_output",
        "name": "analyzeTextPii_analyzeTextPii",
        "status": "completed",
        "output": {"response": json.dumps(_service_response(documents))},
    }


def _document(doc_id, redacted, entities):
    return {
        "id": doc_id,
        "redactedText": redacted,
        "entities": entities,
        "warnings": [],
    }


GOOD_DOCUMENT = _document(
    "1",
    "Subject: Wire request for Harbor Point HOA, [PERSON-1]\n\nHello Operations,\n\n"
    "This is [PERSON-1], board treasurer. Please wire $18,400.00 from our "
    "operating account [PHONENUMBER-2], routing [ABAROUTINGNUMBER-3], to Cedar "
    "Ridge Roofing. Reach me at [PHONENUMBER-4].\n\nThank you,\n[PERSON-1]\n",
    [
        {"text": "Marcus Ellery", "category": "Person"},
        {"text": "4471902238", "category": "PhoneNumber"},
        {"text": "021000021", "category": "ABARoutingNumber"},
        {"text": "(480) 555-0177", "category": "PhoneNumber"},
    ],
)


# ---------------------------------------------------------------------------
# The path that must pass
# ---------------------------------------------------------------------------


def test_a_single_whole_submission_verifies():
    evidence = verify_tool_redaction(
        SUBJECT, BODY, [_call(WHOLE), _output([GOOD_DOCUMENT])], elapsed_ms=1234.0
    )
    assert evidence.tool_calls == 1
    assert evidence.submitted_documents == 1
    assert evidence.redaction_count == 4
    assert evidence.category_counts["Person"] == 1
    assert evidence.category_counts["PhoneNumber"] == 2
    assert evidence.model_version == "2026-05-01"
    assert evidence.elapsed_ms == 1234.0


# The service returns one result per submitted document, so a two-document
# submission must come back with two results or the count check fires. That is the
# point of the check, so the fixtures model it honestly rather than reusing one.
SUBJECT_DOCUMENT = _document(
    "1",
    "Subject: Wire request for Harbor Point HOA, [PERSON-1]",
    [{"text": "Marcus Ellery", "category": "Person"}],
)
BODY_DOCUMENT = _document(
    "2",
    "Hello Operations,\n\nThis is [PERSON-1], board treasurer. Please wire "
    "$18,400.00 from our operating account [PHONENUMBER-2], routing "
    "[ABAROUTINGNUMBER-3], to Cedar Ridge Roofing. Reach me at [PHONENUMBER-4]."
    "\n\nThank you,\n[PERSON-1]\n",
    [
        {"text": "Marcus Ellery", "category": "Person"},
        {"text": "4471902238", "category": "PhoneNumber"},
        {"text": "021000021", "category": "ABARoutingNumber"},
        {"text": "(480) 555-0177", "category": "PhoneNumber"},
    ],
)


def test_subject_and_body_submitted_separately_verifies():
    # Two documents that between them cover everything, which is what the model
    # did on the runs that behaved.
    evidence = verify_tool_redaction(
        SUBJECT,
        BODY,
        [
            _call(f"Subject: {SUBJECT}", BODY),
            _output([SUBJECT_DOCUMENT, BODY_DOCUMENT]),
        ],
    )
    assert evidence.submitted_documents == 2


def test_a_multi_document_submission_is_flagged_as_numbering_inconsistent():
    # The service numbers entities per document, so [PERSON-1] in the body block
    # is not necessarily the same person as [PERSON-1] in the subject block.
    # Nothing leaks; the model just cannot tell two people apart. Recorded rather
    # than hidden.
    evidence = verify_tool_redaction(
        SUBJECT,
        BODY,
        [
            _call(f"Subject: {SUBJECT}", BODY),
            _output([SUBJECT_DOCUMENT, BODY_DOCUMENT]),
        ],
    )
    assert evidence.numbering_consistent is False


def test_a_single_document_submission_keeps_numbering_consistent():
    evidence = verify_tool_redaction(
        SUBJECT, BODY, [_call(WHOLE), _output([GOOD_DOCUMENT])]
    )
    assert evidence.numbering_consistent is True


def test_the_subject_label_may_be_omitted():
    # The model sometimes pastes the subject without the "Subject: " prefix. That
    # is cosmetic, not a coverage failure.
    evidence = verify_tool_redaction(
        SUBJECT,
        BODY,
        [_call(SUBJECT, BODY), _output([SUBJECT_DOCUMENT, BODY_DOCUMENT])],
    )
    assert evidence.submitted_documents == 2


def test_the_audit_record_carries_no_content():
    evidence = verify_tool_redaction(
        SUBJECT, BODY, [_call(WHOLE), _output([GOOD_DOCUMENT])]
    )
    # The counts and the model version are the record. The detected values are a
    # separate field, deliberately kept out of repr so a traceback cannot spill
    # them.
    assert "Marcus Ellery" not in repr(evidence)
    assert "4471902238" not in repr(evidence)


def test_detected_values_are_available_for_the_output_floor():
    evidence = verify_tool_redaction(
        SUBJECT, BODY, [_call(WHOLE), _output([GOOD_DOCUMENT])]
    )
    assert "Marcus Ellery" in evidence.detected_values
    # De-duplicated: the name appears three times in the email.
    assert evidence.detected_values.count("Marcus Ellery") == 1


# ---------------------------------------------------------------------------
# The observed failure modes
# ---------------------------------------------------------------------------


def test_no_tool_call_at_all_fails_closed():
    message = {"type": "message", "role": "assistant", "content": "{}"}
    with pytest.raises(RedactionEvidenceError) as excinfo:
        verify_tool_redaction(SUBJECT, BODY, [message])
    assert excinfo.value.check == "no_tool_call"


def test_an_empty_output_list_fails_closed():
    with pytest.raises(RedactionEvidenceError) as excinfo:
        verify_tool_redaction(SUBJECT, BODY, [])
    assert excinfo.value.check == "no_tool_call"


def test_submitting_only_the_subject_fails_closed():
    with pytest.raises(RedactionEvidenceError) as excinfo:
        verify_tool_redaction(
            SUBJECT,
            BODY,
            [_call(f"Subject: {SUBJECT}"), _output([GOOD_DOCUMENT])],
        )
    assert excinfo.value.check == "coverage_incomplete"
    # The message says how much was examined, and the detail says where the gaps
    # are as offsets, never as text.
    assert BODY[:40] not in str(excinfo.value)
    assert excinfo.value.detail is not None


def test_a_truncated_body_fails_closed():
    truncated = BODY[: len(BODY) // 3]
    with pytest.raises(RedactionEvidenceError) as excinfo:
        verify_tool_redaction(
            SUBJECT,
            BODY,
            [_call(f"Subject: {SUBJECT}", truncated), _output([GOOD_DOCUMENT])],
        )
    assert excinfo.value.check == "coverage_incomplete"


def test_a_document_over_the_service_limit_fails_closed():
    oversized = "a" * 6000
    with pytest.raises(RedactionEvidenceError) as excinfo:
        verify_tool_redaction(SUBJECT, oversized, [_call("a" * 6000)])
    assert excinfo.value.check == "submission_too_large"


def test_an_invalid_document_error_inside_a_completed_call_fails_closed():
    # The exact shape observed: the tool call status is "completed" and the
    # rejection is a document-level error inside the response body.
    bad_output = {
        "type": "openapi_call_output",
        "name": "analyzeTextPii_analyzeTextPii",
        "status": "completed",
        "output": {
            "response": json.dumps(
                {
                    "error": {
                        "code": "InvalidRequest",
                        "innererror": {"code": "InvalidDocument"},
                    }
                }
            )
        },
    }
    with pytest.raises(RedactionServiceError):
        verify_tool_redaction(SUBJECT, BODY, [_call(WHOLE), bad_output])


def test_text_that_is_not_in_the_email_verbatim_fails_closed():
    with pytest.raises(RedactionEvidenceError) as excinfo:
        verify_tool_redaction(
            SUBJECT,
            BODY,
            [_call("A summary of a wire request from a treasurer.")],
        )
    assert excinfo.value.check == "submission_not_verbatim"


# ---------------------------------------------------------------------------
# The pinned request contract
# ---------------------------------------------------------------------------


def test_a_narrowed_category_list_fails_closed():
    with pytest.raises(RedactionEvidenceError) as excinfo:
        verify_tool_redaction(
            SUBJECT, BODY, [_call(WHOLE, categories=["Person", "Email"])]
        )
    assert excinfo.value.check == "contract_categories"
    # The detail names which categories were dropped, so the failure is
    # actionable without guessing.
    assert "USSocialSecurityNumber" in (excinfo.value.detail or "")


def test_a_changed_redaction_policy_fails_closed():
    # characterMask hides the values but makes every person the same run of
    # asterisks, so the model cannot tell two people apart.
    with pytest.raises(RedactionEvidenceError) as excinfo:
        verify_tool_redaction(SUBJECT, BODY, [_call(WHOLE, policy_kind="characterMask")])
    assert excinfo.value.check == "contract_policy"


def test_a_changed_task_kind_fails_closed():
    with pytest.raises(RedactionEvidenceError) as excinfo:
        verify_tool_redaction(
            SUBJECT, BODY, [_call(WHOLE, kind="EntityRecognition")]
        )
    assert excinfo.value.check == "contract_kind"


def test_the_policies_array_form_is_accepted():
    # The service takes either the singular redactionPolicy or a redactionPolicies
    # array with one entry flagged isDefault. Both are legitimate, so both verify.
    arguments = json.loads(_arguments(WHOLE))
    arguments["parameters"].pop("redactionPolicy")
    arguments["parameters"]["redactionPolicies"] = [
        {"policyKind": "entityMask", "isDefault": True}
    ]
    call = {
        "type": "openapi_call",
        "name": "analyzeTextPii_analyzeTextPii",
        "status": "completed",
        "arguments": json.dumps(arguments),
    }
    evidence = verify_tool_redaction(SUBJECT, BODY, [call, _output([GOOD_DOCUMENT])])
    assert evidence.tool_calls == 1


# ---------------------------------------------------------------------------
# Chunk overlap: the guarantee reconstructed as a check
# ---------------------------------------------------------------------------


def test_two_abutting_chunks_with_no_overlap_fail_closed():
    # No gap, so the coverage check says nothing, and no overlap, so a value
    # lying across the join reached neither document. This is the case the
    # strictly-greater comparison in the overlap check exists for.
    long_body = "x" * 4000 + " Marcus Ellery " + "y" * 4000
    whole = f"Subject: {SUBJECT}\n\n{long_body}"
    first = whole[:4100]
    second = whole[4100:]
    with pytest.raises(RedactionEvidenceError) as excinfo:
        verify_tool_redaction(SUBJECT, long_body, [_call(first, second)])
    assert excinfo.value.check == "coverage_overlap"


def test_two_chunks_with_a_sufficient_overlap_verify():
    long_body = "x" * 3000 + " Marcus Ellery " + "y" * 3000
    whole = f"Subject: {SUBJECT}\n\n{long_body}"
    split = 3500
    first = whole[:split]
    second = whole[split - REQUIRED_DOCUMENT_OVERLAP :]
    evidence = verify_tool_redaction(
        SUBJECT,
        long_body,
        [
            _call(first, second),
            _output([_document("1", "clean", []), _document("2", "clean", [])]),
        ],
    )
    assert evidence.submitted_documents == 2


# ---------------------------------------------------------------------------
# The service's own result
# ---------------------------------------------------------------------------


def test_a_missing_redacted_text_fails_closed():
    # noMask, or a policy that did not apply. Either way there is nothing safe
    # for the model to have classified.
    document = {"id": "1", "entities": [], "warnings": []}
    with pytest.raises(RedactionEvidenceError) as excinfo:
        verify_tool_redaction(SUBJECT, BODY, [_call(WHOLE), _output([document])])
    assert excinfo.value.check == "response_no_redacted_text"


def test_a_detected_value_still_readable_in_the_returned_text_fails_closed():
    document = _document(
        "1",
        "This is Marcus Ellery, board treasurer.",  # not actually masked
        [{"text": "Marcus Ellery", "category": "Person"}],
    )
    with pytest.raises(RedactionEvidenceError) as excinfo:
        verify_tool_redaction(SUBJECT, BODY, [_call(WHOLE), _output([document])])
    assert excinfo.value.check == "masking_not_applied"


def test_a_document_warning_fails_closed():
    document = dict(GOOD_DOCUMENT, warnings=[{"code": "LongWordsInDocument"}])
    with pytest.raises(RedactionServiceError):
        verify_tool_redaction(SUBJECT, BODY, [_call(WHOLE), _output([document])])


def test_a_call_with_no_result_fails_closed():
    with pytest.raises(RedactionEvidenceError) as excinfo:
        verify_tool_redaction(SUBJECT, BODY, [_call(WHOLE)])
    assert excinfo.value.check == "no_tool_output"


def test_a_failed_tool_call_status_fails_closed():
    with pytest.raises(RedactionEvidenceError) as excinfo:
        verify_tool_redaction(
            SUBJECT, BODY, [_call(WHOLE, status="failed"), _output([GOOD_DOCUMENT])]
        )
    assert excinfo.value.check == "tool_call_status"


def test_unreadable_arguments_fail_closed():
    call = {
        "type": "openapi_call",
        "name": "analyzeTextPii_analyzeTextPii",
        "status": "completed",
        "arguments": "{not json",
    }
    with pytest.raises(RedactionEvidenceError) as excinfo:
        verify_tool_redaction(SUBJECT, BODY, [call])
    assert excinfo.value.check == "arguments_unreadable"


def test_a_tool_call_for_a_different_tool_does_not_count():
    other = {
        "type": "openapi_call",
        "name": "someOtherTool_doSomething",
        "status": "completed",
        "arguments": "{}",
    }
    with pytest.raises(RedactionEvidenceError) as excinfo:
        verify_tool_redaction(SUBJECT, BODY, [other])
    assert excinfo.value.check == "no_tool_call"


def test_a_document_that_went_in_with_no_result_coming_back_fails_closed():
    # Two documents submitted, one result. The call as a whole succeeded, so
    # nothing else notices that one document was never examined.
    with pytest.raises(RedactionEvidenceError) as excinfo:
        verify_tool_redaction(
            SUBJECT,
            BODY,
            [_call(f"Subject: {SUBJECT}", BODY), _output([SUBJECT_DOCUMENT])],
        )
    assert excinfo.value.check == "document_count_mismatch"


def test_a_second_call_with_no_result_fails_closed():
    # Paired by call_id: the first call is answered, the second is not, and the
    # first answer must not stand in for both.
    first = dict(_call(f"Subject: {SUBJECT}"), call_id="call_a")
    second = dict(_call(BODY), call_id="call_b")
    answer = dict(_output([SUBJECT_DOCUMENT]), call_id="call_a")
    with pytest.raises(RedactionEvidenceError) as excinfo:
        verify_tool_redaction(SUBJECT, BODY, [first, answer, second])
    assert excinfo.value.check == "no_tool_output"


def test_more_documents_than_the_service_accepts_fails_closed():
    # The service rejects the whole batch above five records, so a six-document
    # call examined nothing at all.
    chunks = [BODY[i : i + 30] for i in range(0, 180, 30)]
    assert len(chunks) == 6
    with pytest.raises(RedactionEvidenceError) as excinfo:
        verify_tool_redaction(SUBJECT, BODY, [_call(*chunks)])
    assert excinfo.value.check == "submission_too_many_documents"


def test_a_service_error_envelope_is_read_structurally_not_by_keyword():
    # The regression this covers: an earlier version searched the serialised
    # payload for "InvalidDocument", which reads the redacted email as well as the
    # envelope, so an email that happened to contain the word failed for no
    # reason. Only the defined error locations are read now.
    body = "Please review the InvalidDocument warning on our statement.\n"
    whole = f"Subject: {SUBJECT}\n\n{body}"
    document = _document(
        "1", "Please review the InvalidDocument warning on our statement.\n", []
    )
    evidence = verify_tool_redaction(
        SUBJECT, body, [_call(whole), _output([document])]
    )
    assert evidence.redaction_count == 0


def test_a_body_with_no_subject_is_covered_on_its_own():
    evidence = verify_tool_redaction(
        None, BODY, [_call(BODY), _output([_document("1", "clean", [])])]
    )
    assert evidence.submitted_documents == 1
