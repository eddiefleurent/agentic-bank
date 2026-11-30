# A2A loan desk: build plan

For the implementer. Design and wire examples: [a2a.md](a2a.md). Work only in this worktree
(`agentic-bank-a2a`, branch `feat/a2a-loan-prequal`).

## Ground rules (all phases)

- **No git commits.** Leave changes in the working tree.
- **No `terraform apply`, no deploy, no `agentcore` CLI.** `terraform fmt` and
  `terraform init -backend=false && terraform validate` are allowed (no AWS calls).
- **No AWS spend** beyond a few Bedrock calls in Phase 1 step 6 (under $0.01 total).
- **No secrets, no account IDs, no tfvars** in any file. Never print a 12-digit number. Use
  `<pool-id>`, `<escaped-runtime-arn>` placeholders. `uv run pytest` runs `tests/test_public_tree.py`. It must pass.
- **No TDD, no tests for one-shot scripts.** Unit tests only for `lending/rules.py` (the
  deterministic credit rules). No tests for the server, the shopper, the build script or the proof.
- Do not touch the MCP gateway, Cedar policies, Lambdas or `local.scopes`.
- Match repo style: ruff (line length 100), `ty` clean, short module docstrings that say why.

## Pins

Add two dependency groups to `pyproject.toml` and list both in `[tool.uv] default-groups`.
Then `uv lock`.

```toml
loan-desk = [                       # goes in the Runtime zip
    "a2a-sdk[http-server,sqlite]==0.3.26",
    "bedrock-agentcore[a2a]==1.26.0",
    "strands-agents==1.64.0",
    "pydantic>=2",
]
shopper = [                         # the customer's agent; never in the zip
    "a2a-sdk[http-server]==0.3.26",
    "httpx==0.28.1",
    "langgraph==1.2.20",
    "langchain-aws==1.9.2",
]
```

Why 0.3.26 and not a2a-sdk 1.3: `strands-agents` (a2a extra) requires `<0.4`. AgentCore's A2A contract and samples use the 0.3 wire
format (`protocolVersion` 0.3.0, `kind` on parts, `message/send`). Client and server must be on the same
major version. Do not add `strands-agents[a2a]`: we write our own `AgentExecutor`, not
`StrandsA2AExecutor` (see Phase 1). If `uv lock` fails, report the conflict. Do not loosen pins on your own.

## Phase 1: local spike (localhost, two input-required turns)

### Files

| File | What |
| --- | --- |
| `src/agentic_bank/lending/__init__.py` | one-line docstring |
| `src/agentic_bank/lending/rules.py` | pure functions, `Decimal`, no I/O. See the rules below |
| `src/agentic_bank/lending/bureau.json` + `bureau.py` | synthetic soft-pull data keyed by Cognito username; a `Bureau` protocol plus `LocalBureau`, like `network/order_insight.py` |
| `src/agentic_bank/lending/identity.py` | `customer_from_headers()`: deployed mode decodes the JWT payload from `BedrockAgentCoreContext.get_request_headers()["Authorization"]` without verifying it (the Runtime already did), and returns `sub` and `username`. Local mode (`DESK_MODE=local`) uses `DESK_LOCAL_CUSTOMER`. No header in deployed mode means `None`, and the task is rejected |
| `src/agentic_bank/lending/explain.py` | Strands: `classify_purpose(text) -> Purpose` (structured output, pydantic enum) and `explain(offer) -> str` (given only the offer fields). `BedrockModel(model_id=DESK_MODEL_ID, max_tokens=400)`. `DESK_MODEL=stub` uses a keyword map and a template instead and never imports a model |
| `src/agentic_bank/lending/desk.py` | `LoanDeskExecutor(a2a.server.agent_execution.AgentExecutor)` and `agent_card()` |
| `src/agentic_bank/lending/server.py` | `main()`: `serve_a2a(LoanDeskExecutor(), agent_card(), task_store=...)`. The store is a `DatabaseTaskStore` on `sqlite+aiosqlite:///$TASK_DB` (default `build/tasks.db`) |
| `shopper/__init__.py`, `shopper/graph.py`, `shopper/__main__.py` | the customer's LangGraph agent (below) |
| `tests/test_lending_rules.py` | the only tests |
| `pyproject.toml` | the groups above; add `"shopper"` to ruff `src` if imports sort wrongly |

### Credit rules (`rules.py`): code decides

- Amount: 100000 to 2500000 cents. Outside that range the task is `rejected`.
- Purpose enum: `debt_consolidation, home_improvement, major_purchase, medical, other`.
  `business, education, gambling` are `rejected`.
- Score band: `< 620` means decline (`reason: "score"`). 620-679 is C at 18.99%, 680-739 is B at 12.99%, 740 or more is A at 8.99%.
- APR adjustments: `debt_consolidation` -0.50, `other` +1.00. Term 48 adds 0.75 and term 60 adds 1.50.
  The 60-month term is only offered for bands A and B and amounts of at least $5,000.
- Payment: standard amortization, round half up to cents. DTI = (bureau monthly debt + new
  payment) / monthly income, to 0.1%. Cutoff: 40% (36% for band C). Offer only the terms that pass. If none pass, decline (`reason: "dti"`).
- Offer: `offer_id`, amount, term, apr, monthly, total_interest, dti_after, `soft_pull: true`,
  `expires_at` (+30 days). All amounts are strings with 2 decimals.
- `bureau.json`: alex 752 / income 750000 / debt 110000 cents; sam 655 / 420000 / 150000;
  jordan 590 / 380000 / 60000.
- Tests must reproduce these numbers exactly. alex $8,000 for `debt_consolidation` gives 24 months at 8.49% and 363.61, 36 at 8.49% and 252.50
  (interest 1090.00, DTI 18.0), 48 at 9.24% and 199.99, 60 at 9.99% and 169.94. sam's $8,000 is declined for `dti`. jordan is declined for `score`.
  Also test the band edges (619/620, 739/740), the 60-month rule, and the rejected purposes.

### The executor (`desk.py`): the A2A part to learn

Use `TaskUpdater` explicitly, so every state change is visible in our code:

1. New task (no `context.current_task`): `customer_from_headers()`. None means `updater.reject(...)`.
   Read `amount_cents` from a `DataPart`. Missing or out of range means `reject`. Then `submit()`, `start_work("Verified customer <username>")`,
   then `requires_input(message, final=True)` asking for the purpose.
2. Keep all task state in the **status message's `metadata`**: `{"stage": "purpose"|"term",
   "owner_sub", "amount_cents", "purpose", "options", "bad_answers"}`. On resume, read
   `context.current_task.status.message.metadata`. The task store is then the only state, and a
   restarted process can resume the task.
3. On resume, if `owner_sub` differs from the caller's `sub`, raise `ServerError(InvalidRequestError)`.
   Leave the task untouched.
4. Purpose stage: `classify_purpose`. A rejected purpose means `reject`. Otherwise stream three
   `update_status(working, ...)` messages (soft pull band, DTI, pricing), then compute the options.
   A decline goes to step 6. Otherwise `requires_input` with the options in a `DataPart` and in metadata.
5. Term stage: read `term_months` from a `DataPart`. If it is not one of the options, increment `bad_answers`
   and `requires_input` again with "Choose one of ...". After 3 bad answers, `failed`.
6. Done: `add_artifact([DataPart(offer), TextPart(explain(offer))], name="prequal_offer")`, then `complete()`.
   A decline is also `completed` with `{"decision":"declined","reason":...}`.
7. `cancel()`: `updater.cancel()`.

Why not `StrandsA2AExecutor`: its tool-interrupt mapping to `input-required` works. But it hides
the lifecycle the learner is here to see, keeps interrupt state in process memory, and lets the model
drive the order of steps. Mention it in one docstring line.

### The shopper (`shopper/graph.py`)

A LangGraph `StateGraph` with an `InMemorySaver`. Its state holds: url, token, session_id, card, task_id,
context_id, last state, offer. Nodes:
`discover` (`A2ACardResolver`, then override `card.url` with the URL it was fetched from: behind
a proxy the card's `url` is advisory) -> `start` -> `route` on the last task state:
`input-required` + `awaiting=purpose` goes to `answer_purpose` (the shopper's model, `ChatBedrockConverse`, answers
from a customer brief, or `SHOPPER_MODEL=stub` returns the brief's purpose line). `awaiting=term` goes to `choose_term`
(a LangGraph `interrupt()` that asks the human, or `--auto` takes the lowest monthly payment under the brief's
ceiling). `completed`, `rejected` and `failed` go to `report`. Each send node calls `client.send_message` with
`ClientConfig(streaming=True)` and prints every status update as it arrives.
One `httpx.AsyncClient` carries `Authorization` (if given) and
`X-Amzn-Bedrock-AgentCore-Runtime-Session-Id = "prequal-" + uuid4()` (44 characters, the same for the whole task).
CLI: `python -m shopper --url URL [--token-file F] [--auto] [--amount 8000]`.

### Acceptance checks (run them, paste the output in your report)

1. `uv lock && uv sync`, `uv run ruff check . && uv run ruff format --check . && uv run ty check`.
2. `uv run pytest`: everything passes, including `test_lending_rules.py` and `test_public_tree.py`.
3. Terminal A: `DESK_MODE=local DESK_LOCAL_CUSTOMER=alex DESK_MODEL=stub uv run python -m agentic_bank.lending.server`.
   `curl -s localhost:9000/.well-known/agent-card.json` shows the skill and `streaming: true`.
4. Terminal B: `SHOPPER_MODEL=stub uv run python -m shopper --url http://localhost:9000/ --auto`.
   Expect `submitted`, `working`, input-required (purpose), 3 `working`, input-required (term), `completed`, and the
   36-month offer at 252.50.
5. Restart test: run without `--auto`. At the term prompt, kill and restart terminal A, then answer 36.
   The offer still arrives: the task came back from SQLite.
6. One cheap real run: `DESK_MODEL=bedrock` (`openai.gpt-oss-120b-1:0`, us-east-1) and `SHOPPER_MODEL=bedrock`,
   with `--auto`. Same numbers, and a model-written explanation. Run it once or twice, no loops.
7. `DESK_LOCAL_CUSTOMER=sam`: declined, `dti`. Purpose "start a business": `rejected`.

### Do not

Use `StrandsA2AExecutor` or a2a-sdk 1.x. Let the model compute or pick a number. Put state in module
globals. Add a DynamoDB task store. Write tests for the executor or the shopper.

## Phase 2: Runtime packaging and Terraform (written, NOT applied)

### Files

| File | What |
| --- | --- |
| `scripts/build_loan_desk.sh` | copy of `build_investigator.sh`, group `loan-desk`, output `build/loan_desk.zip`, `main.py` calls `agentic_bank.lending.server.main()`. Run it once locally (it only builds). If `sqlalchemy`, `greenlet` or `aiosqlite` has no cp314 aarch64 wheel, stop and report |
| `infra/app/loan_desk.tf` | gated: `count = var.loan_desk_enabled && local.second_pass ? 1 : 0` (default false) |
| `infra/app/investigator.tf` | the code bucket count becomes `investigator OR loan_desk`. Same resource names, so there are no state moves |
| `infra/app/identity.tf` | a `dynamic "scope"` for `prequal` on `aws_cognito_resource_server.bank`, and the agent client's `allowed_oauth_scopes` gains `<gateway-url>/prequal`. Both only when `loan_desk_enabled` |
| `infra/bootstrap/main.tf` | boundary, apply and plan edits below |
| `docs/architecture.md` | one "What runs where" row, marked **planned, not deployed** |

### `loan_desk.tf` contents

- Execution role `agentic-bank-app-loan-desk` (the `agentic-bank-app-*` pattern; boundary attached), same trust as the investigator.
  Policy: `bedrock:InvokeModel` on `foundation-model/openai.gpt-oss-120b-1:0` only. `s3:GetObject*` on
  `loan-desk/*` in the code bucket. Logs on `/aws/bedrock-agentcore/runtimes/*`. The three workload token actions. Nothing else.
- `aws_s3_object.loan_desk` at key `loan-desk/loan_desk.zip`, `source_hash = filemd5(...)`.
- `aws_bedrockagentcore_agent_runtime.loan_desk`: name `agentic_bank_loan_desk`, `code_configuration`
  (`PYTHON_3_14`, entry `["main.py"]`), `network_mode = "PUBLIC"`, and `protocol_configuration { server_protocol = "A2A" }`.
  `authorizer_configuration { custom_jwt_authorizer { discovery_url = <pool discovery URL, as in gateway.tf>,
  allowed_clients = [agent client id], allowed_scopes = ["${local.stored_gateway_url}/prequal"] } }`.
  `request_header_configuration { request_header_allowlist = ["Authorization"] }`.
  `lifecycle_configuration = [{ idle_runtime_session_timeout = 120, max_lifetime = 1800 }]`.
  `filesystem_configuration { session_storage { mount_path = "/mnt/session" } }`.
  env: `DESK_MODE=runtime`, `DESK_MODEL=bedrock`, `DESK_MODEL_ID`, `TASK_DB=/mnt/session/tasks.db`.
- `aws_ssm_parameter` `/agentic-bank/loan-desk-runtime-arn` (the proof finds it there) and an output.
- Header comment like `investigator.tf`: what it is, the cost, and "before enabling".

### Bootstrap edits (a human applies `infra/bootstrap`)

- Boundary: a statement `AgentRuntimeLogs` (`logs:CreateLogGroup`, `CreateLogStream`, `PutLogEvents`,
  `DescribeLogStreams` on `log-group:/aws/bedrock-agentcore/runtimes/*`) and `AgentCode` (`s3:GetObject*`
  on `arn:aws:s3:::agentic-bank-agent-code-*/*`). AgentCore and Bedrock are already covered.
- Apply role: `AgentCodeBucket` with `s3:*` on `arn:aws:s3:::agentic-bank-agent-code-*` and `/*`
  (same reasoning as `KnowledgeDocsBucket`).
- Plan role: add the agent-code objects to `NoObjectReadsOutsideState.not_resources`, so refresh can read the object.
- Update the investigator's "Before enabling" comment and `docs/investigator.md` step 2: these edits cover it too.

### Acceptance checks

`scripts/build_loan_desk.sh` builds a zip under ~40 MB. `terraform fmt -check` passes on both roots. `terraform init -backend=false && terraform validate`
passes in `infra/app` and `infra/bootstrap`. `uv run pytest` is still green. No plan, no apply.

### Do not

Use containers or ECR (fall back to a container only if the code zip turns out not to support A2A; report it, do not build it). Grant `dynamodb:*` or any table to the desk role. Enable anything by default.
Run `grep -r` over `infra/`.

## Phase 3: the proof (written, NOT run)

`proofs/a2a_loan_prequal.py`, in the style of `proofs/customer_token.py` (`Stack`, `check`, `run`).
The module docstring states what it needs and how long it takes. It talks to
`https://bedrock-agentcore.us-east-1.amazonaws.com/runtimes/{quote(arn, safe='')}/invocations/`.

1. No token: card GET returns 401 with a `WWW-Authenticate` header containing `resource_metadata`.
2. `token_without_scope("alex")` (the `proof` client) returns 403. `token_with_scope("alex", ("read",))` returns 403.
3. `token_with_scope("alex", ("prequal",))`: the card loads, the skill is `personal_loan_prequal`, and `streaming` is true.
4. alex, $8,000, one session id. At least one `working` before each `input-required`. Stage `purpose`, then `term`,
   with options equal to `rules.py` computed locally.
5. Bad term 72: still `input-required`, `bad_answers` is 1.
6. sam's token, same session id and task id: refused, no artifact.
7. `--recycle` (on by default): `StopRuntimeSession` (boto3 `bedrock-agentcore`) for that session. If SigV4 is refused on an
   OAuth runtime, wait 150 s instead. Then answer 36: `completed`, and the artifact equals `rules.py` (252.50, 1090.00).
8. sam's own task returns `declined`, `dti`.
9. The LangGraph shopper in-process (`--auto`, stub shopper model) against the Runtime returns `completed`.

Retry `-32054` "Session operation in progress" with short backoff (the contract says clients must retry it).
Do not run it. Add it to the proofs list in `docs/deploy.md` as "written, not run".

### Do not

Print tokens, ARNs with account IDs, or session payloads beyond the trimmed states. Do not add it to CI.
