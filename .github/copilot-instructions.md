# Working in this repository

## Read this first: there are two shapes here, and one of them is superseded

`hosted/` is **the correct shape** and the one to build on. It runs
redact-then-classify as deterministic Python inside a Foundry Hosted Agent, so the
model never receives raw email at all. Start at `hosted/README.md`.

`optionb/` is the **superseded** shape, kept because its measurements are the
evidence for the decision and because `output_floor.py` is still used. It put
Azure AI Language behind a tool on a prompt agent, which means the model read the
raw email before deciding whether to redact. Do not extend it, and do not treat
its size ceiling or its numbering constraint as facts about the hosted shape:
both were consequences of letting the model hold the text.

The rest of this file applies to `optionb/` unless it says otherwise.

This is a **measurement package**, not an application. Its job is to answer one
architecture question on the WAB Foundry environment and produce a findings
report. Read `README.md` first; it carries the question, what has already been
established, and what only this environment can answer.

## Read these before changing anything

- `README.md` sections 2 and 7. Section 2 is what was already measured, so it is
  not measured twice. Section 7 is the honest list of what this shape cannot do.
- `FINDINGS.md` is the output. If a change does not help fill that in, it is
  probably not needed.

## Invariants. Do not "improve" these.

**`optionb/contract.py` is fixed.** The seventeen category names, the chunk size
of 5,000, the overlap of 1,000 and the API version are shared with the Zenon-side
build. Change any of them and the results stop being comparable to the
measurements in `README.md` section 2.

**`optionb/tool_evidence.py` and `optionb/output_floor.py` are ported verbatim**
from the build, with one import line changed each. `tests/` are the build's own
tests, ported the same way. If you change logic in either module, the port is
broken and a finding here stops being a finding about the shipping code. Run
`pytest` after any edit; 55 tests must pass.

**The verifier is the floor, the prompt is not.** The agent's instructions ask for
the right behaviour and the OpenAPI spec constrains what it can ask for, but
neither is a guarantee, because the model authors the tool arguments and Foundry
structured inputs cannot bind to them. Every real control runs *after* the call,
on the platform's own record. Do not move a check into the prompt.

**Fail closed, always.** Every failure path raises. Nothing degrades, nothing
continues with a flag, nothing retries with redaction relaxed. An unclassified
email is handled by a person, which is the correct outcome.

**No content in the records.** `results/*.json` and every log line carry counts,
category names, codes and offsets, never email text or prompt text.
`optionb/diagnose.py` masks digits and long quoted spans out of provider messages
for this reason. `ToolRedactionEvidence.detected_values` holds real values for the
lifetime of one request and is excluded from `repr` deliberately: never log it,
never persist it, never put it on a span.

**No secrets, ever.** Authentication is identity only: `az login` locally,
`DefaultAzureCredential` with `USE_DEFAULT_AZURE_CREDENTIAL=1` on a host with a
managed identity. There is no key path and no `.env` file. Do not add either.

## Things that will look like bugs and are not

- The two surfaces need **different token audiences**. Language wants
  `https://cognitiveservices.azure.com`; the Foundry project agent surface wants
  `https://ai.azure.com` and refuses the other. Both are correct.
- Emails over 5,000 characters are **refused by design** *in `optionb/`*. See
  README section 2. `WAB_TOOL_REDACTION_ALLOW_CHUNKED=1` lifts it and made things
  worse when tried. **`hosted/` has no such ceiling**: it assigns placeholders in
  application code keyed on the value, so a 10,429-character email spanning three
  documents classified correctly with no leak on 29 August 2026.
- `entityMask` numbering **restarts per document**. Not a defect in this code.
  It is the reason `optionb/` refuses long emails, and the reason `hosted/`
  discards the service's numbering and assigns its own.
- ARM listing of Cognitive Services accounts returns an empty set for an identity
  with resource-group Contributor, while a direct GET on the account succeeds.
  Preflight check 8 probes directly for this reason.
- A single tool call carrying the whole email is the **good** outcome. Two calls
  is also fine. Zero is the failure the forced tool choice exists to prevent.

## If you extend it

The most useful additions, in order:

1. More corpus cases, especially ones drawn from the shapes of real AAB
   Operations email. Keep every value invented and keep declaring
   `must_not_appear`, or the leak check stops being a measurement.
2. The size distribution of real correspondence, which is decisive question 3 in
   the README and the one measurement that could still change the decision.
3. Running with `AZURE_AI_GATEWAY_ENDPOINT` set, so the assessment goes through
   API Management the way production would.

Do not add a retry that loosens a check, a mode that logs the email for
debugging, or a fallback that classifies unredacted text. Those are the three
changes that would make the package unsafe to run on real data.
