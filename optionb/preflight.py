"""Run this first. It answers the preconditions without spending a model call.

Eleven checks, cheapest first, each printed as PASS, FAIL or SKIP with the reason.
Every one of them has failed for somebody at least once, and several of them fail
in ways that look like something else if you find out about them later:

  A network-blocked Language endpoint fails as a tool error with no mention of
  networking. A wrong token audience fails as 401 on a role that is correctly
  assigned. A missing entityMask policy silently returns asterisk masks instead,
  which hides the values but makes every person look identical to the model.

So they are all checked up front, and the output of this script is the first
section of the findings report.

Usage:
    python -m optionb.preflight
    python -m optionb.preflight --json results/preflight.json
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import sys
import urllib.error
import urllib.request
from typing import Any, Callable

from optionb.contract import (
    AZURE_PII_CATEGORIES,
    DEFAULT_API_VERSION,
    DOCUMENT_CHUNK_SIZE,
    TOKEN_SCOPE,
)


RESULTS: list[dict] = []


def _record(name: str, status: str, detail: str, extra: dict | None = None) -> None:
    RESULTS.append({"check": name, "status": status, "detail": detail, **(extra or {})})
    mark = {"PASS": "PASS", "FAIL": "FAIL", "WARN": "WARN", "SKIP": "SKIP"}[status]
    print(f"[{mark}] {name}\n       {detail}")


def _check(name: str) -> Callable:
    def decorator(fn: Callable) -> Callable:
        def wrapper(*args, **kwargs):
            try:
                return fn(*args, **kwargs)
            except Exception as exc:  # noqa: BLE001
                _record(name, "FAIL", f"{type(exc).__name__}: {str(exc)[:300]}")
                return None

        wrapper.check_name = name  # type: ignore[attr-defined]
        return wrapper

    return decorator


def _env(name: str) -> str:
    return os.environ.get(name, "").strip()


# ---------------------------------------------------------------------------


def check_env() -> bool:
    required = (
        "AZURE_AI_PROJECT_ENDPOINT",
        "AZURE_AI_PROJECT_DEPLOYMENT",
        "AZURE_AI_LANGUAGE_ENDPOINT",
    )
    missing = [name for name in required if not _env(name)]
    if missing:
        _record(
            "1. Environment variables",
            "FAIL",
            f"Not set: {', '.join(missing)}. See README.md, section Running it.",
        )
        return False
    _record(
        "1. Environment variables",
        "PASS",
        f"project={_env('AZURE_AI_PROJECT_ENDPOINT')[:70]} "
        f"deployment={_env('AZURE_AI_PROJECT_DEPLOYMENT')}",
    )
    return True


@_check("2. Sign-in and token for the Foundry project surface")
def check_project_token() -> Any:
    from optionb.classify_tool import _credential

    token = _credential().get_token("https://ai.azure.com/.default")
    _record(
        "2. Sign-in and token for the Foundry project surface",
        "PASS",
        "Minted a token for audience https://ai.azure.com. This is the audience "
        "the project agent surface accepts; it refuses the Language audience.",
    )
    return token


@_check("3. Token for the Language surface")
def check_language_token() -> Any:
    from optionb.classify_tool import _credential

    token = _credential().get_token(TOKEN_SCOPE)
    _record(
        "3. Token for the Language surface",
        "PASS",
        f"Minted a token for {TOKEN_SCOPE}. Different audience from check 2, and "
        f"they are not interchangeable.",
    )
    return token


def _language_post(payload: dict, api_version: str, token: str) -> tuple[int, dict]:
    endpoint = _env("AZURE_AI_LANGUAGE_ENDPOINT").rstrip("/")
    request = urllib.request.Request(
        f"{endpoint}/language/:analyze-text?api-version={api_version}",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return response.status, json.load(response)
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read().decode("utf-8", "ignore"))
        except Exception:  # noqa: BLE001
            return exc.code, {}


def _pii_payload(texts: list[str], policy: dict | None = None) -> dict:
    parameters: dict[str, Any] = {
        "modelVersion": "latest",
        "piiCategories": list(AZURE_PII_CATEGORIES),
        "stringIndexType": "UnicodeCodePoint",
    }
    if policy is not None:
        parameters["redactionPolicy"] = policy
    return {
        "kind": "PiiEntityRecognition",
        "parameters": parameters,
        "analysisInput": {
            "documents": [
                {"id": str(i + 1), "language": "en", "text": t} for i, t in enumerate(texts)
            ]
        },
    }


@_check("4. The runtime identity can reach the Language data plane")
def check_language_reachable(token: str) -> bool:
    status, body = _language_post(
        _pii_payload(["Marcus Ellery called about account 4471902238."]),
        os.environ.get("AZURE_AI_LANGUAGE_API_VERSION", DEFAULT_API_VERSION),
        token,
    )
    if status == 200:
        _record(
            "4. The runtime identity can reach the Language data plane",
            "PASS",
            "A plain personal-data call succeeded from this machine. Note this "
            "proves YOUR identity can reach it; check 8 proves the Foundry "
            "account's identity can, which is a different thing.",
        )
        return True
    hint = ""
    if status in (401, 403):
        hint = (
            " Assign Cognitive Services User (or Cognitive Services Language "
            "Reader) on the Foundry account to the signed-in identity."
        )
    _record(
        "4. The runtime identity can reach the Language data plane",
        "FAIL",
        f"HTTP {status}. {json.dumps(body)[:200]}{hint}",
    )
    return False


@_check("5. entityMask redaction policy is available")
def check_entity_mask(token: str) -> bool:
    api_version = os.environ.get("AZURE_AI_LANGUAGE_API_VERSION", DEFAULT_API_VERSION)
    status, body = _language_post(
        _pii_payload(
            ["Marcus Ellery is treasurer. Marcus Ellery signed. Daniel Voss did not."],
            {"policyKind": "entityMask"},
        ),
        api_version,
        token,
    )
    if status != 200:
        _record(
            "5. entityMask redaction policy is available",
            "FAIL",
            f"HTTP {status} on api-version {api_version}. {json.dumps(body)[:250]} "
            f"Without entityMask the service returns asterisk masks, which hide "
            f"the values but make every person identical to the model. This shape "
            f"depends on it.",
        )
        return False
    redacted = (body.get("results", {}).get("documents") or [{}])[0].get("redactedText", "")
    tagged = "[PERSON-" in redacted or "[PERSON_" in redacted
    _record(
        "5. entityMask redaction policy is available",
        "PASS" if tagged else "FAIL",
        f"api-version {api_version} accepted the policy. Returned masking style: "
        f"{'numbered entity tags' if tagged else 'NOT entity tags, check the output'}. "
        f"Sample shape: {redacted[:90]!r}",
        {"redacted_sample_shape": redacted[:90]},
    )
    return tagged


@_check("6. entityMask numbering is per document, not per request")
def check_numbering_scope(token: str) -> None:
    api_version = os.environ.get("AZURE_AI_LANGUAGE_API_VERSION", DEFAULT_API_VERSION)
    status, body = _language_post(
        _pii_payload(
            [
                "Marcus Ellery is the treasurer. Daniel Voss is the manager.",
                "Daniel Voss signed it. Marcus Ellery confirmed.",
            ],
            {"policyKind": "entityMask"},
        ),
        api_version,
        token,
    )
    if status != 200:
        _record(
            "6. entityMask numbering is per document, not per request",
            "SKIP",
            f"HTTP {status}; cannot determine.",
        )
        return
    documents = body.get("results", {}).get("documents") or []
    texts = [d.get("redactedText", "") for d in documents]
    shared = len(texts) == 2 and texts[0].split("[PERSON-")[1][:1] != texts[1].split(
        "[PERSON-"
    )[1][:1]
    _record(
        "6. entityMask numbering is per document, not per request",
        "WARN",
        "Confirmed on the Zenon side that numbering RESTARTS per document, so a "
        "split email gives the same number to different people. Documents here: "
        f"{[t[:60] for t in texts]}. If the first tag in each document is the same "
        f"number for different people, numbering is per document and long emails "
        f"cannot keep placeholder identity.",
        {"per_document_samples": [t[:120] for t in texts], "differs": shared},
    )


@_check("7. Service request limits on this account")
def check_limits(token: str) -> None:
    api_version = os.environ.get("AZURE_AI_LANGUAGE_API_VERSION", DEFAULT_API_VERSION)
    findings = {}

    status, body = _language_post(
        _pii_payload(["filler"] * 6, {"policyKind": "entityMask"}), api_version, token
    )
    findings["six_documents"] = status
    six_rejected = status != 200

    status, body = _language_post(
        _pii_payload(["a" * 6000], {"policyKind": "entityMask"}), api_version, token
    )
    findings["six_thousand_characters"] = status
    oversized_rejected = status != 200 or bool(
        (body.get("results", {}) or {}).get("errors")
    )

    _record(
        "7. Service request limits on this account",
        "PASS",
        f"Six documents in one request: {'rejected' if six_rejected else 'ACCEPTED'}. "
        f"A 6,000-character document: {'rejected' if oversized_rejected else 'ACCEPTED'}. "
        f"The Zenon account rejects both, at five documents and 5,120 characters. "
        f"If this account is more generous the single-document ceiling of "
        f"{DOCUMENT_CHUNK_SIZE} can be raised.",
        findings,
    )


NAME = "8. The Foundry account's managed identity can reach Language"


@_check(NAME)
def check_account_identity() -> None:
    """Try to confirm the account's own identity holds a Language role.

    THIS IS THE PRECONDITION PEOPLE MISS, and it is a different question from
    check 4. Check 4 proves the signed-in user can reach the service. The tool
    call is made by the FOUNDRY ACCOUNT's managed identity, from Foundry's egress,
    and if that identity has no role on the account every tool call returns 401
    while check 4 keeps passing.

    Attempted through Azure Resource Manager, which needs reader access on the
    account and on its role assignments. Where that is not granted the check
    degrades to instructions rather than failing, because the assessment itself
    settles it: the first tool call either works or comes back as an auth
    diagnosis.
    """
    import json as _json
    import urllib.error
    import urllib.request

    from optionb.classify_tool import _credential

    advice = (
        "Confirm in the portal: the Foundry account has a system-assigned managed "
        "identity, and that identity holds Cognitive Services User (or Cognitive "
        "Services Language Reader) on the SAME account. If it does not, every tool "
        "call returns 401 while check 4 still passes."
    )

    endpoint = _env("AZURE_AI_LANGUAGE_ENDPOINT")
    account = endpoint.split("//", 1)[-1].split(".", 1)[0] if "//" in endpoint else ""
    if not account:
        _record(NAME, "SKIP", f"Could not derive the account name. {advice}")
        return

    token = _credential().get_token("https://management.azure.com/.default").token

    def arm(url: str) -> tuple[int, dict]:
        request = urllib.request.Request(
            url, headers={"Authorization": f"Bearer {token}"}, method="GET"
        )
        try:
            with urllib.request.urlopen(request, timeout=45) as response:
                return response.status, _json.load(response)
        except urllib.error.HTTPError as exc:
            return exc.code, {}
        except Exception:  # noqa: BLE001
            return 0, {}

    # A direct GET on the account, not a listing.
    #
    # Listing accounts by subscription or by resource group returns an empty set
    # for an identity that holds resource-group Contributor rather than
    # subscription-level read, while a GET on the account itself succeeds for the
    # same identity. So the account is FOUND by trying its address in each visible
    # resource group rather than by asking for a list. Set
    # AZURE_AI_ACCOUNT_RESOURCE_ID to skip the search entirely, which is the
    # sensible thing on a large tenant.
    target = None
    explicit = _env("AZURE_AI_ACCOUNT_RESOURCE_ID")
    if explicit:
        status, payload = arm(
            f"https://management.azure.com{explicit.rstrip('/')}?api-version=2024-10-01"
        )
        if status != 200:
            _record(
                NAME,
                "SKIP",
                f"AZURE_AI_ACCOUNT_RESOURCE_ID is set but not readable (HTTP {status}). {advice}",
            )
            return
        target = payload
    else:
        status, subscriptions = arm(
            "https://management.azure.com/subscriptions?api-version=2022-12-01"
        )
        if status != 200:
            _record(
                NAME, "SKIP", f"No Azure Resource Manager access (HTTP {status}). {advice}"
            )
            return
        searched = 0
        for subscription in subscriptions.get("value", []):
            sub_id = subscription.get("subscriptionId")
            found, groups = arm(
                f"https://management.azure.com/subscriptions/{sub_id}"
                f"/resourcegroups?api-version=2021-04-01"
            )
            if found != 200:
                continue
            for group in groups.get("value", []):
                searched += 1
                if searched > 60:
                    break
                status, payload = arm(
                    f"https://management.azure.com{group.get('id')}"
                    f"/providers/Microsoft.CognitiveServices/accounts/{account}"
                    f"?api-version=2024-10-01"
                )
                if status == 200:
                    target = payload
                    break
            if target:
                break

    if not target:
        _record(
            NAME,
            "SKIP",
            f"Account {account!r} was not found in any visible resource group. Set "
            f"AZURE_AI_ACCOUNT_RESOURCE_ID to its full resource identifier to check "
            f"this properly. {advice}",
        )
        return

    principal = (target.get("identity") or {}).get("principalId")
    if not principal:
        _record(
            NAME,
            "FAIL",
            f"Account {account!r} has NO system-assigned managed identity. Enable it, "
            f"then grant it a Language role on the account. Without an identity the "
            f"OpenAPI tool has nothing to authenticate as.",
        )
        return

    scope = target.get("id", "")
    status, assignments = arm(
        f"https://management.azure.com{scope}/providers/Microsoft.Authorization"
        f"/roleAssignments?api-version=2022-04-01"
        f"&$filter=principalId+eq+'{principal}'"
    )
    if status != 200:
        _record(
            NAME,
            "SKIP",
            f"Account has a managed identity ({principal[:8]}...), but role "
            f"assignments are not readable by this identity (HTTP {status}). {advice}",
        )
        return

    # Role definition identifiers rather than display names: names get renamed,
    # identifiers do not. Cognitive Services User, then Language Reader.
    wanted = {
        "a97b65f3-24c7-4388-baec-2e87135dc908": "Cognitive Services User",
        "f2310ca1-dc64-4889-bb49-c8e0fa3d47a8": "Cognitive Services Language Reader",
    }
    held = []
    for assignment in assignments.get("value", []):
        definition = (assignment.get("properties") or {}).get("roleDefinitionId", "")
        role_id = definition.rsplit("/", 1)[-1].casefold()
        if role_id in wanted:
            held.append(wanted[role_id])
    total = len(assignments.get("value", []))

    if held:
        _record(
            NAME,
            "PASS",
            f"Account managed identity {principal[:8]}... holds {', '.join(sorted(set(held)))} "
            f"on the account. The tool call has what it needs; whether it can REACH "
            f"the endpoint over the network is a separate matter and the assessment "
            f"settles that.",
            {"principal_id": principal, "roles_held": sorted(set(held))},
        )
    else:
        _record(
            NAME,
            "FAIL",
            f"Account managed identity {principal[:8]}... has {total} role "
            f"assignment(s) on the account but none of them is Cognitive Services "
            f"User or Cognitive Services Language Reader. Every tool call will "
            f"return 401.",
            {"principal_id": principal, "assignments_at_scope": total},
        )


@_check("9. The agent can be published")
def check_publish_permission() -> None:
    from azure.ai.projects import AIProjectClient

    from optionb.classify_tool import _credential

    client = AIProjectClient(
        endpoint=_env("AZURE_AI_PROJECT_ENDPOINT"), credential=_credential()
    )
    names = [getattr(a, "name", "?") for a in client.agents.list()]
    _record(
        "9. The agent can be published",
        "PASS",
        f"Listed {len(names)} agent(s) in the project, so the project data plane is "
        f"reachable. Creating a VERSION additionally needs Foundry Project Manager; "
        f"if publish_agent.py returns 403, that is the role to request.",
        {"existing_agents": names[:20]},
    )


@_check("10. The model deployment answers")
def check_deployment() -> None:
    from optionb.classify_tool import make_client

    client = make_client()
    completion = client.responses.create(
        model=_env("AZURE_AI_PROJECT_DEPLOYMENT"),
        input=[{"role": "user", "content": "Reply with the single word ready.", "type": "message"}],
    )
    _record(
        "10. The model deployment answers",
        "PASS",
        f"Deployment {_env('AZURE_AI_PROJECT_DEPLOYMENT')} responded "
        f"(status {getattr(completion, 'status', '?')}). Gateway routing: "
        f"{'ON' if _env('AZURE_AI_GATEWAY_ENDPOINT') else 'off'}.",
    )


@_check("11. Corpus and instruction sizes")
def check_sizes() -> None:
    from optionb.corpus import CASES
    from optionb.instructions import TOOL_INSTRUCTIONS, agent_instructions

    instructions = agent_instructions()
    rows = []
    for case in CASES:
        required = f"Subject: {case.subject}\n\n{case.body}"
        rows.append(
            {
                "case": case.case_id,
                "characters": len(required),
                "fits_one_document": len(required) <= DOCUMENT_CHUNK_SIZE,
            }
        )
    over = [r["case"] for r in rows if not r["fits_one_document"]]
    _record(
        "11. Corpus and instruction sizes",
        "PASS",
        f"Instructions {len(instructions):,} characters, of which the tool block is "
        f"{len(TOOL_INSTRUCTIONS):,}. {len(CASES)} cases; {len(over)} exceed the "
        f"single-document ceiling and are expected to be refused: {over}",
        {"cases": rows, "instruction_characters": len(instructions)},
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", default=None, help="Write the results to this path.")
    args = parser.parse_args()

    print("=" * 78)
    print("OPTION B PREFLIGHT")
    print("=" * 78)

    if not check_env():
        return 2

    check_project_token()
    language_token = check_language_token()
    token_value = getattr(language_token, "token", None)

    if token_value:
        check_language_reachable(token_value)
        check_entity_mask(token_value)
        check_numbering_scope(token_value)
        check_limits(token_value)
    else:
        for name in (
            "4. The runtime identity can reach the Language data plane",
            "5. entityMask redaction policy is available",
            "6. entityMask numbering is per document, not per request",
            "7. Service request limits on this account",
        ):
            _record(name, "SKIP", "No Language token; earlier check failed.")

    check_account_identity()
    check_publish_permission()
    check_deployment()
    check_sizes()

    failures = [r for r in RESULTS if r["status"] == "FAIL"]
    print("\n" + "=" * 78)
    print(f"{len(RESULTS)} checks: {len(RESULTS) - len(failures)} not failing, {len(failures)} FAILED")
    for row in failures:
        print(f"  FAILED: {row['check']}")
    print("=" * 78)

    if args.json:
        path = pathlib.Path(args.json)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(RESULTS, indent=2), encoding="utf-8")
        print(f"Written to {path}")

    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
