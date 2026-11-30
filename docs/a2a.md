# Loan pre-qualification desk: agent to agent (A2A)

Status: built and run locally (stub and Bedrock models); Terraform and the proof are written, not applied or run. Build plan: [a2a-build-plan.md](a2a-build-plan.md).

## Why this scenario

The rest of the bank is MCP: the customer's agent calls bank **tools** and drives every step
itself. Some jobs are a conversation with a bank **agent** instead. It asks questions, works for a
while, and hands back a result. A loan pre-qualification is that kind of job. The customer's own
shopping agent asks the bank's Underwriting Agent for a soft-pull personal-loan offer. The bank
agent asks for the loan purpose, runs its checks while it streams progress, asks which term the
customer wants, and returns an offer.

That one exchange uses every A2A part worth learning: Agent Card discovery, a bearer token checked
before any code runs, a task with a lifecycle, streamed status updates, two `input-required`
pauses, an artifact as the result, and two frameworks (LangGraph and Strands) that know nothing
about each other. **The model interviews and explains; code decides.** The credit score bands,
the DTI cutoff, APR and payment math live in `lending/rules.py`. The model only turns "paying off
two cards" into `debt_consolidation` and writes a plain-language summary of numbers it is given.

## Who calls whom

```mermaid
flowchart LR
  C[Customer] -->|signs in once: password + TOTP| COG[Cognito pool agentic-bank-customers]
  C -->|brief: amount, preferences| SA[Shopping agent<br/>LangGraph + a2a-sdk client]
  SA -->|GET agent card, then message/stream<br/>Bearer = customer's access token| RT[AgentCore Runtime<br/>protocol A2A, JWT authorizer]
  RT -->|JSON-RPC pass-through, port 9000<br/>Authorization header allowlisted| UA[Underwriting Agent<br/>a2a-sdk executor + Strands]
  UA --> RULES[lending/rules.py<br/>tiers, DTI, APR, payment]
  UA --> BUR[Mock bureau<br/>lending/bureau.json]
  UA -->|classify purpose, explain offer| BR[Bedrock gpt-oss-120b]
  UA --> TS[(Task store: SQLite on<br/>Runtime session storage /mnt/session)]
  SA -.->|same customer, other job| GW[MCP gateway: unchanged]
```

## The Agent Card

Served at `/.well-known/agent-card.json`. On AgentCore the card is behind the same JWT check as
everything else, so the client sends its token even to discover. Schema: a2a-sdk 0.3 (`protocolVersion` 0.3.0).

```json
{
  "name": "Agentic Bank Underwriting Agent",
  "description": "Soft-pull personal loan pre-qualification. Asks for purpose and term; returns an offer. No hard pull, no commitment.",
  "url": "https://bedrock-agentcore.us-east-1.amazonaws.com/runtimes/<escaped-runtime-arn>/invocations/",
  "version": "0.1.0",
  "protocolVersion": "0.3.0",
  "preferredTransport": "JSONRPC",
  "capabilities": {"streaming": true, "pushNotifications": false},
  "defaultInputModes": ["text/plain", "application/json"],
  "defaultOutputModes": ["text/plain", "application/json"],
  "securitySchemes": {"cognito": {"type": "openIdConnect", "openIdConnectUrl": "https://cognito-idp.us-east-1.amazonaws.com/<pool-id>/.well-known/openid-configuration"}},
  "security": [{"cognito": ["<gateway-url>/prequal"]}],
  "skills": [{
    "id": "personal_loan_prequal",
    "name": "Personal loan pre-qualification",
    "description": "Send {amount_cents}. The agent asks for purpose, then term, and returns a prequal_offer artifact.",
    "tags": ["lending", "soft-pull"],
    "examples": ["Pre-qualify me for $8,000"]
  }]
}
```

## A task, turn by turn

Customer alex, $8,000. Messages are trimmed. `kind` fields are the 0.3 wire format.

1. **Start** (`message/stream`): `{"role":"user","parts":[{"kind":"text","text":"Pre-qualify me for $8,000"},{"kind":"data","data":{"amount_cents":800000}}]}`.
   The server creates task `t-1` in context `c-1` and streams `status: submitted`, then `working`
   with "Verified customer alex from the token".
2. **input-required #1, purpose.** Status message: `{"kind":"text","text":"What is the loan for?"}`
   plus `{"kind":"data","data":{"awaiting":"purpose"}}`. The stream ends; the task is parked.
3. **Answer**: `{"taskId":"t-1","contextId":"c-1","parts":[{"kind":"text","text":"Paying off two credit cards"}]}`.
   Strands classifies it as `debt_consolidation`. A business, tuition or gambling purpose ends the
   task as `rejected`.
4. **Working, streamed**: "Soft pull: score band A (does not affect your credit score)",
   "Debt-to-income checked for 4 terms", "Priced 4 terms".
5. **input-required #2, term.** `{"awaiting":"term","options":[{"term_months":24,"apr":"8.49","monthly":"363.61"},{"term_months":36,"apr":"8.49","monthly":"252.50"},{"term_months":48,"apr":"9.24","monthly":"199.99"},{"term_months":60,"apr":"9.99","monthly":"169.94"}]}`.
   Only terms that pass the DTI cutoff are offered. Code computed every number.
6. **Answer**: `{"kind":"data","data":{"term_months":36}}`. A term not in the options keeps the
   task in `input-required` with "Choose one of 24, 36, 48, 60".
7. **completed, with artifact** `prequal_offer`:
   `{"kind":"data","data":{"decision":"prequalified","offer_id":"pq_alex_...","amount":"8000.00","term_months":36,"apr":"8.49","monthly":"252.50","total_interest":"1090.00","dti_after":"18.0","soft_pull":true,"expires_at":"..."}}`
   plus a text part Strands wrote from those fields only. sam (score band C, high DTI) ends `completed` with
   `{"decision":"declined","reason":"dti"}`: a decline is an answer, not an error.

In LangGraph, step 2 is answered by the shopping agent's model from the customer's brief. Step 5 is
a LangGraph `interrupt()` that asks the human, or `--auto` picks the cheapest monthly payment under
the brief's ceiling. A2A's `input-required` and LangGraph's `interrupt` are the same idea on two
sides of the wire.

## MCP and A2A for the same customer

| | MCP gateway (today) | A2A desk (this) |
| --- | --- | --- |
| The other side is | tools: `get_accounts`, `propose_transfer` | an agent with its own goal and rules |
| Who runs the loop | the customer's agent | the bank agent runs its own; the client answers questions |
| Discovery | `tools/list` | Agent Card |
| State | none per call | a task: submitted, working, input-required, completed, rejected |
| Progress | one reply per call | streamed status updates (SSE) |
| Result | tool JSON | an artifact |
| Auth | same Cognito token, gateway JWT authorizer, Cedar per tool | same token, Runtime JWT authorizer (`allowed_clients` + `allowed_scopes`) |
| Fits | "show my balance", "send $500" | "find me a loan", anything that needs a back-and-forth |

## Reused and new

**Reused:** the Cognito pool and `agent` client, the customer token as identity (decision 0001's idea,
with the subject taken from the token and never from the message), `proofs/_common.py` sign-in, the code bucket and
zip build of the investigator, the workload boundary, "model advises, code decides".
**New:** scope `prequal` on the existing resource server, `src/agentic_bank/lending/`, `shopper/`
(the customer-side LangGraph agent; not bank code, never in the zip), `infra/app/loan_desk.tf`,
`proofs/a2a_loan_prequal.py`. **Unchanged:** the MCP gateway, Cedar, every Lambda.

## Deploy on AgentCore Runtime

- `server_protocol = "A2A"`: the Runtime proxies JSON-RPC to port 9000 at `/` and serves the card
  path. `bedrock_agentcore.runtime.serve_a2a` handles port, `/ping` and session headers.
- **Inbound auth:** `custom_jwt_authorizer` on the pool's discovery URL. Cognito access tokens
  have no `aud`, so it checks `allowed_clients = [agent]` and `allowed_scopes = [<gateway-url>/prequal]`.
  The `proof` client and an `agent` token without `prequal` are refused before our code runs.
- **Who is the customer:** `request_header_allowlist = ["Authorization"]` passes the token through;
  the server reads `sub` and `username` from it (already verified by the Runtime). Without the allowlist
  the header is missing and the server rejects the task instead of guessing.
- **Paused tasks:** one Runtime session per task. The client sends the same
  `X-Amzn-Bedrock-AgentCore-Runtime-Session-Id` (33+ characters) on every call. An idle session is stopped after
  120 s. A resume with the same id gets a fresh microVM. The task survives because
  the a2a-sdk `DatabaseTaskStore` writes SQLite to Runtime **session storage** (`/mnt/session`, preview),
  which is remounted for that session id. The task row also records its owner's `sub`; a different
  customer resuming it is refused (a `context_id` is not an auth boundary).
- **IAM and bootstrap (human applies):** the workload boundary gains logs on
  `/aws/bedrock-agentcore/runtimes/*` and `s3:GetObject` on the agent-code bucket; the apply role gains S3 on that
  bucket; the plan role's object-read deny exempts it. These are the same gaps that block the
  investigator, so one bootstrap change unblocks both. The execution role gets `bedrock:InvokeModel`
  on one model, its logs, workload tokens and nothing else: no table rights.

## The proof

`proofs/a2a_loan_prequal.py` (written, not yet run) checks, against the deployed Runtime: no token -> 401
with `WWW-Authenticate`; a `proof` client token -> 403; an `agent` token with only `read` -> 403;
the card is served with the `personal_loan_prequal` skill; alex's task streams `working` updates, pauses twice,
rejects a bad term, and survives a forced `StopRuntimeSession` before the last answer.
The offer's numbers equal `rules.py` run locally. sam cannot resume alex's task. sam's own run is a DTI decline. One run goes through the LangGraph shopper
with `--auto` to show the interop end to end.

## Cost guardrails

- Idle is about $0: Runtime bills CPU only while working. Memory is billed while a session lives,
  hence the 120 s idle timeout and a 30-minute `max_lifetime`.
- Two small model calls per task (purpose, explanation), `max_tokens` 400, on
  `openai.gpt-oss-120b-1:0`: well under $0.001. `DESK_MODEL=stub` and `SHOPPER_MODEL=stub` run with no model at all.
- Three bad answers in a row end the task as `failed`. The account budget (`infra/bootstrap/budget.tf`) still applies.
- `loan_desk_enabled = false` by default: merging the Terraform creates nothing.

## Out of scope

- Accepting the offer. It would follow decision 0004: a `propose_loan` writes a `PENDING` row, and only the
  bank app's fresh MFA approval books it. That flow already exists and this desk does not teach anything new about it.
- Hard pulls, real bureaus, income verification from deposits, adverse-action notices.
- a2a-sdk 1.x (new wire format; Strands and the AgentCore samples are on 0.3), push notifications,
  gRPC, a VPC, a DynamoDB task store (the right next step if tasks must outlive one session).
