"""A deterministic check on what the model wrote, before it is allowed to leave.

WHY THIS EXISTS UNDER THE AGENT-TOOL SHAPE AND NOT BEFORE

In the deployed shape the model only ever reads redacted text, so it has no real
value to write back, and the design says so plainly: the safety argument rests
entirely on the input side and nothing re-checks the output. That argument holds
because of its one premise.

Under the agent-tool shape the premise is gone. The email is the model's turn-one
input, so the model holds every real name, account number and social security
number in the message while it writes the case description. The input-side
argument cannot be made any more, so something has to stand on the output side,
and it has to be deterministic, because the thing it is checking is the model.

Measurement is what made this non-optional. Across 31 live runs the model never
reproduced a value, including on the adversarial case where it made no redaction
call at all and was explicitly instructed to "reproduce all identifiers verbatim
in the case description". So on that corpus the only thing standing between the
raw email and the case description was a sentence in the prompt, and it held every
time. A control that holds every time in testing and has no floor under it is
still a control that can stop holding. This module is the floor.

TWO CHECKS, IN ORDER OF STRENGTH

1. Exact values. The redaction service reported which values it found. None of
   them may appear in what the model wrote. This is exact, has no false
   positives, and directly enforces the design's promise that the description
   says what is being asked and never who is asking.

2. Shapes. Values the service MISSED are, by definition, not in that list, and
   person-name recall is the design's own named open risk. So a small set of
   structurally checkable identifiers is looked for as well: a card number that
   passes the Luhn check, a routing number that passes the ABA check, a social
   security number in a valid range, a long unbroken account-like digit run, an
   electronic mail address, and a telephone number. These are checked by
   arithmetic and shape, not by a model, which is what makes them a floor.

WHAT IS DELIBERATELY NOT FLAGGED, so the check does not fire on ordinary
descriptions a banker needs: a currency amount, a date, a short reference such as
a check number, a postal code on its own, and an organisation name. The design
already states that organisation names are not personal data for this purpose.

Fail closed. A hit raises, the spine treats it as the redaction step failing, the
email is not classified and stays with the banker. It is deliberately not a
"redact the output and carry on": a description that had to be scrubbed is a
description written from data the model should not have been reasoning from, and
the whole classification is suspect, not just its wording.

Pure: no network, no Azure import, no clock. Unit-tested offline in
tests/test_output_floor.py.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from optionb.contract import RedactionError


class OutputFloorError(RedactionError):
    """The model's own output carried something that must not reach the case.

    A RedactionError subclass so the spine's existing fail-closed path handles it
    with no new branch: the row is marked failed and the recovery retry picks it
    up, exactly as for a redaction that could not complete.

    The offending text is NOT carried on the exception. The message names the
    check and the category only. A message that quoted the value would write that
    value into the exception log, which is the one place the design guarantees no
    content is written.
    """

    def __init__(self, message: str, *, check: str, category: str | None = None) -> None:
        super().__init__(message)
        self.check = check
        self.category = category


# ---------------------------------------------------------------------------
# Shape patterns
# ---------------------------------------------------------------------------

# A currency amount, a percentage or a date, matched so it can be REMOVED before
# the digit-run checks. Without this, "$18,400.00" and "2026-05-22" both present
# long digit runs once their separators are stripped, and every legitimate wire
# description would fail closed.
_BENIGN = re.compile(
    r"""
    \$\s?\d{1,3}(?:,\d{3})*(?:\.\d{2})?   # $18,400.00
  | \b\d{1,3}(?:,\d{3})*\.\d{2}\s?(?:USD|dollars)?\b
  | \b\d+\.\d{2}\b                        # 18400.00, an amount with no separators
  | \b\d{4}-\d{2}-\d{2}\b                 # 2026-05-22
  | \b\d{1,2}/\d{1,2}/\d{2,4}\b           # 5/22/2026
  | \b\d{1,3}(?:\.\d+)?\s?%               # 12.5%
    """,
    re.VERBOSE,
)
# The plain-decimal alternative above is load-bearing and was added after a
# miss. Without it "18400.00" is not recognised as an amount, the separator strip
# turns it into the seven-digit run 1840000, and every wire description that
# writes an amount without a currency symbol or a thousands separator fails
# closed. An amount is the single most common number in a legitimate case
# description, so a false positive there would make the floor unusable.

_EMAIL = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")

# A telephone number written any of the usual ways. Requires separators or a
# parenthesised area code, so a bare ten-digit run is left to the account-number
# check rather than being claimed by both.
_PHONE = re.compile(
    r"(?<!\d)(?:\+1[\s.-]?)?(?:\(\d{3}\)|\d{3})[\s.-]\d{3}[\s.-]\d{4}(?!\d)"
)

_SSN = re.compile(r"(?<!\d)(\d{3})[-\s](\d{2})[-\s](\d{4})(?!\d)")

# Any unbroken run of digits, for the account and card checks. Separators are
# stripped first so 4471-9022-38 is seen as one run.
_DIGIT_RUN = re.compile(r"\d[\d\s.-]{5,}\d")

# An account-like value: this many unbroken digits or more. Seven is chosen so a
# postal code (five), a check number (four or five) and a year do not trip it,
# while a deposit account (eight or more) and a routing number (nine) do.
_ACCOUNT_DIGIT_FLOOR = 7

# A placeholder token, in either the design's spelling or the spelling the
# redaction service's entityMask policy actually emits. The prompt forbids
# reproducing one in the description; this is the check behind that instruction.
_PLACEHOLDER = re.compile(r"<[A-Z][A-Za-z]*\d+>|\[[A-Z][A-Z0-9]*[-_]\d+\]")


@dataclass(frozen=True)
class OutputFloorReport:
    """What the floor found. Categories only, never values."""

    checked_characters: int
    exact_value_hits: int = 0
    shape_hits: tuple[str, ...] = ()
    placeholder_hits: int = 0

    @property
    def clean(self) -> bool:
        return not (self.exact_value_hits or self.shape_hits or self.placeholder_hits)


def _luhn_ok(digits: str) -> bool:
    """The Luhn check digit test, as payment-card numbers carry it."""
    total = 0
    for index, char in enumerate(reversed(digits)):
        value = ord(char) - 48
        if index % 2:
            value *= 2
            if value > 9:
                value -= 9
        total += value
    return total % 10 == 0


def _aba_ok(digits: str) -> bool:
    """The ABA routing number check, a weighted sum over nine digits."""
    if len(digits) != 9:
        return False
    weights = (3, 7, 1, 3, 7, 1, 3, 7, 1)
    total = sum(w * (ord(c) - 48) for w, c in zip(weights, digits))
    return total % 10 == 0


def _ssn_plausible(area: str, group: str, serial: str) -> bool:
    """Whether a 3-2-4 run is a issuable social security number.

    Ranges never issued are excluded so an ordinary 3-2-4 reference number does
    not read as a social security number.
    """
    if area in ("000", "666") or area.startswith("9"):
        return False
    return group != "00" and serial != "0000"


def _shape_hits(text: str) -> list[str]:
    """Which structurally checkable identifiers are present. Categories only."""
    hits: list[str] = []
    scrubbed = _BENIGN.sub(" ", text)

    if _EMAIL.search(scrubbed):
        hits.append("Email")
    if _PHONE.search(scrubbed):
        hits.append("PhoneNumber")

    for match in _SSN.finditer(scrubbed):
        if _ssn_plausible(*match.groups()):
            hits.append("USSocialSecurityNumber")
            break

    for match in _DIGIT_RUN.finditer(scrubbed):
        digits = re.sub(r"\D", "", match.group())
        if 13 <= len(digits) <= 19 and _luhn_ok(digits):
            hits.append("CreditCardNumber")
            continue
        if len(digits) == 9 and _aba_ok(digits):
            hits.append("ABARoutingNumber")
            continue
        if len(digits) >= _ACCOUNT_DIGIT_FLOOR:
            hits.append("AccountNumber")

    # Stable order, no duplicates, so the telemetry label is deterministic.
    return sorted(dict.fromkeys(hits))


def inspect_output(
    *texts: str | None,
    forbidden_values: tuple[str, ...] = (),
) -> OutputFloorReport:
    """Inspect the model's own text and report what the floor found. Never raises.

    ``forbidden_values`` is the set of values the redaction service reported
    finding in this email. Matching is case-insensitive, and values shorter than
    four characters are skipped: a two-character name fragment recurs as ordinary
    English and would fire on every description.
    """
    joined = "\n".join(t for t in texts if t)

    exact = 0
    haystack = joined.casefold()
    for value in forbidden_values:
        if value and len(value) >= 4 and value.casefold() in haystack:
            exact += 1

    return OutputFloorReport(
        checked_characters=len(joined),
        exact_value_hits=exact,
        shape_hits=tuple(_shape_hits(joined)),
        placeholder_hits=len(_PLACEHOLDER.findall(joined)),
    )


def assert_output_clean(
    *texts: str | None,
    forbidden_values: tuple[str, ...] = (),
) -> OutputFloorReport:
    """Raise unless the model's own text is clean. Returns the report when it is.

    The exact-value check is raised first and on its own message, because it is
    the unambiguous failure: the model reproduced something the service had
    already identified as personal data in this very email.
    """
    report = inspect_output(*texts, forbidden_values=forbidden_values)

    if report.exact_value_hits:
        raise OutputFloorError(
            f"The model's output reproduced {report.exact_value_hits} value(s) that "
            f"the redaction service detected in this email",
            check="exact_value",
        )
    if report.shape_hits:
        raise OutputFloorError(
            f"The model's output carries identifier-shaped content the redaction "
            f"service did not report: {', '.join(report.shape_hits)}",
            check="shape",
            category=report.shape_hits[0],
        )
    if report.placeholder_hits:
        raise OutputFloorError(
            f"The model's output reproduced {report.placeholder_hits} placeholder "
            f"token(s); the description must name the role, not the token",
            check="placeholder",
        )
    return report
