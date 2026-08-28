"""Publish the tool-carrying agent into a WAB Foundry project.

WHAT IT PUBLISHES. A prompt-kind agent whose definition is the Case Intake
classification prompt plus the tool instruction block, carrying Azure AI Language
as an OpenAPI tool authenticated by the Foundry project's own managed identity,
with the tool choice forced so the model cannot answer without calling it.

Four things in the definition are load-bearing and each one is there because a
live run failed without it:

  default_params=["api-version"]   The service supplies the API version. Version
                                   one of this agent left it to the model, the
                                   model omitted it, and Foundry rejected the
                                   tool call with "Missing required query
                                   parameter: api-version".
  redactionPolicy entityMask       The SERVICE masks each value as [PERSON-1], so
                                   the model does no string editing. Confirmed
                                   accepted on the stable api-version by live
                                   call.
  tool_choice="required"           An email carrying a fake system note produced
                                   ZERO redaction calls on 7 of 7 runs when the
                                   choice was left to the model.
  a separate agent name            So this can be published next to a real
                                   classifier without touching it.

PRECONDITIONS ON THE WAB SIDE. These are the assessment's first finding, whether
they are met or not:

  1. The signed-in identity holds Foundry Project Manager on the target project.
     Creating an agent version is a project-scope write; Foundry User is not
     enough.
  2. The Foundry ACCOUNT has a system-assigned managed identity, and that identity
     holds a role on the account that permits the Language data plane. Cognitive
     Services User is sufficient; Cognitive Services Language Reader is the
     narrower option. Without it the tool call returns 401.
  3. The Foundry account can reach the Language endpoint over the network. On a
     landing zone with private endpoints and restricted egress this is the
     precondition most likely to fail, and it fails as a tool error rather than
     as anything that mentions networking. Run preflight.py first.

Usage:
    python -m optionb.publish_agent --dry-run
    python -m optionb.publish_agent
    python -m optionb.publish_agent --agent-name wab-intake-langtool-test
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import pathlib
import sys

from optionb.classification_output import ClassificationOutput
from optionb.contract import AZURE_PII_CATEGORIES
from optionb.instructions import TOOL_INSTRUCTIONS, agent_instructions


DEFAULT_AGENT_NAME = "wab-case-intake-classifier-langtool"
SPEC_PATH = pathlib.Path(__file__).resolve().parent / "spec" / "language-pii.openapi.json"

# The audience the Language surface accepts. NOT the audience the Foundry project
# agent surface accepts, which is https://ai.azure.com and refuses this one
# outright. Getting these two the wrong way round broke every deployed
# classification on the Zenon side for a day.
LANGUAGE_AUDIENCE = "https://cognitiveservices.azure.com"


def spec_with_endpoint(language_endpoint: str) -> dict:
    """The checked-in spec, pointed at this environment's Foundry account."""
    spec = json.loads(SPEC_PATH.read_text(encoding="utf-8"))
    spec["servers"][0]["url"] = language_endpoint.rstrip("/")
    # Belt: assert the spec still pins what the verifier will insist on, so a
    # hand-edit cannot quietly loosen the contract and then pass verification for
    # the wrong reason. The request body is a $ref into components, so the schema
    # is resolved rather than walked inline.
    body_schema = spec["paths"]["/language/:analyze-text"]["post"]["requestBody"][
        "content"
    ]["application/json"]["schema"]
    ref = body_schema.get("$ref", "")
    if ref:
        name = ref.rsplit("/", 1)[-1]
        body_schema = spec["components"]["schemas"][name]
    parameters = body_schema["properties"]["parameters"]["properties"]
    pinned = set(parameters["piiCategories"]["items"]["enum"])
    missing = set(AZURE_PII_CATEGORIES) - pinned
    if missing:
        raise SystemExit(f"Spec is missing pinned categories: {sorted(missing)}")
    if parameters["redactionPolicy"]["properties"]["policyKind"]["enum"] != ["entityMask"]:
        raise SystemExit("Spec must pin redactionPolicy.policyKind to entityMask")
    return spec


def definition_hash(language_endpoint: str, audience: str) -> str:
    """A stable hash over everything that defines this agent, tools included.

    Covers the instructions, the answer schema, the tool spec, the audience, the
    default params and the tool choice. A publisher that is idempotent on a hash
    which omits the tool would treat a tightened spec as no change and leave the
    old contract running, so the tool is in the hash.
    """
    canonical = json.dumps(
        {
            "instructions": agent_instructions(),
            "schema": ClassificationOutput.model_json_schema(),
            "tool_spec": spec_with_endpoint(language_endpoint),
            "tool_audience": audience,
            "tool_default_params": ["api-version"],
            "tool_choice": "required",
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:12]


def build_definition(model_deployment: str, language_endpoint: str, audience: str):
    from azure.ai.projects.models import (
        OpenApiFunctionDefinition,
        OpenApiManagedAuthDetails,
        OpenApiManagedSecurityScheme,
        OpenApiTool,
        PromptAgentDefinition,
        PromptAgentDefinitionTextOptions,
        TextResponseFormatJsonSchema,
    )

    tool = OpenApiTool(
        openapi=OpenApiFunctionDefinition(
            name="analyzeTextPii",
            description=(
                "Find personal-data entities in a piece of text and return the "
                "text with each detected value replaced by a numbered tag."
            ),
            spec=spec_with_endpoint(language_endpoint),
            auth=OpenApiManagedAuthDetails(
                security_scheme=OpenApiManagedSecurityScheme(audience=audience)
            ),
            default_params=["api-version"],
        )
    )

    return PromptAgentDefinition(
        model=model_deployment,
        instructions=agent_instructions(),
        tools=[tool],
        tool_choice="required",
        text=PromptAgentDefinitionTextOptions(
            format=TextResponseFormatJsonSchema(
                name="ClassificationOutput",
                schema=ClassificationOutput.model_json_schema(),
                strict=True,
            ),
        ),
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="Build only, publish nothing.")
    parser.add_argument("--agent-name", default=None)
    parser.add_argument(
        "--audience",
        default=LANGUAGE_AUDIENCE,
        help="Override only if this tenant fronts the Language surface with an "
        "app registration, in which case use its Application ID URI.",
    )
    args = parser.parse_args()

    agent_name = args.agent_name or os.environ.get("AZURE_AI_TOOL_AGENT_NAME") or DEFAULT_AGENT_NAME
    project_endpoint = os.environ.get("AZURE_AI_PROJECT_ENDPOINT", "").strip()
    deployment = os.environ.get("AZURE_AI_PROJECT_DEPLOYMENT", "").strip()
    language_endpoint = os.environ.get("AZURE_AI_LANGUAGE_ENDPOINT", "").strip()

    missing = [
        name
        for name, value in (
            ("AZURE_AI_PROJECT_ENDPOINT", project_endpoint),
            ("AZURE_AI_PROJECT_DEPLOYMENT", deployment),
            ("AZURE_AI_LANGUAGE_ENDPOINT", language_endpoint),
        )
        if not value
    ]
    if missing:
        print(f"ERROR: not set: {', '.join(missing)}", file=sys.stderr)
        return 2

    definition = build_definition(deployment, language_endpoint, args.audience)
    summary = {
        "agent_name": agent_name,
        "project_endpoint": project_endpoint,
        "model_deployment": deployment,
        "language_endpoint": language_endpoint,
        "tool_audience": args.audience,
        "tool_choice": "required",
        "redaction_policy": "entityMask",
        "pinned_categories": len(AZURE_PII_CATEGORIES),
        "definition_hash": definition_hash(language_endpoint, args.audience),
        "instruction_characters": len(agent_instructions()),
        "tool_block_characters": len(TOOL_INSTRUCTIONS),
    }
    print(json.dumps(summary, indent=2))

    if args.dry_run:
        print("\nDry run: nothing published.")
        return 0

    from azure.ai.projects import AIProjectClient

    from optionb.classify_tool import _credential

    client = AIProjectClient(endpoint=project_endpoint, credential=_credential())
    version = client.agents.create_version(
        agent_name=agent_name,
        definition=definition,
        metadata={
            "purpose": "option-b-assessment",
            "definition_hash": summary["definition_hash"],
        },
    )
    published = getattr(version, "version", "?")
    print(f"\nPublished {agent_name} version {published}")
    print(
        "\nSet these before running the assessment:\n"
        f"  AZURE_AI_TOOL_AGENT_NAME={agent_name}\n"
        f"  AZURE_AI_TOOL_AGENT_VERSION={published}\n"
        "\nPinning the version matters. Unset, the service resolves whichever "
        "version is current, and the tool contract the verifier checks against "
        "lives in the version."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
