"""The boundary tests. These are the reason to prefer this shape over the other one.

Every test here asserts something about ORDER or about FAILURE, because those are
the two things the superseded tool-calling shape could not guarantee. A test that
only checked "redaction happened" would have passed on that shape too.
"""

from __future__ import annotations

import pytest

from hosted import redact_then_classify as rtc
from hosted.redaction import Entity, RedactionResult, _apply, _deduplicate
from optionb.contract import RedactionConfigError, RedactionServiceError


class _RecordingClient:
    """Stands in for the model. Records whether, and with what, it was called."""

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.responses = self

    def parse(self, **kwargs):  # noqa: ANN003
        self.calls.append(kwargs)
        return _Completion()


class _Parsed:
    category = "wire_requests"
    priority = "high"
    description = "The property manager asks for a wire to be released."
    confidence = 0.91
    reasoning = "The sender asks for same-day movement of funds."
    is_actual_work = True


class _Completion:
    output_parsed = _Parsed()
    output_text = "{}"
    id = "resp_test"
    usage = None


@pytest.fixture
def _env(monkeypatch):
    monkeypatch.setenv("AZURE_AI_LANGUAGE_ENDPOINT", "https://example.cognitiveservices.azure.com")
    monkeypatch.setenv("AZURE_AI_PROJECT_DEPLOYMENT", "gpt-test")
    monkeypatch.setenv("FOUNDRY_PROJECT_ENDPOINT", "https://example.services.ai.azure.com/api/projects/p")


# ---------------------------------------------------------------- ordering


def test_redaction_runs_before_the_model_is_called(_env, monkeypatch):
    """The whole point: the model call is constructed from redacted text only."""
    order: list[str] = []

    def fake_redact(subject, body):
        order.append("redact")
        return RedactionResult(
            redacted_text="Subject: wire\n\nPlease pay [PERSON-1].",
            entity_count=1,
            category_counts={"Person": 1},
            model_version="2026-05-01",
            submitted_documents=1,
            elapsed_ms=12.0,
            detected_values=("Jane Doe",),
        )

    monkeypatch.setattr(rtc, "redact", fake_redact)
    client = _RecordingClient()

    original_parse = client.parse

    def recording_parse(**kwargs):  # noqa: ANN003
        order.append("classify")
        return original_parse(**kwargs)

    client.parse = recording_parse

    rtc.handle(
        {"activity_id": "a1", "subject": "wire", "body": "Please pay Jane Doe."},
        client=client,
    )

    assert order == ["redact", "classify"]


def test_the_model_never_receives_the_raw_email(_env, monkeypatch):
    """The raw values must not appear anywhere in the classifier's input."""
    monkeypatch.setattr(
        rtc,
        "redact",
        lambda subject, body: RedactionResult(
            redacted_text="Subject: wire\n\nPlease pay [PERSON-1] at [EMAIL-1].",
            entity_count=2,
            category_counts={"Person": 1, "Email": 1},
            model_version="2026-05-01",
            submitted_documents=1,
            elapsed_ms=5.0,
            detected_values=("Jane Doe", "jane.doe@example.test"),
        ),
    )
    client = _RecordingClient()

    rtc.handle(
        {
            "activity_id": "a2",
            "subject": "wire",
            "body": "Please pay Jane Doe at jane.doe@example.test.",
        },
        client=client,
    )

    sent = repr(client.calls[0]["input"])
    assert "Jane Doe" not in sent
    assert "jane.doe@example.test" not in sent
    assert "[PERSON-1]" in sent


def test_store_is_false_on_the_classifier_call(_env, monkeypatch):
    """The platform must not retain the turn."""
    monkeypatch.setattr(
        rtc,
        "redact",
        lambda subject, body: RedactionResult(
            redacted_text="clean", entity_count=0, category_counts={},
            model_version="v", submitted_documents=1, elapsed_ms=1.0,
        ),
    )
    client = _RecordingClient()
    rtc.handle({"activity_id": "a3", "subject": "s", "body": "b"}, client=client)
    assert client.calls[0]["store"] is False


# ---------------------------------------------------------------- fail closed


@pytest.mark.parametrize(
    "failure",
    [
        RedactionServiceError("service refused"),
        RedactionConfigError("endpoint missing"),
    ],
)
def test_redaction_failure_means_zero_classifier_calls(_env, monkeypatch, failure):
    """The fail-closed property, stated as the absence of a call."""

    def exploding_redact(subject, body):
        raise failure

    monkeypatch.setattr(rtc, "redact", exploding_redact)
    client = _RecordingClient()

    with pytest.raises(type(failure)):
        rtc.handle({"activity_id": "a4", "subject": "s", "body": "b"}, client=client)

    assert client.calls == []


def test_invalid_request_means_zero_classifier_calls(_env):
    client = _RecordingClient()
    for payload in (
        None,
        {},
        {"activity_id": "", "body": "b"},
        {"activity_id": "a", "body": ""},
        {"activity_id": "a", "body": "b", "subject": 5},
        {"activity_id": "a", "body": "b", "correlation_id": 7},
        "not a dict",
    ):
        with pytest.raises(rtc.InvalidRequest):
            rtc.handle(payload, client=client)
    assert client.calls == []


def test_parse_accepts_an_absent_or_empty_subject():
    parsed = rtc.parse_request({"activity_id": "a", "body": "b"})
    assert parsed["subject"] == ""
    parsed = rtc.parse_request({"activity_id": "a", "body": "b", "subject": None})
    assert parsed["subject"] == ""


def test_output_floor_still_applies_after_classification(_env, monkeypatch):
    """A model that echoes a detected value is refused, not returned."""
    monkeypatch.setattr(
        rtc,
        "redact",
        lambda subject, body: RedactionResult(
            redacted_text="Subject: s\n\n[PERSON-1] called.",
            entity_count=1,
            category_counts={"Person": 1},
            model_version="v",
            submitted_documents=1,
            elapsed_ms=1.0,
            detected_values=("Marguerite Vandenberg",),
        ),
    )

    class _Leaky(_RecordingClient):
        def parse(self, **kwargs):  # noqa: ANN003
            self.calls.append(kwargs)

            class _P(_Parsed):
                description = "Marguerite Vandenberg asked about the wire."

            class _C(_Completion):
                output_parsed = _P()

            return _C()

    from optionb.output_floor import OutputFloorError

    with pytest.raises(OutputFloorError):
        rtc.handle({"activity_id": "a5", "subject": "s", "body": "b"}, client=_Leaky())


# ---------------------------------------------------------------- results


def test_response_carries_evidence_but_no_content(_env, monkeypatch):
    monkeypatch.setattr(
        rtc,
        "redact",
        lambda subject, body: RedactionResult(
            redacted_text="Subject: wire\n\nPay [PERSON-1].",
            entity_count=1,
            category_counts={"Person": 1},
            model_version="2026-05-01",
            submitted_documents=1,
            elapsed_ms=8.0,
            detected_values=("Jane Doe",),
        ),
    )
    result = rtc.handle(
        {"activity_id": "a6", "subject": "wire", "body": "Pay Jane Doe."},
        client=_RecordingClient(),
    )

    assert result["redaction"] == {
        "redaction_count": 1,
        "category_counts": {"Person": 1},
        "model_version": "2026-05-01",
        "submitted_documents": 1,
        "estimated_billable_text_records": 1,
        "elapsed_ms": 8.0,
    }
    assert result["classification"]["decision_gate"] == "create_case"
    assert result["classification"]["activity_id"] == "a6"
    # The evidence dictionary must not carry the values themselves.
    assert "Jane Doe" not in repr(result["redaction"])


def test_decision_gate_uses_the_build_threshold(_env, monkeypatch):
    monkeypatch.setattr(
        rtc,
        "redact",
        lambda subject, body: RedactionResult(
            redacted_text="clean", entity_count=0, category_counts={},
            model_version="v", submitted_documents=1, elapsed_ms=1.0,
        ),
    )

    class _LowConfidence(_RecordingClient):
        def parse(self, **kwargs):  # noqa: ANN003
            self.calls.append(kwargs)

            class _P(_Parsed):
                confidence = 0.2

            class _C(_Completion):
                output_parsed = _P()

            return _C()

    result = rtc.handle(
        {"activity_id": "a7", "subject": "s", "body": "b"}, client=_LowConfidence()
    )
    assert result["classification"]["decision_gate"] == "no_case_branch"


def test_redaction_result_repr_hides_the_values():
    """detected_values holds live PII; it must never reach a log through repr."""
    result = RedactionResult(
        redacted_text="[PERSON-1]",
        entity_count=1,
        category_counts={"Person": 1},
        model_version="v",
        submitted_documents=1,
        elapsed_ms=1.0,
        detected_values=("Jane Doe",),
    )
    assert "Jane Doe" not in repr(result)


# ---------------------------------------------------------------- numbering


def test_the_same_person_keeps_the_same_tag_throughout():
    """The property the superseded shape could not have: one identity per value.

    Alice appears twice, in positions far enough apart to land in different
    documents on a long email. Both must be [PERSON-1], because two tags for one
    person changes what the email appears to say. A live run showed the service
    numbering these separately, which is what this guards against.
    """
    text = "Alice met Bob. Later Alice called."
    entities = [
        Entity(start=0, length=5, category="Person", text="Alice"),
        Entity(start=10, length=3, category="Person", text="Bob"),
        Entity(start=21, length=5, category="Person", text="Alice"),
    ]
    redacted, counts, _tags = _apply(text, entities)
    assert redacted == "[PERSON-1] met [PERSON-2]. Later [PERSON-1] called."
    assert counts == {"Person": 2}


def test_tag_identity_ignores_case_and_surrounding_space():
    text = "Jane Doe wrote. jane doe replied."
    entities = [
        Entity(start=0, length=8, category="Person", text="Jane Doe"),
        Entity(start=16, length=8, category="Person", text="jane doe"),
    ]
    redacted, counts, _tags = _apply(text, entities)
    assert redacted == "[PERSON-1] wrote. [PERSON-1] replied."
    assert counts == {"Person": 1}


def test_same_digits_in_two_categories_number_separately():
    """Category is part of the identity key, so one value can be two things."""
    text = "aaa 121000248 bbb 121000248"
    entities = [
        Entity(start=4, length=9, category="ABARoutingNumber", text="121000248"),
        Entity(start=18, length=9, category="PhoneNumber", text="121000248"),
    ]
    redacted, counts, _tags = _apply(text, entities)
    assert redacted == "aaa [ABAROUTINGNUMBER-1] bbb [PHONENUMBER-1]"
    assert counts == {"ABARoutingNumber": 1, "PhoneNumber": 1}


def test_entity_without_echoed_text_falls_back_to_the_source_span():
    """If the service omits the value, the span itself is the identity."""
    text = "Alice met Alice."
    entities = [
        Entity(start=0, length=5, category="Person", text=""),
        Entity(start=10, length=5, category="Person", text=""),
    ]
    redacted, counts, _tags = _apply(text, entities)
    assert redacted == "[PERSON-1] met [PERSON-1]."
    assert counts == {"Person": 1}


def test_deduplicate_collapses_a_value_seen_in_two_chunks():
    """A value inside the overlap is reported twice at the same absolute offset."""
    entities = [
        Entity(start=100, length=8, category="Person", text="Jane Doe"),
        Entity(start=100, length=8, category="Person", text="Jane Doe"),
    ]
    assert len(_deduplicate(entities)) == 1


def test_deduplicate_prefers_the_longer_of_two_overlapping_spans():
    """A longer span redacts strictly more, so it wins."""
    entities = [
        Entity(start=10, length=4, category="Person", text="Jane"),
        Entity(start=10, length=8, category="Person", text="Jane Doe"),
    ]
    kept = _deduplicate(entities)
    assert len(kept) == 1
    assert kept[0].length == 8


def _spans_are_disjoint(kept: list[Entity]) -> bool:
    ordered = sorted(kept, key=lambda e: e.start)
    return all(a.end <= b.start for a, b in zip(ordered, ordered[1:]))


def test_staggered_overlapping_spans_do_not_both_survive():
    """[0,10) and [8,16): neither contains the other, and both used to survive.

    Two intersecting spans corrupt the output, because _apply() replaces right to
    left over the original text and the second write lands inside the first
    replacement. This produced "[PERSON-1]ERSON-2]_tail" before the fix.
    """
    text = "ABCDEFGHIJKLMNOP_tail"
    entities = [
        Entity(start=0, length=10, category="Person", text="ABCDEFGHIJ"),
        Entity(start=8, length=8, category="Person", text="IJKLMNOP"),
    ]
    kept = _deduplicate(entities)

    assert _spans_are_disjoint(kept)
    redacted, _counts, _tags = _apply(text, kept)
    # The whole detected region is covered, and the output is well formed.
    assert redacted == "[PERSON-1]_tail"
    assert "ERSON" not in redacted.replace("[PERSON-1]", "")


def test_a_merged_span_covers_the_union_of_both_detections():
    """Merging must not drop the tail of the second span."""
    entities = [
        Entity(start=0, length=10, category="Person", text="ABCDEFGHIJ"),
        Entity(start=8, length=8, category="Person", text="IJKLMNOP"),
    ]
    kept = _deduplicate(entities)
    assert len(kept) == 1
    assert kept[0].start == 0
    assert kept[0].end == 16


def test_deduplicate_always_returns_disjoint_spans():
    """The invariant _apply() depends on, over a spread of awkward arrangements."""
    cases = [
        # identical, contained, staggered, disjoint, chained staggers
        [(0, 10), (0, 10)],
        [(0, 10), (2, 4)],
        [(0, 10), (8, 8)],
        [(0, 5), (10, 5)],
        [(0, 10), (8, 8), (14, 8)],
        [(5, 3), (0, 10), (8, 2)],
        [(0, 1), (0, 2), (1, 1), (1, 5)],
    ]
    for spans in cases:
        entities = [
            Entity(start=s, length=n, category="Person", text="x" * n)
            for s, n in spans
        ]
        kept = _deduplicate(entities)
        assert _spans_are_disjoint(kept), f"overlap survived for {spans}"


def test_a_merged_span_still_redacts_the_whole_region():
    """Whatever the arrangement, no part of a detected region survives in the text."""
    text = "0123456789ABCDEF_tail"
    entities = [
        Entity(start=0, length=10, category="Person", text=""),
        Entity(start=8, length=8, category="Person", text=""),
    ]
    redacted, _counts, _tags = _apply(text, _deduplicate(entities))
    for character in "0123456789ABCDEF":
        assert character not in redacted.replace("[PERSON-1]", ""), character


def test_apply_works_right_to_left_without_shifting_offsets():
    """Replacement must not corrupt later positions; tags differ in length from values."""
    text = "aaaa BBBBBBBBBB cccc DD"
    entities = [
        Entity(start=5, length=10, category="Person", text="BBBBBBBBBB"),
        Entity(start=21, length=2, category="Age", text="DD"),
    ]
    redacted, _counts, _tags = _apply(text, entities)
    assert redacted == "aaaa [PERSON-1] cccc [AGE-1]"
