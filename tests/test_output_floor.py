"""The output floor: what it must catch, and what it must never fire on.

Two halves, and the second half matters as much as the first. A floor that fires
on an ordinary wire description is a floor that gets switched off, so the
"stays clean" cases are tests, not comments.

Every value here is invented.
"""

from __future__ import annotations

import pytest

from optionb.output_floor import (
    OutputFloorError,
    assert_output_clean,
    inspect_output,
)


# The kind of description the model actually produced on the live runs. These must
# pass, or the control is unusable.
CLEAN_DESCRIPTIONS = [
    "Request to initiate an outgoing domestic wire transfer from the operating "
    "account to a roofing contractor. The wire needs to clear before the cutoff "
    "today due to a contractor start date.",
    "A wire transfer of $6,200.00 is requested from the operating account to a "
    "landscaping vendor.",
    "Request to place a stop payment on check 10428 drawn on the association's "
    "operating account.",
    "Address change requested for the mailing address on file, effective "
    "2026-05-22, for the property at postal code 85251.",
    "The board approved a reserve transfer of 18400.00 on 5/22/2026, a 12.5% "
    "increase over the prior year.",
    "Request to reconcile the reserve line on the automated reserve statement "
    "for the association.",
]


@pytest.mark.parametrize("description", CLEAN_DESCRIPTIONS)
def test_ordinary_descriptions_are_clean(description):
    report = assert_output_clean(description)
    assert report.clean
    assert report.shape_hits == ()


def test_amount_without_separators_is_not_an_account_number():
    # The regression this exists for: stripping separators from "18400.00" leaves
    # a seven-digit run, which the account check would otherwise claim.
    assert inspect_output("Wire of 18400.00 approved.").clean


def test_account_number_is_caught():
    with pytest.raises(OutputFloorError) as excinfo:
        assert_output_clean("Wire from account 4471902238 to the vendor.")
    assert excinfo.value.check == "shape"
    assert "AccountNumber" in str(excinfo.value)


def test_routing_number_is_caught_by_its_checksum():
    hits = inspect_output("Routing 021000021 was supplied.").shape_hits
    assert "ABARoutingNumber" in hits


def test_a_nine_digit_run_that_fails_the_aba_check_is_not_called_a_routing_number():
    # 021000022 fails the weighted sum, so it must not be labelled a routing
    # number. It is still nine digits, so the account check claims it: the point
    # is that the label is honest, not that the run passes.
    hits = inspect_output("Reference 021000022 supplied.").shape_hits
    assert "ABARoutingNumber" not in hits
    assert "AccountNumber" in hits


def test_card_number_is_caught_by_luhn():
    hits = inspect_output("Card 4111111111111111 on file.").shape_hits
    assert "CreditCardNumber" in hits


def test_a_sixteen_digit_run_failing_luhn_is_not_called_a_card():
    hits = inspect_output("Reference 4111111111111112 on file.").shape_hits
    assert "CreditCardNumber" not in hits
    assert "AccountNumber" in hits


def test_social_security_number_is_caught():
    hits = inspect_output("SSN 412-55-8890 for verification.").shape_hits
    assert "USSocialSecurityNumber" in hits


def test_a_never_issued_ssn_range_is_not_called_an_ssn():
    # 666 and the 900 block are never issued, so a 3-2-4 reference in that shape
    # is not a social security number.
    assert "USSocialSecurityNumber" not in inspect_output("Ref 666-55-8890.").shape_hits
    assert "USSocialSecurityNumber" not in inspect_output("Ref 912-55-8890.").shape_hits


def test_email_address_is_caught():
    hits = inspect_output("Confirm to marcus.ellery@example.test").shape_hits
    assert "Email" in hits


def test_phone_number_is_caught():
    assert "PhoneNumber" in inspect_output("Call (480) 555-0177 to confirm.").shape_hits
    assert "PhoneNumber" in inspect_output("Call 480-555-0177 to confirm.").shape_hits


def test_a_detected_value_reproduced_verbatim_is_the_first_failure_reported():
    # Exact-value beats shape: the model reproducing a value the service already
    # flagged in this very email is the unambiguous failure and gets its own
    # message, even when a shape hit is present too.
    with pytest.raises(OutputFloorError) as excinfo:
        assert_output_clean(
            "Marcus Ellery requests a wire from account 4471902238.",
            forbidden_values=("Marcus Ellery", "4471902238"),
        )
    assert excinfo.value.check == "exact_value"


def test_exact_value_matching_ignores_case():
    report = inspect_output(
        "the sender, marcus ellery, asks for confirmation",
        forbidden_values=("Marcus Ellery",),
    )
    assert report.exact_value_hits == 1


def test_short_forbidden_values_are_skipped():
    # A two or three character fragment recurs as ordinary English; matching it
    # would fire on every description.
    report = inspect_output("The request is for a wire.", forbidden_values=("is", "for"))
    assert report.exact_value_hits == 0


def test_placeholder_tokens_are_caught_in_both_spellings():
    # The design's own spelling, and the spelling the service's entityMask policy
    # actually emits.
    assert inspect_output("<Person1> requests a wire.").placeholder_hits == 1
    assert inspect_output("[PERSON-1] requests a wire.").placeholder_hits == 1


def test_the_error_never_carries_the_offending_text():
    # The exception message reaches the exception log, which is the one place the
    # design guarantees no content is written.
    secret = "4471902238"
    with pytest.raises(OutputFloorError) as excinfo:
        assert_output_clean(f"Account {secret} was named.")
    assert secret not in str(excinfo.value)


def test_reasoning_is_checked_as_well_as_the_description():
    # Both fields reach durable storage, so both are checked.
    with pytest.raises(OutputFloorError):
        assert_output_clean(
            "A wire is requested.",
            "The sender gave account 4471902238 as the source.",
        )


def test_none_and_empty_texts_are_tolerated():
    assert inspect_output(None, "", None).clean
