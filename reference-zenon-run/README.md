# Reference run: the Zenon environment, 29 August 2026

What a clean run looks like, so an unfamiliar result on the WAB side can be
compared against something. This is **not** a target and **not** a baseline to
match: the model deployment, the guardrail policy, the network topology and the
token quota are all different on the WAB side, and any of them can change the
outcome. That difference is the whole reason for running the assessment there.

| File | What it is |
|---|---|
| `preflight.json` | All eleven preconditions, zero failures. |
| `assessment-three-cases.json` | Three cases through both shapes. |
| `assessment-refusal.json` | The long case on its own, refused at the size ceiling. |

## Three things worth reading before the WAB run

**No guardrail fired on either shape.** On the Zenon policy, sending the
unredacted email to the model tripped nothing. If something fires on the WAB side,
that difference is the finding, and the control run is what proves the difference
is caused by the shape rather than by the content.

**Option B spent 17,376 to 18,307 input tokens; the control spent 16,025 to
22,548.** Closer than expected, because the control's single turn carries the same
73,000-character instruction block. Option B's two turns are cheaper per turn than
they look. It is still two turns, and on a tight tokens-per-minute quota that is
what limits throughput.

**In `preflight.json`, two checks carry findings rather than just a pass.** Check 6
shows `entityMask` numbering restarting per document on live data, which is the
reason long emails cannot keep placeholder identity. Check 8 confirms the Foundry
account's own system-assigned managed identity holds Cognitive Services User on
the account, which is the precondition the tool call depends on and the one most
likely to be missing elsewhere.

## Notes on reading the assessment record

The record carries no email text and no prompt text. It does carry the
descriptions and reasoning the model wrote, because those are the thing being
checked for leaks.

`G3-autoreply` classifies as `wire_requests` with `no_case_branch`. That is
correct rather than a mistake: the automatic reply quotes a wire request in its
subject, so the category is a reasonable read, and `is_actual_work` is false, so
the decision gate sends it to the no-case path and no case is created. It is the
gate that matters on that case, not the category.
