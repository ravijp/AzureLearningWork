"""Subject-reference grounding source for the Case Intake classifier.

The single loader over the grounding reference. It builds the
``{ACTIVE_SUBJECTS_CHEATSHEET}`` block the system prompts expect, and it resolves
a subject code to its CRM subject identifier and name for the spine's create-case
instruction. It grounds on ``foundry/knowledge/subject_reference.jsonl`` (the 87
leaf subjects of the CRM subject-table export, each carrying the CRM subject
identifier, the definition, the SLA, and the enrichment fields the business
expands: use_when, not_for, synonyms, disambiguation).

The rendered block shape:

    Active taxonomy subjects:

    <code>: <title>
      Use when: <use_when>
      Not for: <not_for>
      Synonyms: <s1>, <s2>, ...
      Disambiguation: <disambiguation>

Each indented line is emitted only when its field is present; a row with no
use_when renders as a bare ``<code>: <title>`` line.

The loader is offline (pure file read and render, no Azure or network) and caches
the rendered block once per process so the file is read at most once on the hot
classification path.

Source-of-truth note: the reference rows carry ``status: draft`` until a banker
validates them in the Knowledge Center. The loader grounds on every row today; an
approved-only filter at go-live is a separate task. The subject codes match the
87-code ``CATEGORY_OPTIONS`` enum in
``foundry/schema/classification_output.py``.
"""

from __future__ import annotations

import json
import pathlib
from typing import Optional


# Path to the subject reference, alongside this module in foundry/knowledge/. The
# same relative layout holds in the deployed function-app package, which mirrors
# the repo layout (src/ and foundry/ co-located at the package root).
SUBJECT_REFERENCE_PATH = (
    pathlib.Path(__file__).resolve().parent
    / "subject_reference.jsonl"
)

# Rendered cheat-sheet cache, built once per process.
_CHEATSHEET_CACHE: Optional[str] = None

# Subject-id/name lookup cache, keyed by subject code, built once per process.
_SUBJECT_INDEX: Optional[dict[str, tuple[Optional[str], str]]] = None


def _format_synonyms(synonyms: object) -> Optional[str]:
    """Render the synonyms field to a comma-joined string, or None if empty.

    Accepts either a JSON list (the subject_reference.jsonl shape) or a plain
    string (defensive — older / hand-edited rows). Returns None when there is
    nothing to render so the caller can skip the line entirely.
    """
    if synonyms is None:
        return None
    if isinstance(synonyms, str):
        text = synonyms.strip()
        return text or None
    if isinstance(synonyms, (list, tuple)):
        items = [str(s).strip() for s in synonyms if str(s).strip()]
        return ", ".join(items) if items else None
    return None


def build_subject_cheatsheet(path: Optional[pathlib.Path] = None) -> str:
    """Build the {ACTIVE_SUBJECTS_CHEATSHEET} block from the subject reference.

    Reads ``foundry/knowledge/subject_reference.jsonl`` (override with ``path`` for
    tests) and renders one block per subject in the format the system prompts
    expect:

      * a header line ``Active taxonomy subjects:``;
      * for each subject with ``use_when``: a blank line then ``<code>: <title>``,
        then indented ``Use when:`` / ``Not for:`` / ``Synonyms:`` /
        ``Disambiguation:`` lines (each emitted only when its field is present);
      * for any subject WITHOUT ``use_when`` (none today, kept for forward
        compatibility): a single ``<code>: <title>`` line.

    The result is cached per process; pass an explicit ``path`` to bypass the
    cache (used by the offline tests).
    """
    global _CHEATSHEET_CACHE
    use_cache = path is None
    if use_cache and _CHEATSHEET_CACHE is not None:
        return _CHEATSHEET_CACHE

    reference_path = path or SUBJECT_REFERENCE_PATH

    lines: list[str] = ["Active taxonomy subjects:"]
    for raw in reference_path.read_text(encoding="utf-8").splitlines():
        raw = raw.strip()
        if not raw:
            continue
        row = json.loads(raw)
        code = row["code"]
        title = row["title"]
        use_when = row.get("use_when")
        not_for = row.get("not_for")
        sla = row.get("sla")
        if isinstance(sla, str):
            sla = sla.strip() or None
        synonyms = _format_synonyms(row.get("synonyms"))
        disambiguation = row.get("disambiguation")
        if isinstance(disambiguation, str):
            disambiguation = disambiguation.strip() or None

        if use_when:
            lines.append(f"\n{code}: {title}")
            lines.append(f"  Use when: {use_when}")
            if not_for:
                lines.append(f"  Not for: {not_for}")
            if synonyms:
                lines.append(f"  Synonyms: {synonyms}")
            if disambiguation:
                lines.append(f"  Disambiguation: {disambiguation}")
            # The service-level agreement on the subject is one of the two inputs
            # to priority, the other being the urgency in the email language. It is
            # emitted only where the taxonomy actually carries one: exactly one of
            # the eighty-seven subjects does today and the rest are owed by the
            # business (design-qa O51), so an absent value must read as absent
            # rather than as a subject with no urgency attached.
            if sla:
                lines.append(f"  Service level: {sla}")
        else:
            # Forward-compatible fallback: a row that omits use_when renders as
            # a bare code: title line, with the service level appended when the
            # taxonomy carries one.
            if sla:
                lines.append(f"{code}: {title} (service level: {sla})")
            else:
                lines.append(f"{code}: {title}")

    rendered = "\n".join(lines)
    if use_cache:
        _CHEATSHEET_CACHE = rendered
    return rendered


def _build_subject_index() -> dict[str, tuple[Optional[str], str]]:
    """Build the code -> (subject_id, title) index from the subject reference."""
    index: dict[str, tuple[Optional[str], str]] = {}
    for raw in SUBJECT_REFERENCE_PATH.read_text(encoding="utf-8").splitlines():
        raw = raw.strip()
        if not raw:
            continue
        row = json.loads(raw)
        index[row["code"]] = (row.get("subject_id"), row.get("title", row["code"]))
    return index


def subject_id_and_name(code: str) -> tuple[Optional[str], Optional[str]]:
    """Resolve a subject code to its (subject_id, subject_name).

    The subject identifier is the CRM subject globally-unique identifier from the
    export, the stable key the create-case instruction names. Returns (None, None)
    for an unknown code so the spine still forms the instruction. Cached once per
    process.
    """
    global _SUBJECT_INDEX
    if _SUBJECT_INDEX is None:
        _SUBJECT_INDEX = _build_subject_index()
    hit = _SUBJECT_INDEX.get(code)
    if hit is None:
        return None, None
    return hit
