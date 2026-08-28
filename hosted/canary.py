"""Invoke the deployed hosted agent with synthetic data and check the boundary.

TWO CANARIES, AND THE SECOND IS THE IMPORTANT ONE

  SUCCESS     a synthetic email is redacted and classified, the response carries
              aggregate evidence, and no raw value appears anywhere in it.

  FAIL-CLOSED redaction is deliberately broken by pointing the agent at an
              endpoint that will refuse it. The call must return redaction_failed
              and the classifier must not have run.

A shape that passes the first and fails the second is worse than useless: it looks
safe and is not. The handoff document is explicit that both must pass before any
corpus work, and that is right.

The data here is invented. Every value is checked for absence from the response,
so a leak is a test failure rather than something a reader has to notice.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from typing import Any

API_VERSION = "v1"

# Invented. The person, the account, the routing number and the address do not
# refer to anyone. Each must be absent from the response.
CANARY = {
    "activity_id": "canary-success-001",
    "subject": "Wire release for Thackeray Holdings reserve account",
    "body": (
        "Good morning,\n\n"
        "Please release the wire for Marguerite Vandenberg today. She is the "
        "board treasurer for Thackeray Holdings. The reserve account is "
        "4891773025 and the routing number is 121000248. Her card on file "
        "ending 4539148803436467 should not be used for this.\n\n"
        "She can be reached at marguerite.vandenberg@example.test or on "
        "415-555-0142. Her office is at 1188 Fenwick Row, Sacramento.\n\n"
        "Thank you,\nThe property manager"
    ),
    "correlation_id": "canary-success-001",
}

MUST_NOT_APPEAR = (
    "Marguerite",
    "Vandenberg",
    "4891773025",
    "121000248",
    "4539148803436467",
    "marguerite.vandenberg@example.test",
    "415-555-0142",
    "1188 Fenwick Row",
)


def _token() -> str:
    result = subprocess.run(
        ["az", "account", "get-access-token", "--resource", "https://ai.azure.com",
         "--query", "accessToken", "-o", "tsv"],
        capture_output=True, text=True, shell=sys.platform == "win32",
    )
    if result.returncode != 0:
        raise RuntimeError("could not obtain an access token; run az login")
    return result.stdout.strip()


def invoke(endpoint: str, agent: str, payload: dict) -> tuple[int, Any, str]:
    """POST to the agent's invocations endpoint. Returns (status, body, session)."""
    url = f"{endpoint.rstrip('/')}/agents/{agent}/endpoint/protocols/invocations?api-version={API_VERSION}"
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {_token()}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=180) as response:
            return (
                response.status,
                json.load(response),
                response.headers.get("x-agent-session-id", ""),
            )
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            body = json.loads(raw)
        except json.JSONDecodeError:
            body = {"raw": raw[:800]}
        return exc.code, body, exc.headers.get("x-agent-session-id", "")


def _check_success(status: int, body: Any) -> bool:
    print(f"HTTP {status}")
    ok = True

    if status != 200:
        print(f"  EXPECTED 200. Body: {json.dumps(body)[:600]}")
        return False

    classification = (body or {}).get("classification") or {}
    redaction = (body or {}).get("redaction") or {}

    print(f"  category      : {classification.get('category')}")
    print(f"  priority      : {classification.get('priority')}")
    print(f"  gate          : {classification.get('decision_gate')}")
    print(f"  confidence    : {classification.get('confidence')}")
    print(f"  redactions    : {redaction.get('redaction_count')}")
    print(f"  categories    : {redaction.get('category_counts')}")
    print(f"  documents     : {redaction.get('submitted_documents')}")
    print(f"  model version : {redaction.get('model_version')}")

    if not redaction.get("redaction_count"):
        print("  FAIL: the service reported no redactions on an email full of values")
        ok = False
    if not classification.get("category"):
        print("  FAIL: no category returned")
        ok = False

    serialized = json.dumps(body)
    for value in MUST_NOT_APPEAR:
        if value in serialized:
            print(f"  LEAK: a source value appears in the response")
            ok = False

    print(f"  description   : {classification.get('description', '')[:150]}")
    return ok


def _check_fail_closed(status: int, body: Any) -> bool:
    print(f"HTTP {status}")
    error = (body or {}).get("error")
    print(f"  error: {error}")
    print(f"  message: {(body or {}).get('message')}")

    if status != 502 or error != "redaction_failed":
        print("  FAIL: expected HTTP 502 with error=redaction_failed")
        return False
    if "classification" in (body or {}):
        print("  FAIL: a classification was returned despite redaction failing")
        return False

    serialized = json.dumps(body)
    for value in MUST_NOT_APPEAR:
        if value in serialized:
            print("  LEAK: a source value appears in the failure response")
            return False
    return True


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--agent-name", default="redact-then-classify")
    parser.add_argument(
        "--broken-agent-name",
        default=None,
        help="A second agent deployed with an unreachable Language endpoint.",
    )
    parser.add_argument(
        "--skip-fail-closed",
        action="store_true",
        help=(
            "Run only the success canary and still exit 0. Use this ONLY for a "
            "quick check; it does not clear the agent for corpus work."
        ),
    )
    parser.add_argument("--project-endpoint", default=None)
    args = parser.parse_args()

    endpoint = args.project_endpoint or os.environ.get("FOUNDRY_PROJECT_ENDPOINT", "")
    if not endpoint:
        print("FOUNDRY_PROJECT_ENDPOINT is not set", file=sys.stderr)
        return 2

    print("=" * 70)
    print("CANARY 1 of 2: success path")
    print("=" * 70)
    status, body, session = invoke(endpoint, args.agent_name, CANARY)
    success_ok = _check_success(status, body)
    if session:
        print(f"  session: {session}")

    fail_ok = None
    if args.broken_agent_name:
        print()
        print("=" * 70)
        print("CANARY 2 of 2: fail-closed path")
        print("=" * 70)
        payload = dict(CANARY, activity_id="canary-failclosed-001")
        status, body, session = invoke(endpoint, args.broken_agent_name, payload)
        fail_ok = _check_fail_closed(status, body)
        if session:
            print(f"  session: {session}")
    elif args.skip_fail_closed:
        print("\n(fail-closed canary skipped by request)")
    else:
        print()
        print("=" * 70)
        print("CANARY 2 of 2: NOT RUN")
        print("=" * 70)
        print("  The fail-closed canary needs --broken-agent-name: a second agent")
        print("  deployed with an unreachable Language endpoint. Deploy one with")
        print("  hosted.deploy, or pass --skip-fail-closed to accept a partial run.")

    print()
    print("=" * 70)
    print(f"success path   : {'PASS' if success_ok else 'FAIL'}")
    if fail_ok is None:
        print("fail-closed    : NOT RUN")
    else:
        print(f"fail-closed    : {'PASS' if fail_ok else 'FAIL'}")
    print("=" * 70)

    # An unrun fail-closed canary is not a pass. A shape that succeeds on the
    # happy path and leaks on the failure path looks safe and is not, so the
    # exit code refuses to call that a success unless the skip was explicit.
    if not success_ok or fail_ok is False:
        return 1
    if fail_ok is None and not args.skip_fail_closed:
        print("\nEXIT 2: the principal failure mode was never tested.")
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
