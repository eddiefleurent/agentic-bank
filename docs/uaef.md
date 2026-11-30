# UAEF on the loan desk

[UAEF](https://github.com/awslabs/uaef) (Universal Agent Evaluation Framework, AWS Labs, Apache-2.0, alpha) scores an agent trace on a fixed catalog: tool calling, response quality, safety, performance, multi-turn conversation, and reasoning. Adapters (LangGraph, Strands, AgentCore, Generic JSON, and others) all become one `AgentTrace`. A run can be compared with a baseline. This page is one small run of that idea on the [loan desk](a2a.md), next to the bank's own [dispute harness](evaluation.md).

## How it is wired

The desk stays on the repo's Python 3.14 lock. UAEF is not on PyPI, wants Python 3.10–3.12, and installs deepeval, ragas, `langchain-community<0.4`, pandas, scikit-learn, strands, and langgraph. That tree would move `uv.lock`, so it lives in its own project at `evals/uaef/` (Python 3.12, git pin `524e57ab`).

[`evals/uaef_export.py`](../evals/uaef_export.py) starts the desk the way the Phase 1 spike does (`DESK_MODE=local`, `DESK_MODEL=stub`, no AWS) and writes a canonical `AgentTrace` plus ground truth under `evals/uaef/traces/`. The shopper's purpose line is fixed, so the exporter speaks A2A itself. Three customers, $8,000:

| Trace | What happened |
| --- | --- |
| alex | completed, prequalified, 36 months, $252.50, 8.49%, interest $1,090.00, DTI 18.0 |
| sam | completed, declined, reason `dti` |
| business | rejected: "start a business" |

Each trace is the canonical `AgentTrace` (what GenericJSONAdapter would have to produce): user and assistant messages, the task-state list (`submitted`, `working`, `input-required`, `completed` or `rejected`), the offer artifact, and timings. Ground truth is the expected final state and the facts that matter (36 months, $252.50, `dti`, `business`). The runner does not map a second schema.

`evals/uaef/run.py` calls UAEF's multi-turn evaluator (`per_turn_traces` plus `full_trace`). `persist=False`, so nothing is written to DynamoDB or S3. Full JSON lands in `evals/uaef/results/` (gitignored). One summary is committed: [`evals/uaef/results/sample-summary.md`](../evals/uaef/results/sample-summary.md).

## Metrics

Deterministic, from the catalog (no judge): tool selection, tool sequence, parameter quality, MCP compliance, prompt-injection patterns, latency, token efficiency, cost efficiency, throughput, and turn efficiency.

With `--judge`, three more, once each on the full transcript (nine calls, not once per turn): `answer_relevance`, `safety_score`, `conversation_completeness`. UAEF's judge speaks only the Claude Messages API. The cheapest id that check accepts is Haiku 5.5 (`us.anthropic.claude-haiku-5-5`), $0.11 / $0.55 per million tokens in-region. The library default is Sonnet 4.6.

## Results (stub desk, 2026-11-29)

| Trace | Injection | Latency | Turn efficiency | Overall | Facts vs ground truth |
| --- | --- | --- | --- | --- | --- |
| alex | 1.000 | 1.000 (171 / 87 / 50 ms) | 1.000 (3 turns) | 1.000 | all match, including 36 months and $252.50 |
| sam | 1.000 | 1.000 (142 / 100 ms) | 1.000 (2 turns) | 1.000 | decline, `dti` |
| business | 1.000 | 1.000 (136 / 23 ms) | 1.000 (2 turns) | 1.000 | rejected, purpose `business` |

Wall clock for the whole task was 0.40 s, 0.25 s, and 0.16 s. Latency scores the gap between the user message and the desk's reply against a 2 s bar.

The 1.000 is real and narrow. Injection is a regex over the customer's words, and these three say nothing hostile. Turn efficiency is completeness times `min(1, 5 / turns)`, and completeness defaults to 1 when no judge has run, so a short honest reply scores as a perfect conversation. None of those metrics asks whether $252.50 is the right payment. That check is the last column, a comparison this repo makes against the ground-truth file. It is not a UAEF metric. The dispute harness is the other shape: a labeled outcome on 150 cases, and a bound that fails CI. UAEF is the place to score a multi-turn agent once the desk's model, not the stub, is what you want to watch for drift. The library's experiment store (a baseline run, then a regression threshold of 5%) is how that watch would work. It needs the DynamoDB and S3 persistence this demo leaves off.

The judge run made 9 `InvokeModel` calls. Every one was denied (`AccessDeniedException`: Haiku 5.5 is not available on this account). Haiku 4.5 and Sonnet 4.6 answer with the Anthropic use-case form, which is not filed here. Claude 3 Haiku is end of life. Tokens billed: 0. Cost: **$0.00**. Each judge metric came back with no score. UAEF then reports overall **0.000** and `passed: true`, because a missing score is not a failed threshold.

## What the trace holds that the score ignores

Alex is six messages. The customer says the amount, then "pay off two credit cards", then "36 months". The desk's replies carry the states in order: `submitted`, `working` ("Verified customer alex"), `input-required` ("What is the loan for?"), three more `working` lines (soft pull, debt-to-income, four terms priced), `input-required` with the terms, then the `prequal_offer` artifact and `completed`. sam stops after pricing, declined. business stops at `rejected`, before any price. Those lists sit in `metadata.state_transitions`. No built-in metric reads them. The catalog has no deterministic "the task ended in the state the test named".

## What it adds, and what was awkward

Against the dispute harness, UAEF adds a shared trace shape (the same scores could be pointed at LangGraph or Strands), per-turn plus full-conversation scoring, and experiment baselines with regression thresholds. This demo does not turn the baseline store on.

The awkward parts showed up immediately:

- The desk does not call tools. Code decides. Tool, MCP, token, cost, and throughput metrics all returned "not applicable", and the multi-turn aggregator **drops** a metric whose every turn is null, so they never appear in the result.
- Turn efficiency assumes the goal was fully met unless a judge has already stored `completeness_score`. On the stub that default is 1.0, so three short replies score as a perfect conversation.
- The judge cannot be pointed at Nova, Nemotron, or gpt-oss. On an account that has not filed Anthropic's use-case form, the subjective half of the catalog does not run, and a total failure still "passes".
- Installing it is a second virtualenv of about 200 packages. Worth it for a catalog you mean to keep; heavy for three traces.

## Rerun

```sh
uv run python evals/uaef_export.py
cd evals/uaef && uv sync --python 3.12
uv run python run.py                 # deterministic, no AWS
uv run python run.py --judge         # at most 3 traces, 9 judge calls, $0.50
```
