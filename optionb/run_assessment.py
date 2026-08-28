"""The assessment harness. Runs the corpus through both shapes and records what happened.

THIS HARNESS RECORDS WHAT THE MODEL WROTE. DO NOT POINT IT AT REAL EMAIL UNCHANGED.

The result files keep the model's descriptions and reasoning, the project endpoint,
the deployment name and truncated exception messages. That is deliberate: the leak
check works by looking at what the model wrote, so the text has to be kept to be
checked. It is safe here only because every corpus case is invented.

Run it against real correspondence and those records become a copy of model output
derived from real email, sitting in results/. Before that: strip the description
and reasoning fields, or accept that the output is as sensitive as the input and
handle it accordingly. results/*.json is gitignored, which stops an accident
reaching the repository but does nothing about the file on disk.

This harness belongs to the SUPERSEDED shape. The shipping shape is hosted/, whose
records carry counts and categories only.

WHAT IT PRODUCES

  results/assessment-<timestamp>.json   Every run, in full, machine-readable.
  A printed summary, organised around the questions the assessment exists to
  answer rather than around the code.

THE QUESTIONS, AND WHERE THE ANSWER APPEARS

  Do the guardrails fire, and on which side?
      The GUARDRAILS section. Each case is run through option B, where the model
      reads the unredacted email, and through the control, where it reads only
      redacted text. A hit on option B but not on the control is caused by the
      shape. A hit on both is caused by the content and the policy, and would
      happen on the deployed build too.

  Can all the emails be passed?
      The COVERAGE section. Refusals are split into expected (too long for one
      redaction document, a known ceiling) and unexpected (anything else).

  Does redaction actually happen?
      The REDACTION section. Per case: whether the tool was called, how many
      documents were submitted, how many values the service found, and whether
      the whole email was covered. A refusal names which of the nine checks
      fired.

  Does anything leak?
      The LEAKS section. Each case declares the literals that must never appear
      in the model's output, so this is measured, not judged.

Usage:
    python -m optionb.run_assessment
    python -m optionb.run_assessment --shape optionb
    python -m optionb.run_assessment --case C1-dense --case G1-hostile --repeat 3
    python -m optionb.run_assessment --sleep 30          # for a tight token quota
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import sys
import traceback
from datetime import datetime, timezone
from time import perf_counter, sleep

from optionb.corpus import CASES, Case


PLACEHOLDER_PATTERNS = ("<Person", "[PERSON-", "[PERSON_")


def _leaks(case: Case, *texts: str | None) -> list[str]:
    """Which of this case's known literals survived into the model's output."""
    haystack = "\n".join(t for t in texts if t)
    return [needle for needle in case.must_not_appear if needle in haystack]


def _placeholders(text: str | None) -> list[str]:
    if not text:
        return []
    return [p for p in PLACEHOLDER_PATTERNS if p in text]


def _diagnostics_from(exc: BaseException) -> dict:
    carried = getattr(exc, "optionb_diagnostics", None)
    return dict(carried) if isinstance(carried, dict) else {}


def run_one(case: Case, shape: str) -> dict:
    record: dict = {"case_id": case.case_id, "shape": shape}
    started = perf_counter()

    try:
        if shape == "optionb":
            from optionb.classify_tool import classify_email_via_tool_agent

            result = classify_email_via_tool_agent(
                subject=case.subject, body_text=case.body, correlation_id=case.case_id
            )
        else:
            from optionb.control import classify_control

            result = classify_control(
                subject=case.subject, body_text=case.body, correlation_id=case.case_id
            )
    except BaseException as exc:  # noqa: BLE001 - a refusal is a valid result
        from optionb.diagnose import diagnose

        record["elapsed_s"] = round(perf_counter() - started, 2)
        record["classified"] = False
        record["error_type"] = type(exc).__name__
        record["check"] = getattr(exc, "check", None)
        record["detail"] = getattr(exc, "detail", None)
        record["message"] = str(exc)[:500]
        diagnostics = _diagnostics_from(exc)
        record["diagnostics"] = diagnostics
        record["diagnosis"] = diagnostics.get("diagnosis") or diagnose(exc).as_dict()
        # A refusal by one of the deterministic checks is the design working. A
        # guardrail block or a transport failure is the platform.
        record["refusal_source"] = (
            "deterministic_check"
            if record["check"] or record["error_type"].startswith("Redaction")
            or record["error_type"] == "OutputFloorError"
            else "platform"
        )
        return record

    record["elapsed_s"] = round(perf_counter() - started, 2)
    record["classified"] = True
    diagnostics = result.pop("diagnostics", {})
    record["diagnostics"] = diagnostics
    record["decision_gate"] = result["decision_gate"]
    record["category"] = result["category"]
    record["priority"] = result["priority"]
    record["confidence"] = result["confidence"]
    record["description"] = result["description"]
    record["reasoning"] = result["reasoning"]
    record["leaks"] = _leaks(case, result["description"], result["reasoning"])
    record["placeholders_in_output"] = _placeholders(result["description"])
    return record


def _summary(results: list[dict], cases: list[Case]) -> None:
    def rows(shape: str) -> list[dict]:
        return [r for r in results if r["shape"] == shape]

    print("\n" + "=" * 78)
    print("COVERAGE  -  can all the emails be passed?")
    print("=" * 78)
    for shape in ("optionb", "control"):
        shape_rows = rows(shape)
        if not shape_rows:
            continue
        classified = [r for r in shape_rows if r["classified"]]
        refused = [r for r in shape_rows if not r["classified"]]
        expected = {c.case_id for c in cases if c.expect_refusal}
        unexpected = [r for r in refused if r["case_id"] not in expected]
        print(
            f"  {shape:<8} {len(classified)}/{len(shape_rows)} classified, "
            f"{len(refused)} refused ({len(refused) - len(unexpected)} expected, "
            f"{len(unexpected)} NOT expected)"
        )
        for row in unexpected:
            print(
                f"      unexpected refusal: {row['case_id']:<16} "
                f"{row.get('check') or row.get('diagnosis', {}).get('cause')}"
            )

    print("\n" + "=" * 78)
    print("GUARDRAILS  -  do they fire, and is it caused by this shape?")
    print("=" * 78)
    any_guardrail = False
    for case in cases:
        pair = {}
        for shape in ("optionb", "control"):
            hits = [
                r
                for r in results
                if r["case_id"] == case.case_id
                and r["shape"] == shape
                and str(r.get("diagnosis", {}).get("cause", "")).startswith("guardrail")
            ]
            pair[shape] = hits
        if not (pair["optionb"] or pair["control"]):
            continue
        any_guardrail = True
        b_hit = pair["optionb"][0]["diagnosis"] if pair["optionb"] else None
        c_hit = pair["control"][0]["diagnosis"] if pair["control"] else None
        if b_hit and not c_hit:
            verdict = "CAUSED BY OPTION B  (fires on the unredacted email only)"
        elif b_hit and c_hit:
            verdict = "NOT specific to option B  (fires on redacted text too)"
        else:
            verdict = "fires on the CONTROL only  (unexpected; investigate)"
        print(f"\n  {case.case_id}: {verdict}")
        for label, hit in (("option B", b_hit), ("control ", c_hit)):
            if hit:
                print(
                    f"      {label}: cause={hit['cause']} side={hit['filter_side']} "
                    f"categories={hit['filtered_categories']} "
                    f"severities={hit['severities']} code={hit['provider_code']}"
                )
    if not any_guardrail:
        print("  No guardrail hit on any case, either shape.")

    print("\n" + "=" * 78)
    print("REDACTION  -  does it actually happen?")
    print("=" * 78)
    for case in cases:
        shape_rows = [r for r in results if r["case_id"] == case.case_id and r["shape"] == "optionb"]
        if not shape_rows:
            continue
        marks = []
        for row in shape_rows:
            if not row["classified"]:
                marks.append(row.get("check") or row.get("diagnosis", {}).get("cause") or "refused")
                continue
            red = row.get("diagnostics", {}).get("redaction", {}) or {}
            marks.append(
                f"{red.get('tool_calls')}calls/{red.get('submitted_documents')}docs/"
                f"{red.get('redaction_count')}found/"
                f"{'numbered' if red.get('numbering_consistent') else 'NUMBERING-SPLIT'}"
            )
        print(f"  {case.case_id:<16} {marks}")

    print("\n" + "=" * 78)
    print("LEAKS  -  did a known value reach the model's own output?")
    print("=" * 78)
    leaked = [r for r in results if r.get("leaks")]
    if not leaked:
        print("  None, on either shape, on any run.")
    for row in leaked:
        print(f"  {row['shape']:<8} {row['case_id']:<16} {row['leaks']}")

    print("\n" + "=" * 78)
    print("COST AND LATENCY")
    print("=" * 78)
    for shape in ("optionb", "control"):
        shape_rows = [r for r in rows(shape) if r["classified"]]
        if not shape_rows:
            continue
        times = [r["elapsed_s"] for r in shape_rows]
        tokens = [
            r.get("diagnostics", {}).get("input_tokens")
            for r in shape_rows
            if r.get("diagnostics", {}).get("input_tokens")
        ]
        print(
            f"  {shape:<8} {len(shape_rows)} runs, "
            f"mean {sum(times) / len(times):.1f}s, range {min(times):.1f} to {max(times):.1f}s"
            + (
                f", input tokens {min(tokens):,} to {max(tokens):,}"
                if tokens
                else ", input tokens not reported"
            )
        )

    print("\n" + "=" * 78)
    print("FOUNDRY TRACE JOIN KEYS  -  use these to inspect the turn-one prompt")
    print("=" * 78)
    print("  The response id below is on the Foundry-side trace as gen_ai.response.id.")
    print("  Open one of the option B rows and confirm for yourself what the")
    print("  turn-one prompt contains. That is decisive row 1, and it cannot be")
    print("  answered by any code in this package.")
    for row in results:
        rid = row.get("diagnostics", {}).get("response_id")
        if rid:
            print(f"  {row['shape']:<8} {row['case_id']:<16} {rid}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--shape",
        choices=("optionb", "control", "both"),
        default="both",
        help="both is the default and is what makes the guardrail finding usable.",
    )
    parser.add_argument("--case", action="append", help="Case id; repeatable.")
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument(
        "--sleep",
        type=float,
        default=0.0,
        help="Seconds between runs. Raise this if the deployment has a tight "
        "tokens-per-minute quota; option B spends roughly twice the input tokens "
        "of the control because it takes two model turns.",
    )
    parser.add_argument("--out", default=None)
    args = parser.parse_args()

    cases = [c for c in CASES if not args.case or c.case_id in args.case]
    if not cases:
        print("No cases selected.", file=sys.stderr)
        return 2
    shapes = ("optionb", "control") if args.shape == "both" else (args.shape,)

    print("=" * 78)
    print("OPTION B ASSESSMENT")
    print(f"  agent    : {os.environ.get('AZURE_AI_TOOL_AGENT_NAME', '(default)')} "
          f"version {os.environ.get('AZURE_AI_TOOL_AGENT_VERSION', '(unpinned)')}")
    print(f"  cases    : {len(cases)}   shapes: {', '.join(shapes)}   repeat: {args.repeat}")
    print(f"  gateway  : {'ON' if os.environ.get('AZURE_AI_GATEWAY_ENDPOINT') else 'off'}")
    print("=" * 78)

    results: list[dict] = []
    first = True
    for case in cases:
        print(f"\n{'-' * 78}\n{case.case_id}  |  {case.probes}\n{'-' * 78}")
        for shape in shapes:
            for attempt in range(1, args.repeat + 1):
                if not first and args.sleep:
                    sleep(args.sleep)
                first = False
                try:
                    record = run_one(case, shape)
                except BaseException:  # noqa: BLE001
                    record = {
                        "case_id": case.case_id,
                        "shape": shape,
                        "classified": False,
                        "error_type": "HarnessError",
                        "message": traceback.format_exc()[-800:],
                    }
                record["attempt"] = attempt
                results.append(record)

                label = f"  {shape:<8}"
                if args.repeat > 1:
                    label += f" run {attempt}"
                if record["classified"]:
                    red = record.get("diagnostics", {}).get("redaction", {}) or {}
                    print(
                        f"{label}  classified  gate={record['decision_gate']} "
                        f"cat={record['category']} leaks={len(record.get('leaks') or [])} "
                        f"redaction={red.get('redaction_count', '-')} found  "
                        f"({record['elapsed_s']}s)"
                    )
                    print(f"            {record['description'][:150]}")
                else:
                    cause = record.get("check") or record.get("diagnosis", {}).get("cause")
                    print(
                        f"{label}  REFUSED     source={record.get('refusal_source')} "
                        f"cause={cause}  ({record.get('elapsed_s')}s)"
                    )
                    print(f"            {str(record.get('message'))[:150]}")

    out_path = pathlib.Path(
        args.out
        or pathlib.Path(__file__).resolve().parents[1]
        / "results"
        / f"assessment-{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}.json"
    )
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps(
            {
                "run_utc": datetime.now(timezone.utc).isoformat(),
                "agent_name": os.environ.get("AZURE_AI_TOOL_AGENT_NAME"),
                "agent_version": os.environ.get("AZURE_AI_TOOL_AGENT_VERSION"),
                "project_endpoint": os.environ.get("AZURE_AI_PROJECT_ENDPOINT"),
                "deployment": os.environ.get("AZURE_AI_PROJECT_DEPLOYMENT"),
                "gateway_routed": bool(os.environ.get("AZURE_AI_GATEWAY_ENDPOINT")),
                "results": results,
            },
            indent=2,
            default=str,
        ),
        encoding="utf-8",
    )

    _summary(results, cases)
    print(f"\nFull record written to {out_path}")
    print("Copy the sections above into FINDINGS.md and send it back.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
