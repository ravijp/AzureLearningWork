"""Prove the redactor against the live service before anything is deployed.

Runs locally with the developer's own az login identity, so a failure here is
about the code rather than about the container's identity. Two cases matter:

  SHORT   one document, the ordinary path.
  LONG    past the chunk size, so the same value appears in two documents and the
          de-duplication and stable numbering are actually exercised. This is the
          case the superseded shape had to refuse.

Prints counts and placeholders only. The source text here is invented, but the
habit of not printing redacted output is worth keeping in a file that someone may
later point at a real email.
"""

from __future__ import annotations

import os
import re
import sys

from hosted.redaction import redact


SHORT = (
    "Please release the wire for Marguerite Vandenberg today. Her account is "
    "4891773025 and the routing number is 121000248. She can be reached at "
    "marguerite.vandenberg@example.test or on 415-555-0142."
)

# The same person and account recur after 5,000+ characters of filler, so they
# land in two different documents. Numbering must still agree.
_FILLER = (
    "The association reviewed the reserve study and the board discussed the "
    "schedule for the coming year in some detail, including the painting cycle "
    "and the roof inspection. "
)
LONG = (
    "Please release the wire for Marguerite Vandenberg today. Her account is "
    "4891773025. "
    + _FILLER * 40
    + "To confirm, the wire is for Marguerite Vandenberg, account 4891773025, "
    "and she can be reached at marguerite.vandenberg@example.test."
)


def _report(name: str, subject: str, body: str) -> bool:
    print(f"\n{'=' * 70}\n{name}\n{'=' * 70}")
    print(f"input characters : {len(subject) + len(body) + 11}")
    try:
        result = redact(subject, body)
    except Exception as exc:  # noqa: BLE001
        print(f"FAILED: {type(exc).__name__}: {exc}")
        return False

    print(f"documents sent   : {result.submitted_documents}")
    print(f"entities found   : {result.entity_count}")
    print(f"categories       : {result.category_counts}")
    print(f"model version    : {result.model_version}")
    print(f"elapsed          : {result.elapsed_ms:.0f} ms")

    tags = sorted(set(re.findall(r"\[[A-Z]+-\d+\]", result.redacted_text)))
    print(f"placeholders     : {', '.join(tags) if tags else '(none)'}")

    ok = True
    # Every value the service reported must be gone from the output.
    for value in result.detected_values:
        if value and value in result.redacted_text:
            print(f"LEAK: a detected value survived into the redacted text")
            ok = False
    # The obvious identifiers must be gone whether or not the service flagged them.
    for probe, label in (
        ("Marguerite", "person name"),
        ("4891773025", "account number"),
        ("marguerite.vandenberg@example.test", "email address"),
    ):
        if probe in result.redacted_text:
            print(f"NOT REDACTED: {label}")
            ok = False

    # The identity property, checked on the real service output rather than on a
    # fixture: a value that appears twice must carry ONE tag, not two. This is the
    # check that caught the service numbering per document, which is the failure
    # that made long emails unusable in the superseded shape.
    for value, label in (
        ("Marguerite Vandenberg", "person"),
        ("4891773025", "account"),
        ("marguerite.vandenberg@example.test", "email"),
    ):
        if (body.count(value) + subject.count(value)) < 2:
            continue
        tag = result.value_tags.get(value.strip().casefold())
        if tag is None:
            print(f"IDENTITY: the {label} recurs but was assigned no tag")
            ok = False
            continue
        print(f"identity ok      : the {label} recurs and is {tag} throughout")

    print(f"result           : {'OK' if ok else 'PROBLEM'}")
    return ok


def main() -> int:
    if not os.environ.get("AZURE_AI_LANGUAGE_ENDPOINT"):
        print("AZURE_AI_LANGUAGE_ENDPOINT is not set", file=sys.stderr)
        return 2

    ok = True
    ok &= _report("SHORT - one document", "Wire release request", SHORT)
    ok &= _report("LONG - spans documents", "Wire release request", LONG)

    print(f"\n{'=' * 70}")
    print("ALL CHECKS PASSED" if ok else "SOMETHING FAILED - do not deploy")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
