"""Package the hosted agent as a deterministic ZIP and deploy it.

WHY REST AND NOT THE SDK. azure-ai-projects 2.5.0 exposes create_version and
create_version_from_manifest but NOT create_version_from_code, which the Foundry
documentation describes. The multipart REST endpoint documented alongside it is
present and is what this uses. Checked against the installed SDK and against
Microsoft documentation: 2026-08-29.

DETERMINISTIC ZIP. Fixed timestamps, fixed permissions, sorted entries. The
SHA-256 of the archive therefore identifies exactly the source that was uploaded,
which is what makes "what is actually running" an answerable question. The service
stores the digest and echoes it on code:download, and it uses content-addressable
versioning: an identical repost returns the existing version instead of minting a
new one.

WHAT IS NOT IN THE ZIP. Corpus data, results, tests, credentials, the local venv,
and the assessment harness. The container needs the handler, the redactor, the
shared contract, the prompt and the taxonomy, and nothing else.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import Any

_HERE = Path(__file__).resolve().parent
_ROOT = _HERE.parent

# Every file that goes into the container, relative to the package root.
# Listed explicitly rather than globbed: a glob is how corpus data ends up
# deployed by accident.
SOURCE_FILES = (
    "main.py",
    "requirements.txt",
    "hosted/__init__.py",
    "hosted/main.py",
    "hosted/redaction.py",
    "hosted/redact_then_classify.py",
    "optionb/__init__.py",
    "optionb/contract.py",
    "optionb/output_floor.py",
    "optionb/classification_output.py",
    "optionb/instructions.py",
    "optionb/knowledge/__init__.py",
    "optionb/knowledge/grounding_source.py",
    "optionb/knowledge/subject_reference.jsonl",
    "optionb/prompts/system_v7.txt",
)

# A fixed DOS timestamp (1980-01-01) so the archive does not change when the
# files' mtimes do.
_FIXED_DATE = (1980, 1, 1, 0, 0, 0)

RUNTIME = "python_3_13"
API_VERSION = "v1"


def build_zip() -> tuple[bytes, str]:
    """Build the deployment archive in memory. Returns (bytes, sha256 hex)."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for relative in sorted(SOURCE_FILES):
            source = _ROOT / relative
            if not source.is_file():
                raise FileNotFoundError(f"missing source file: {relative}")
            info = zipfile.ZipInfo(relative, date_time=_FIXED_DATE)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            archive.writestr(info, source.read_bytes())
    data = buffer.getvalue()
    return data, hashlib.sha256(data).hexdigest()


def _token(resource: str) -> str:
    """An access token from the signed-in az CLI identity."""
    result = subprocess.run(
        [
            "az",
            "account",
            "get-access-token",
            "--resource",
            resource,
            "--query",
            "accessToken",
            "-o",
            "tsv",
        ],
        capture_output=True,
        text=True,
        shell=sys.platform == "win32",
    )
    if result.returncode != 0:
        raise RuntimeError("could not obtain an access token; run az login")
    return result.stdout.strip()


def _multipart(metadata: dict[str, Any], zip_bytes: bytes, name: str) -> tuple[bytes, str]:
    """Build the two-part multipart body the create/update endpoints expect."""
    boundary = "----wabhostedagent" + hashlib.sha256(zip_bytes).hexdigest()[:16]
    parts: list[bytes] = []

    parts.append(f"--{boundary}\r\n".encode())
    parts.append(b'Content-Disposition: form-data; name="metadata"\r\n')
    parts.append(b"Content-Type: application/json\r\n\r\n")
    parts.append(json.dumps(metadata).encode("utf-8"))
    parts.append(b"\r\n")

    parts.append(f"--{boundary}\r\n".encode())
    parts.append(
        f'Content-Disposition: form-data; name="code"; filename="{name}.zip"\r\n'.encode()
    )
    parts.append(b"Content-Type: application/zip\r\n\r\n")
    parts.append(zip_bytes)
    parts.append(b"\r\n")

    parts.append(f"--{boundary}--\r\n".encode())
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def definition(
    *,
    language_endpoint: str,
    project_endpoint: str,
    deployment: str,
    cpu: str,
    memory: str,
) -> dict[str, Any]:
    """The agent definition. Note what is absent: any credential of any kind."""
    return {
        "description": "Redacts an email with Azure AI Language, then classifies it.",
        "definition": {
            "kind": "hosted",
            "protocol_versions": [{"protocol": "invocations", "version": "1.0.0"}],
            "cpu": cpu,
            "memory": memory,
            "code_configuration": {
                "runtime": RUNTIME,
                "entry_point": ["python", "main.py"],
                "dependency_resolution": "remote_build",
            },
            "environment_variables": {
                "AZURE_AI_LANGUAGE_ENDPOINT": language_endpoint,
                "FOUNDRY_PROJECT_ENDPOINT": project_endpoint,
                "AZURE_AI_PROJECT_DEPLOYMENT": deployment,
                # Inside the container the credential must be the instance
                # identity, which only DefaultAzureCredential reaches.
                "USE_DEFAULT_AZURE_CREDENTIAL": "1",
            },
        },
    }


def deploy(args: argparse.Namespace) -> int:
    zip_bytes, digest = build_zip()
    print(f"package: {len(zip_bytes):,} bytes  sha256={digest}")
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as archive:
        for name in sorted(archive.namelist()):
            print(f"  {name}")

    if args.classifier_agent and args.agent_name == args.classifier_agent:
        print(
            "\nREFUSED: the hosted agent must not reuse the classifier agent name.",
            file=sys.stderr,
        )
        return 2

    metadata = definition(
        language_endpoint=args.language_endpoint,
        project_endpoint=args.project_endpoint,
        deployment=args.deployment,
        cpu=args.cpu,
        memory=args.memory,
    )

    if args.dry_run:
        print("\n--dry-run: nothing uploaded. Definition:")
        print(json.dumps(metadata, indent=2))
        return 0

    import urllib.error
    import urllib.request

    token = _token("https://ai.azure.com")
    body, content_type = _multipart(metadata, zip_bytes, args.agent_name)

    base = args.project_endpoint.rstrip("/")
    if args.update:
        url = f"{base}/agents/{args.agent_name}?api-version={API_VERSION}"
        headers = {}
    else:
        url = f"{base}/agents?api-version={API_VERSION}"
        headers = {"x-ms-agent-name": args.agent_name}

    headers.update(
        {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "Content-Type": content_type,
            "x-ms-code-zip-sha256": digest,
        }
    )

    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=300) as response:
            created = json.load(response)
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:1200]
        print(f"\nHTTP {exc.code} from Foundry:\n{detail}", file=sys.stderr)
        return 1

    version = created.get("version") or (created.get("versions") or {}).get(
        "latest", {}
    ).get("version")
    print(f"\ncreated agent={args.agent_name} version={version}")
    print("poll with: python -m hosted.deploy --status --agent-name " + args.agent_name)
    return 0


def status(args: argparse.Namespace) -> int:
    import urllib.error
    import urllib.request

    token = _token("https://ai.azure.com")
    base = args.project_endpoint.rstrip("/")
    url = f"{base}/agents/{args.agent_name}?api-version={API_VERSION}"
    request = urllib.request.Request(
        url, headers={"Authorization": f"Bearer {token}"}, method="GET"
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            agent = json.load(response)
    except urllib.error.HTTPError as exc:
        print(f"HTTP {exc.code}: {exc.read().decode()[:600]}", file=sys.stderr)
        return 1

    latest = (agent.get("versions") or {}).get("latest") or {}
    print(f"agent   : {agent.get('name')}")
    print(f"version : {latest.get('version')}")
    print(f"status  : {latest.get('status')}")
    identity = latest.get("instance_identity") or {}
    print(f"identity: {identity.get('principal_id')}")
    if latest.get("error"):
        print(f"error   : {json.dumps(latest['error'])[:1500]}")
    env = ((latest.get("definition") or {}).get("environment_variables")) or {}
    print("env     :")
    for key in sorted(env):
        # Values are endpoints and a deployment name. Printed so a reviewer can
        # confirm no key variable is present.
        print(f"          {key}={env[key]}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--agent-name", default="redact-then-classify")
    parser.add_argument(
        "--classifier-agent",
        default="wab-case-intake-classifier-langtool",
        help="Guard: the hosted agent may not reuse this name.",
    )
    parser.add_argument("--project-endpoint", default=None)
    parser.add_argument("--language-endpoint", default=None)
    parser.add_argument("--deployment", default=None)
    parser.add_argument("--cpu", default="1")
    parser.add_argument("--memory", default="2Gi")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--update", action="store_true", help="Post a new version.")
    parser.add_argument("--status", action="store_true", help="Show current status.")
    args = parser.parse_args()

    import os

    args.project_endpoint = args.project_endpoint or os.environ.get(
        "FOUNDRY_PROJECT_ENDPOINT", ""
    )
    args.language_endpoint = args.language_endpoint or os.environ.get(
        "AZURE_AI_LANGUAGE_ENDPOINT", ""
    )
    args.deployment = args.deployment or os.environ.get("AZURE_AI_PROJECT_DEPLOYMENT", "")

    if args.status:
        if not args.project_endpoint:
            parser.error("--project-endpoint or FOUNDRY_PROJECT_ENDPOINT is required")
        return status(args)

    missing = [
        name
        for name, value in (
            ("--project-endpoint", args.project_endpoint),
            ("--language-endpoint", args.language_endpoint),
            ("--deployment", args.deployment),
        )
        if not value
    ]
    if missing:
        parser.error(f"required and not set: {', '.join(missing)}")

    return deploy(args)


if __name__ == "__main__":
    raise SystemExit(main())
