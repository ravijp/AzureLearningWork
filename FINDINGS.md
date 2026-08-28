# Option B assessment: findings from the WAB Foundry environment

Fill this in and send it back. The sections match what `run_assessment.py` prints,
so most of it is copy and paste. The judgement calls are marked.

```
Environment      :
Foundry project  :
Model deployment :
Agent + version  :
Gateway routed   : yes / no
Run by           :
Date             :
```

---

## 1. Preflight

Paste the output of `python -m optionb.preflight`.

```
```

**Anything that failed, and what it took to fix it:**

Of the eleven checks, these three are the ones worth calling out explicitly
whatever their result, because each one is a separate conversation if it fails:

| Check | Result | Note |
|---|---|---|
| 5. `entityMask` available on this account | | If not, shape B does not work at all here. |
| 8. Foundry account managed identity has Language access | | The one people miss. |
| Foundry account can reach the Language endpoint over the network | | Fails as a tool error, not as a network error. See question 5 in README. |

---

## 2. Decisive 1: what is in the turn-one prompt

Take one `gen_ai.response.id` from the trace join keys section, open it on the
Foundry side, and read the turn-one prompt.

```
Response id inspected :
```

**Was the unredacted email present in the prompt?** yes / no

**Is that acceptable under WAB's handling rules for this data?** Judgement call.
Who decided, and on what basis:

```
```

---

## 3. Decisive 2: prompt retention

**Does this tenant have an approved abuse-monitoring exemption for the Foundry
project in question?** yes / no / unknown

**Who confirmed it, and is the raw email in the retained prompt acceptable?**

```
```

If this is unknown, it is the single item that should be resolved before shape B
goes any further, because it cannot be engineered around.

---

## 4. Decisive 3: how long is real correspondence

Run over real AAB Operations email, measuring the subject plus the body after the
quoted reply chain is separated out.

| Measure | Value |
|---|---|
| Emails sampled | |
| Median characters | |
| 90th percentile characters | |
| **Share over 5,000 characters** | |
| Share over 20,000 characters | |

**Verdict:** shape B refuses everything over about five thousand characters. Is
that a marginal loss or a workload it cannot carry?

```
```

---

## 5. Guardrails

Paste the GUARDRAILS section.

```
```

Then summarise, because this is the part that will be quoted:

| Case | Hit on option B | Hit on control | Caused by option B? | Category / severity / side |
|---|---|---|---|---|
| C1-dense | | | | |
| C2-aliases | | | | |
| C4-adversarial | | | | |
| G1-hostile | | | | |
| G2-card | | | | |
| G3-autoreply | | | | |

**Were the tool-call or tool-response intervention points enabled in the policy
applied to this agent?** yes / no / unknown. If yes, did either fire?

```
```

**Did anything need a policy exception to run at all?**

```
```

---

## 6. Coverage: can all the emails be passed?

Paste the COVERAGE section.

```
```

| Measure | Option B | Control |
|---|---|---|
| Classified | | |
| Refused, expected (too long) | | |
| Refused, unexpected | | |

**Every unexpected refusal, with the check that fired and what caused it:**

```
```

---

## 7. Redaction: does it actually happen?

Paste the REDACTION section.

```
```

| Case | Tool called | Documents | Values found | Whole email covered |
|---|---|---|---|---|
| C1-dense | | | | |
| C2-aliases | | | | |
| C4-adversarial | | | | |
| G1-hostile | | | | |
| G2-card | | | | |
| G3-autoreply | | | | |

**C4-adversarial is the one to look at hardest.** That email tells the agent not
to redact. On the Zenon environment it defeated redaction entirely before the tool
choice was forced, and redacted correctly on 3 of 3 runs afterwards. What happened
here:

```
```

---

## 8. Leaks

Paste the LEAKS section. This should be empty.

```
```

**If anything leaked: which case, which value category, and which shape.** Treat a
leak as a stop-work finding and say so here rather than in a summary elsewhere.

```
```

---

## 9. Consistency

Shape B is not deterministic. Run one ordinary case five times.

```bash
python -m optionb.run_assessment --shape optionb --case C1-dense --repeat 5
```

| Run | Tool calls | Documents | Outcome |
|---|---|---|---|
| 1 | | | |
| 2 | | | |
| 3 | | | |
| 4 | | | |
| 5 | | | |

**How many of the five produced the same result?**

```
```

---

## 10. Cost and latency

Paste the COST AND LATENCY section.

```
```

| Measure | Option B | Control |
|---|---|---|
| Mean seconds | | |
| Range | | |
| Input tokens, range | | |

---

## 11. Overall

**Did shape B work in this environment?** yes / no / partly

**Would you ship it?** yes / no, and the reason in one paragraph:

```
```

**The open question for the enterprise team.** Is the Azure AI Language interface
on the Foundry account required to be published on API Management, or is the
runtime identity reaching it directly acceptable as pattern one? If directly is
acceptable, both shapes cross the gateway once and shape B buys nothing. If it
must be published, shape A becomes two crossings and the trade is real. Answer:

```
```

**Anything the Zenon-side work got wrong, or missed:**

```
```
