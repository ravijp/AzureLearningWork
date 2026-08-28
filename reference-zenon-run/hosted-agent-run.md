# Hosted agent: the Zenon run, 29 August 2026

What the correct shape does when it works, so an unfamiliar result elsewhere has
something to be compared against. As with the other reference run, this is **not**
a target: the model deployment, the guardrail policy and the quota all differ
between environments, and that difference is the reason to run it again.

## Environment

| | |
|---|---|
| Foundry account | `aif-zenon-wab-eus2` (AIServices, East US 2) |
| Project | `proj-wab-demo` |
| Model deployment | `gpt-5-1` (gpt-4.1-mini 2025-04-14, GlobalStandard) |
| Language surface | the same account: `…cognitiveservices.azure.com` |
| Agent | `redact-then-classify` version 2, `active` on first attempt |
| Runtime identity | granted `Cognitive Services User` at account scope |
| Runtime | `python_3_13`, `remote_build`, cpu 1 / memory 2Gi |
| Package | 49,175 bytes, 15 files, deterministic |

## Preconditions that mattered

Both grants had to be made, and neither is the deployer's ordinary Contributor
access:

1. The deployer needed `Foundry User` at account scope. Contributor does not
   grant Foundry data-plane permissions, so agent creation fails without it.
2. The agent's **runtime** identity (`instance_identity.principal_id`, distinct
   from the deployer and from the blueprint identity) needed
   `Cognitive Services User` at **account** scope, because Language is not proxied
   by the project endpoint. Model inference *is* proxied and needed no grant.

This second grant is exactly what the WAB-side attempt could not make.

## Results

### Redaction, checked directly against the live service

| Case | Characters | Documents | Entities | Outcome |
|---|---|---|---|---|
| Short | 227 | 1 | 5 | all values masked |
| Long | 7,047 | 2 | 3 distinct | recurring person is `[PERSON-1]` in both documents |

The long case is the one worth reading. Before placeholder identity was keyed on
the value, the same person came back as `[PERSON-1]` and `[PERSON-2]` and the same
account as `[PHONENUMBER-1]` and `[PHONENUMBER-2]`, because the service numbers
per document. A classifier reading that sees two people. Keying on the value
fixed it, and the fix is what removes the size ceiling.

### Canaries, against the deployed agent

| Canary | Expected | Got |
|---|---|---|
| Success | 200, classified, no leak | 200, `wire_requests` / High / `create_case`, confidence 0.98, 7 values redacted across 6 categories, **no leak** |
| Fail-closed | 502 `redaction_failed`, no classification | 502 `redaction_failed`, no classification, **no leak** |

The fail-closed canary is a second agent deployed with an unreachable Language
endpoint and no Language role. It has since been deleted.

### Long email, end to end

| | |
|---|---|
| Input | 10,429 characters |
| Documents | 3 |
| Result | `wire_requests`, `create_case`, confidence 0.95 |
| Recurring person | counted once (`Person: 1`), not three times |
| Leaks | none |

More than double what the superseded shape could accept. That shape refused
anything over 5,000 characters.

## A defect found by review, after the first run

An external review of the published commit found that `_deduplicate()` could let
two intersecting spans both survive: a staggered pair such as `[0,10)` and
`[8,16)`, where neither contains the other. Reproduced immediately, and worse than
reported. Because `_apply()` replaces right to left over the original text, the
second replacement landed inside the first and produced:

```
source   : ABCDEFGHIJKLMNOP_tail
redacted : [PERSON-1]ERSON-2]_tail
```

Corrupted output with a broken tag fragment. Version 2 merges staggered spans into
one covering both, so a detected region is never partly redacted. Four tests were
added, including an invariant over seven awkward arrangements asserting that
`_deduplicate()` always returns disjoint spans.

Worth noting how it was found. The Zenon corpus never produced staggered
detections, so every live run passed and the unit tests passed; only reading the
branch found it. Live measurement caught the value-versus-position numbering
defect, and review caught this one. Neither method found the other's.

Version 2 was redeployed and both canaries re-run: success 200 with no leak,
fail-closed 502 `redaction_failed`, and the 10,429-character email still clean
across three documents.

## What this does not settle

**Guardrails were not exercised as a difference.** No guardrail fired here, on
either shape, in either run. On the Zenon policy that tells us little; the WAB
policy is the one that matters, and the redact-first control in `optionb/control.py`
remains the way to attribute a hit to the shape rather than to the content.

**One gateway request, not fewer service calls.** The hosted agent still calls
Language and then the classifier. The caller's integration goes from two requests
to one; the work performed is the same.

**The size distribution of real correspondence is still unmeasured.** It mattered
more when long emails were refused outright. It now bears only on latency and
cost, since a long email is handled rather than rejected.
