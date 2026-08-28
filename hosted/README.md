# The hosted agent: redact, then classify

This is the shape that replaced the tool-on-a-prompt-agent one. It exists to make
a single sentence true by construction rather than by instruction:

> No raw email subject or body reaches any generative model. Azure AI Language
> redaction completes before the classifier request is built. If redaction fails,
> classification does not run.

## Why the previous shape could not do this

The superseded shape put Azure AI Language behind an OpenAPI tool on a prompt
agent. The model received the raw email as its turn-one input and then decided
whether to call the tool. The nine-check verifier in `optionb/tool_evidence.py` is
good work and it does prove the redaction happened, but it runs *after* the model
has already read the email. A floor under a leak is not the same as preventing one.

Here the sequence is application code. `hosted/redact_then_classify.py` calls
`redact()`, and only then builds the classifier request from the redacted text.
There is no path to the model that skips the redactor, because there is no branch
that reaches it.

## What runs where

```
caller ──one request──▶ Foundry Hosted Agent ──▶ Azure AI Language   (raw text, no model)
                        (deterministic Python)  ──▶ pinned classifier (redacted text only)
```

| File | Responsibility |
|---|---|
| `main.py` (repo root) | Container entry point. Flat at the zip root, as Foundry requires. |
| `hosted/main.py` | Invocations protocol server. Sanitized HTTP responses. |
| `hosted/redact_then_classify.py` | The boundary: parse, redact, classify, floor, gate. |
| `hosted/redaction.py` | Azure AI Language PII redaction with stable placeholder identity. |
| `hosted/deploy.py` | Deterministic ZIP, multipart deploy, status. |
| `hosted/verify_redaction.py` | Proves the redactor against the live service before deploying. |
| `hosted/canary.py` | Success and fail-closed canaries against the deployed agent. |

`optionb/output_floor.py` is reused unchanged. The boundary above stops raw text
going in; the floor checks what the model wrote coming out. Two protections, and
the deterministic one is the floor.

## The measurement that removed the size ceiling

The old shape refused any email over 5,000 characters. The reason was real:
`entityMask` numbering **restarts per document**, so `[PERSON-1]` in the second
block is a different person from `[PERSON-1]` in the first, and splitting a long
email destroyed placeholder identity.

Doing the placeholder assignment in application code fixes it. `redaction.py`
maps every entity back to its absolute offset in the original text,
de-duplicates across the chunk overlap, and then keys each tag on the **value**
rather than the position. The same person is `[PERSON-1]` everywhere in the email.

Measured against the live service on 29 August 2026:

| Case | Characters | Documents | Result |
|---|---|---|---|
| Short | 227 | 1 | 5 values redacted, no leak |
| Long | 7,047 | 2 | recurring person is `[PERSON-1]` in both documents |
| Long, end to end through the deployed agent | 10,429 | 3 | classified `wire_requests`, no leak |

The 10,429-character case is more than double what the previous shape could accept.

## Permissions, which is where the WAB attempt stopped

Two grants, and the second is the one that matters.

| Identity | Role | Scope | Why |
|---|---|---|---|
| The deployer | `Foundry User` or `Foundry Project Manager` | Foundry account or project | Contributor does **not** grant Foundry data-plane access. Creating an agent needs one of these. |
| The agent's **runtime** identity | `Cognitive Services User` | Foundry **account** | Language is not proxied by the project endpoint, so the agent needs its own grant. |

Model inference through the project endpoint is **implicit** and needs no role
assignment. Only Language does.

The runtime identity is `instance_identity.principal_id` on the deployed version,
and it is **not** the deployer and **not** the blueprint identity. Get it with
`python -m hosted.deploy --status`, then:

```
az role assignment create \
  --assignee-object-id <instance_identity.principal_id> \
  --assignee-principal-type ServicePrincipal \
  --role "Cognitive Services User" \
  --scope <foundry account resource id>
```

Because the identity does not exist until the agent does, the deploying principal
also needs to be able to create role assignments. `Role Based Access Control
Administrator` on the resource group covers it.

## Running it

```powershell
# 1. Prove the redactor against the live service. Do this before deploying.
$env:AZURE_AI_LANGUAGE_ENDPOINT = "https://<account>.cognitiveservices.azure.com"
python -m hosted.verify_redaction

# 2. Inspect the package without uploading.
python -m hosted.deploy --dry-run `
  --project-endpoint "https://<account>.services.ai.azure.com/api/projects/<project>" `
  --language-endpoint "https://<account>.cognitiveservices.azure.com" `
  --deployment "<model-deployment>"

# 3. Deploy, then poll.
python -m hosted.deploy --project-endpoint ... --language-endpoint ... --deployment ...
python -m hosted.deploy --status

# 4. Grant the runtime identity Cognitive Services User (see above).

# 5. Both canaries. The fail-closed one needs a second agent deployed with an
#    unreachable Language endpoint; it must return 502 redaction_failed.
python -m hosted.canary --broken-agent-name redact-then-classify-broken
```

Only proceed to corpus work after **both** canaries pass. A shape that passes the
success canary and fails the fail-closed one looks safe and is not, which is why
`canary.py` exits **2** when the fail-closed canary was never run: a partial run
is not a pass. `--skip-fail-closed` accepts a partial run deliberately, and does
not clear the agent for corpus work.

## Reviewing this code

Two properties carry the design, and both have tests:

- **`_deduplicate()` returns disjoint spans.** `_apply()` replaces right to left
  over the original text, so two intersecting spans write over each other and
  corrupt the output. An early version let a staggered pair such as `[0,10)` and
  `[8,16)` both survive and produced `[PERSON-1]ERSON-2]`. Where two detections
  stagger, they are merged into one span covering both, because redacting more is
  the safe direction.
- **Nothing reaches the model except `result.redacted_text`.** If you add a field
  to the classifier call, check it cannot carry source text.

## Things that will look like bugs and are not

- **`azure-ai-projects` 2.5.0 has no `create_version_from_code`.** The Foundry
  documentation describes it; the installed SDK exposes `create_version` and
  `create_version_from_manifest` only. `deploy.py` uses the documented multipart
  REST endpoint instead. Checked 2026-08-29.
- **`az rest` splits a URL on `&` on Windows** because it passes through cmd.
  Any call needing a second query parameter goes through Python.
- **The account number may be reported as `PhoneNumber`.** A bare ten-digit
  number is genuinely ambiguous. It is still redacted, which is what matters.
- **The first Language call in a process takes ~12 seconds**, the rest ~1. That
  is token acquisition, not the service.
- **Locally the CLI credential is used, not `DefaultAzureCredential`.** The chain
  cannot reliably subprocess-invoke `az` on Windows. In the container
  `USE_DEFAULT_AZURE_CREDENTIAL=1` is set, so the instance identity is used there.

## What this does not settle

**One gateway request, not fewer service calls.** The hosted agent still makes two
internal calls, one to Language and one to the classifier. The saving is to the
*caller's* integration, which goes from two requests to one; it is not a reduction
in work performed.

**"Pinned" is narrower than it sounds.** The prompt and the response schema ship
inside the deployment package, so they move only when a new version is deployed
and the digest changes with them. `AZURE_AI_PROJECT_DEPLOYMENT` is a model
deployment name, not a versioned agent reference, so model behaviour can still
change if that deployment is updated in place. Pin the model version on the
deployment itself if that matters in your environment.

**Guardrails were not exercised as a difference.** Nothing fired on the Zenon
policy. The WAB policy is the one that matters, and `optionb/control.py` remains
the way to attribute a hit to the shape rather than to the content.
