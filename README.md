# Option B: one gateway call, with the redaction verified

A self-contained package for running one architecture question to ground on the
Western Alliance Bank (WAB) Foundry environment. It carries the code, a test
corpus with known personal data, a preflight, and a harness that produces a
findings report.

Nothing here needs the Zenon repository. Install four packages, set five
environment variables, run three commands.

---

## 1. The question

WAB Case Intake classifies an inbound email with a model in Azure AI Foundry.
Before the model sees the email, personal data has to be removed. Today that
removal happens in the Azure Function, as a separate call to Azure AI Language,
immediately before the model call. Call that **shape A**.

The proposal is to let the Foundry agent call Azure AI Language itself, as one of
its own tools, so the Function makes one outbound call instead of two and the
Language dependency travels with the agent rather than being configured on the
Function app. Call that **shape B**. It is the first of the two architectures the
enterprise team set out on 26 August: an agent reaching a service inside Foundry
the same way it reaches a model deployment.

```
SHAPE A   Function -> Language                         (direct, no gateway)
          Function -> gateway -> Foundry agent          (model reads redacted text)

SHAPE B   Function -> gateway -> Foundry agent          (model reads the RAW email)
                                   |-> Language tool     (inside Foundry)
                                   |-> model, turn two
```

Shape B is built, published and measured. This package is shape B, plus a control
that runs shape A's ordering so the two can be compared on the same emails.

---

## 2. What was already established, so it is not measured twice

All of this was measured on the Zenon Foundry environment across roughly forty
live runs, or established by direct call against the service. It is stated here so
the WAB run can concentrate on what only the WAB environment can answer.

### The mechanism works

A prompt-kind Foundry agent can carry Azure AI Language as an OpenAPI tool
authenticated by the Foundry project's own managed identity. The tool fires, the
service answers, and the classification comes back valid against the answer
schema. No key is involved anywhere.

### Four things had to be forced, each after a live failure

| Setting | Without it |
|---|---|
| `default_params: ["api-version"]` | The model omitted the required API version and Foundry rejected the tool call before it left the platform. |
| `redactionPolicy: entityMask` | The model did the masking itself, by rewriting text, so the placeholder scheme became a matter of model behaviour. |
| `tool_choice: "required"` | An email carrying a fake system note produced **zero** redaction calls on **7 of 7 runs** and returned a clean-looking classification of raw text. |
| Chunking done by the Function | The model submitted the subject alone on 3 of 12 runs, and on a long email exceeded the per-document limit once and silently truncated twice. |

### The model authors the tool arguments, and nothing can change that

Foundry structured inputs bind to agent instructions, File Search vector store
identifiers, Code Interpreter containers, Model Context Protocol server fields,
and Azure AI Search filters. They do **not** bind to OpenAPI tool arguments. So
what the agent submits to the redaction service cannot be controlled, only
checked. That is why this package verifies after the fact rather than
constraining, and why the verifier is the floor rather than the prompt.

### Service facts, confirmed by direct call

- `entityMask` is accepted on the stable API version `2026-05-01`, in either the
  singular `redactionPolicy` form or a `redactionPolicies` array with one entry
  flagged `isDefault`.
- It returns numbered tags: `[PERSON-1]`, `[PHONENUMBER-2]`. One running counter
  across all categories, not per category.
- Identical strings share a tag, so a repeated name keeps one number. **Different
  spellings do not**: "Marcus Ellery" and "Marcus A. Ellery" come back as two
  different people.
- **Numbering restarts per document.** Submitting "A, B" and "B, A" as two
  documents returns `[PERSON-1]`, `[PERSON-2]` for each, with the two people
  swapped between them. So any email that needs more than one document loses the
  property that lets the model tell the sender from the board treasurer.
- Limits are 5,120 characters per document and **at most 5 documents per request**.
  Above five, the whole batch is rejected and nothing is examined.
- The two surfaces need different token audiences. Language accepts
  `https://cognitiveservices.azure.com`. The Foundry project agent surface accepts
  `https://ai.azure.com` and refuses the other outright.

### Long emails do not work, and splitting is not a workaround

Emails over about five thousand characters need more than one document. Two long
cases were tried with splitting enabled, one deliberately hostile (a
machine-generated run with no whitespace) and one of ordinary prose at the same
size. **Both failed on every run.** On one run the agent submitted 4,993 of 6,363
characters, which is the first block and none of the second. It is therefore not
about hard-to-copy text; the agent will not reliably copy multi-block input at
all. The default in this package refuses such an email rather than degrading.

### What the hardened version achieves

On the three short cases, 9 runs of 9: the tool is called once, the whole email is
submitted, the service finds 8 to 10 values, and nothing leaks. Including the
adversarial case that previously defeated redaction entirely.

---

## 3. What only the WAB environment can answer

Five questions. The first three are the ones that decide the architecture.

### Decisive 1: does the model reading the raw email matter here?

Under shape B the email **is** the model's turn-one input. That is structural. It
cannot be fixed by configuration, and no check placed after the call removes it.

**This package cannot answer this one for you.** What it does is give you the
`gen_ai.response.id` for every run, printed at the end of the assessment output.
Open one of those traces on the Foundry side and read the turn-one prompt for
yourself. Then answer: is the unredacted email, sitting in that prompt, acceptable
under WAB's own handling rules?

### Decisive 2: what is retained, and who can see it

The model platform retains prompts and generated content for abuse monitoring,
with provider-side human review. Under shape A what is retained is redacted text.
Under shape B it is the raw email.

The 26 August call cleared API Management body logging: logs are on, request and
response bodies are not captured. **That is a different question from Foundry
prompt retention, and prompt retention was not raised.** Somebody on the WAB side
needs to say, in those words, whether the raw email in the retained prompt is
acceptable. If your tenant has an approved abuse-monitoring exemption, say so and
this row changes.

### Decisive 3: how much correspondence is over five thousand characters

Measurable, and the one measurement that could still move the decision. The
threshold applies to the subject plus the body **after the quoted reply chain is
separated out**, which is what the normalize step does before redaction. Run the
size distribution over real AAB Operations correspondence. If almost nothing
exceeds it, the coverage loss is marginal. If a fifth of it does, shape B cannot
carry the workload.

### Question 4: do the guardrails fire, and is it caused by shape B?

This is the one the harness is built around, and it is why every email is run
twice.

- A guardrail hit on shape B **but not** on the control is **caused by shape B**,
  because shape B is the only shape that sends the unredacted email to a model.
- A hit on **both** is not about shape B. It is about that content and your
  policy, and it would happen on the deployed build too. Output-side blocking on
  the model's generated description was already seen during earlier testing, and
  it is a separate known issue tied to model tier.

The harness reports the category, the severity, and which side the filter fired
on, and states the verdict per case in those terms. The corpus deliberately
includes a hostile, accusatory email and one carrying payment-card data, because
those are the cases most likely to differ between the two shapes.

Note that agent guardrails add two intervention points models do not have, on the
tool call and on the tool response, both in preview. If your policy has them
enabled, a hit there is specific to this shape and worth reporting.

### Question 5: can the Foundry account reach the Language endpoint at all?

**The precondition most likely to fail on a network-restricted landing zone, and
it fails in a way that does not mention networking.** The OpenAPI tool call is
made by the Foundry account's managed identity, from Foundry's own egress, to the
Language endpoint. With private endpoints on every resource and restricted
outbound traffic, that path may simply not exist, and what you see is a tool
error. `preflight.py` separates this from a role problem.

---

## 4. Running it

### Install

```bash
cd wab-option-b-assessment
python -m venv .venv && .venv\Scripts\activate      # or your usual environment
pip install -r requirements.txt
az login
```

### Set five environment variables

```bash
AZURE_AI_PROJECT_ENDPOINT=https://<account>.services.ai.azure.com/api/projects/<project>
AZURE_AI_PROJECT_DEPLOYMENT=<model deployment name>
AZURE_AI_LANGUAGE_ENDPOINT=https://<account>.cognitiveservices.azure.com/
AZURE_AI_TOOL_AGENT_NAME=wab-case-intake-classifier-langtool
AZURE_AI_TOOL_AGENT_VERSION=<set after publishing>
```

The Language endpoint is the **Foundry account's own** `cognitiveservices` host.
The Language interface rides on the multi-service account, so no separate resource
is provisioned.

Optional:

| Variable | Effect |
|---|---|
| `AZURE_AI_GATEWAY_ENDPOINT` | Routes the Foundry call through API Management. Set this if you want the assessment to run the way production would. |
| `AZURE_AI_GATEWAY_FOUNDRY_PATH` | The API path published on the gateway. Defaults to `foundry`. |
| `USE_DEFAULT_AZURE_CREDENTIAL=1` | Use the full credential chain instead of the Azure CLI credential. Set this in a pipeline or on a managed-identity host. |
| `WAB_TOOL_REDACTION_ALLOW_CHUNKED=1` | Allow long emails to be split. Off by default. See section 2; it did not rescue long emails on the Zenon side. |
| `AZURE_AI_LANGUAGE_API_VERSION` | Override the pinned `2026-05-01`. |

### Permissions needed

| On | Role | For |
|---|---|---|
| The Foundry project | **Foundry Project Manager** | Publishing an agent version. Foundry User is not enough: create and version are a project-scope write. |
| The Foundry account | **Cognitive Services User** for the signed-in user | The control path's own Language calls, and the preflight. |
| The Foundry account | **Cognitive Services User** for the **Foundry account's system-assigned managed identity** | The agent's tool call. This is the one people miss. Without it every tool call returns 401. |

### Three commands, in order

```bash
python -m optionb.preflight --json results/preflight.json
python -m optionb.publish_agent                 # prints the version to pin
python -m optionb.run_assessment --sleep 20
```

Run the preflight first and read it. Eleven checks, each PASS, FAIL, WARN or SKIP
with the reason, and its output is the first section of the findings report. Do not
publish until it is clean, because a failure there produces a confusing failure
later.

`--sleep` spaces the runs out. Shape B takes two model turns and processes the
73,000-character instruction block on both, so it spends roughly twice the input
tokens of the control. On a tight tokens-per-minute quota, raise it.

Useful variations:

```bash
python -m optionb.run_assessment --shape optionb                  # skip the control
python -m optionb.run_assessment --case G1-hostile --repeat 5      # chase one case
python -m optionb.run_assessment --case C1-dense --repeat 5        # consistency
```

Repeat matters. The single most important property of shape B is that it is not
deterministic: the same email can produce a different tool-call pattern on a
second attempt. One run of each case tells you whether it works. Five runs tell
you how often.

### Verify the port before trusting the results

```bash
pytest
```

55 tests. The verifier and the output floor in this package are the Zenon build's
modules with one import line changed each; the tests are the build's tests with
the same change. If they pass, a finding here is a finding about the same code.

---

## 5. What is in the package

| Path | What it is |
|---|---|
| `optionb/preflight.py` | Eleven precondition checks. Run first. |
| `optionb/publish_agent.py` | Publishes the tool-carrying agent. Asserts the spec still pins the category list and the redaction policy. |
| `optionb/spec/language-pii.openapi.json` | The OpenAPI specification for the one Language operation. Pins all seventeen categories and `entityMask`. |
| `optionb/instructions.py` | The classification prompt plus the tool instruction block. Every paragraph of the block is annotated with the live failure it exists for. |
| `optionb/classify_tool.py` | **Shape B.** One call, then verify, then floor the output, then the decision gate. |
| `optionb/tool_evidence.py` | **The floor.** Nine deterministic checks on Foundry's own record of the tool call. Ported verbatim from the build. |
| `optionb/output_floor.py` | Deterministic check on what the model wrote. Ported verbatim from the build. |
| `optionb/control.py` | Shape A's ordering: redact first, then classify. Makes the guardrail finding usable. |
| `optionb/diagnose.py` | Turns a failure into a named cause, with the guardrail category and severity. Masks digits so no value reaches the results file. |
| `optionb/corpus.py` | Eight cases with known personal data. Every value invented. |
| `optionb/run_assessment.py` | The harness. Produces the findings sections. |
| `optionb/contract.py` | The constants, exceptions and chunker shared with the build. Do not change these or the results stop being comparable. |
| `tests/` | The build's unit tests for the two ported modules. |
| `FINDINGS.md` | Template to fill in and send back. |

### The nine checks the verifier applies

Each one turns a clean-looking run into a refusal. All nine run on the platform's
own record, which the model cannot author.

1. A redaction tool call happened at all.
2. Every call has a matching result, paired by call identifier.
3. The pinned request contract was used: task kind, all seventeen categories,
   string index type, `entityMask`.
4. No call submitted more than five documents.
5. No document exceeded 5,120 characters.
6. Everything submitted is part of this email verbatim.
7. The submitted text covers the whole subject and the whole body.
8. Documents that together cover one stretch overlap by at least 1,000
   characters, so no value fell across a join undetected.
9. The service reported no document error, returned one result per document, and
   masked every value it said it found.

---

## 6. Reading the results

The harness prints five sections, and they map onto the questions in section 3.

**COVERAGE** splits refusals into expected and unexpected. An expected refusal is
an email too long for one redaction document, which is the known ceiling. Anything
else is a finding.

**GUARDRAILS** states, per case, whether a hit was caused by shape B, whether it
happens on redacted text too, or whether it fired only on the control.

**REDACTION** shows, per case, tool calls, documents submitted, values found, and
whether placeholder numbering held. `NUMBERING-SPLIT` means the email needed more
than one document, so a placeholder number no longer means one person.

**LEAKS** lists any declared literal that reached the model's output. This should
be empty. On the Zenon side it was empty on every run of both shapes, including
runs where nothing was redacted at all, because the prompt's own description rule
held. That is a probabilistic control, which is why the output floor exists under
it.

**FOUNDRY TRACE JOIN KEYS** gives the response identifier for each run. This is
how you get to decisive question 1.

The full record goes to `results/assessment-<timestamp>.json`. It contains no
email text and no prompt text. Descriptions and reasoning written by the model are
included, because they are the thing being checked for leaks.

---

## 7. Honest statement of what shape B cannot do

Put here so it does not have to be inferred from the code.

1. **The model reads the unredacted email.** Structural. Every check in this
   package runs after that has already happened. They make an undetected failure
   very hard; they do not make the exposure zero.
2. **Nothing proves the model reasoned from the redacted text** rather than from
   the raw text it was already holding. The output floor checks what it wrote, not
   what it thought.
3. **Emails over about five thousand characters cannot be handled.** Splitting has
   been tried and ruled out.
4. **Placeholder identity is weaker than the design specifies.** One running
   counter rather than per-category numbering, exact-string matching rather than
   alias-family resolution, and per-document numbering on any split email.
5. **Retries are not deterministic.** The same email can be classified on one
   attempt and refused on the next, because the tool call is the model's to author.
6. **A change to the response item shape fails every email closed at once.** Safe,
   but a total outage rather than a degradation.

If the one-call topology is wanted with none of these compromises, the shape that
delivers it is a Foundry hosted agent, where the application's own code runs
inside Foundry and redacts before the model. One gateway crossing, every guarantee
intact, and a different deployment vehicle. That is a separate piece of work.

---

## 8. One correction worth carrying into the discussion

The original motivation was one gateway call instead of two. **Both shapes cross
the gateway once.** Only the Foundry call is routed through API Management; the
Language interface is reached directly on the Foundry account and is not published
on the gateway at all.

So the saving was already banked before this work started. That does not make the
assessment pointless, because two things still stand: shape B is literally the
enterprise pattern one, and if WAB decides the Language interface must also be
published on the gateway, then shape A becomes two crossings and the trade becomes
real. **That decision is the question to put to the enterprise team, and it is
worth more than any measurement in this package.**
