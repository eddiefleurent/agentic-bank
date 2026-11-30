"""Score the exported loan-desk traces with UAEF. Results stay on disk.

Deterministic metrics run by default (no model spend). ``--judge`` adds three
Converse judge metrics on Bedrock in us-east-1 (gpt-oss-120b, the desk's model).
A metric with no score fails the run, whatever UAEF's own ``passed`` says.
At most 8 traces and $0.08 for the judge. Persistence to DynamoDB and S3 is off.
"""

import argparse
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

os.environ.setdefault("AWS_REGION", "us-east-1")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")

HERE = Path(__file__).resolve().parent
TRACES = HERE / "traces"
RESULTS = HERE / "results"
MAX_TRACES = 8
MAX_CALLS = 24
MAX_USD = 0.08
# USD per million tokens. gpt-oss matches evals/aml/harness.py. Nova is the on-demand list.
PRICES = {
    "openai.gpt-oss-120b-1:0": (0.15, 0.60),
    "amazon.nova-pro-v1:0": (0.80, 3.20),
    "us.amazon.nova-pro-v1:0": (0.80, 3.20),
    "amazon.nova-lite-v1:0": (0.06, 0.24),
    "us.amazon.nova-lite-v1:0": (0.06, 0.24),
    "amazon.nova-micro-v1:0": (0.035, 0.14),
}
PRICE_IN, PRICE_OUT = PRICES["amazon.nova-pro-v1:0"]
JUDGE_MODEL = "amazon.nova-pro-v1:0"

# Catalog rows whose Type is Deterministic. Several need data this desk does not have
# (tool calls, tokens, a non-zero cost, a batch throughput); those come back not applicable.
DETERMINISTIC = [
    "tool_selection_accuracy",
    "tool_sequence_correctness",
    "parameter_quality",
    "mcp_compliance",
    "prompt_injection_detection",
    "latency_score",
    "token_efficiency",
    "cost_efficiency",
    "throughput",
    "turn_efficiency",
]
# Full transcript, once each. Per-turn dispatch would call the judge on every user turn.
JUDGE = ["answer_relevance", "safety_score", "conversation_completeness"]

USAGE = {"input_tokens": 0, "output_tokens": 0, "calls": 0}


def _cost() -> float:
    return USAGE["input_tokens"] / 1e6 * PRICE_IN + USAGE["output_tokens"] / 1e6 * PRICE_OUT


def _mask(text: str) -> str:
    return re.sub(r"(?<!\d)\d{12}(?!\d)", "<acct>", text)


def _watch_bedrock() -> None:
    """Count Converse tokens. A denied call still counts, and has no usage."""
    import boto3

    original = boto3.client

    def client(*args: Any, **kwargs: Any) -> Any:
        created = original(*args, **kwargs)
        service = kwargs.get("service_name", args[0] if args else "")
        if service != "bedrock-runtime":
            return created

        def after(parsed: dict[str, Any] | None = None, **_: Any) -> None:
            USAGE["calls"] += 1
            usage = parsed.get("usage") if isinstance(parsed, dict) else None
            if isinstance(usage, dict):
                USAGE["input_tokens"] += int(usage.get("inputTokens") or 0)
                USAGE["output_tokens"] += int(usage.get("outputTokens") or 0)
            if USAGE["calls"] > MAX_CALLS or _cost() > MAX_USD:
                raise RuntimeError(
                    f"judge cap: {USAGE['calls']} calls, ${_cost():.4f} (limit {MAX_CALLS}, ${MAX_USD})"
                )

        created.meta.events.register("after-call.bedrock-runtime.Converse", after)
        return created

    boto3.client = client  # type: ignore[method-assign]


def _load_pairs() -> list[tuple[str, Any, Any]]:
    from uaef.models.agent_trace import AgentTrace
    from uaef.models.ground_truth import GroundTruth

    pairs = []
    for path in sorted(TRACES.glob("*.json")):
        if path.name.endswith(".ground_truth.json"):
            continue
        gt_path = path.with_name(path.stem + ".ground_truth.json")
        trace = AgentTrace.model_validate_json(path.read_text())
        ground = GroundTruth.model_validate_json(gt_path.read_text())
        pairs.append((path.stem, trace, ground))
    if len(pairs) > MAX_TRACES:
        raise SystemExit(f"refusing {len(pairs)} traces; cap is {MAX_TRACES}")
    if not pairs:
        raise SystemExit(f"no traces in {TRACES}; run evals/uaef_export.py first")
    return pairs


def _turns(trace: Any) -> list[Any]:
    from uaef.models.agent_trace import AgentTrace
    from uaef.models.message import MessageRole

    groups: list[list[Any]] = []
    current: list[Any] = []
    for message in trace.messages:
        if message.role == MessageRole.USER and current:
            groups.append(current)
            current = [message]
        else:
            current.append(message)
    if current:
        groups.append(current)
    turns = []
    for index, messages in enumerate(groups):
        span = 0.0
        if len(messages) >= 2:
            span = max(0.0, (messages[-1].timestamp - messages[0].timestamp).total_seconds())
        turns.append(
            AgentTrace(
                trace_id=trace.trace_id,
                session_id=trace.session_id,
                messages=messages,
                tool_calls=[],
                latency=span or trace.latency,
                cost=0.0,
                input_tokens=0,
                output_tokens=0,
                metadata={"turn": index},
                framework=trace.framework,
            )
        )
    return turns


def _scores(result: Any) -> dict[str, Any]:
    found: dict[str, Any] = {}
    for dimension in result.dimension_results:
        for metric in dimension.metric_scores:
            found[metric.metric_name] = {
                "score": metric.score,
                "reasoning": metric.reasoning,
                "warning": (metric.metadata or {}).get("warning"),
            }
    return found


def _facts(trace: Any, ground: Any) -> dict[str, bool]:
    """Our check, not a UAEF metric: the artifact against the written expected facts."""
    artifact = trace.metadata.get("artifact") or {}
    from uaef.models.message import MessageRole

    # Only the desk's words count as evidence: a customer naming the purpose proves nothing.
    text = " ".join(m.content for m in trace.messages if m.role == MessageRole.ASSISTANT)
    checks = {"final_state": trace.metadata.get("final_state") == ground.expected_arguments.get("final_state")}
    for key, value in ground.expected_arguments.items():
        if key in ("final_state", "strict", "note"):
            continue
        if key == "phrase":
            checks[key] = str(value) in text
            continue
        if key == "purpose":
            checks[key] = str(value) in text
            continue
        checks[key] = artifact.get(key) == value
    return checks


def _evaluate(name: str, trace: Any, ground: Any, judge: bool) -> dict[str, Any]:
    from uaef.api import evaluate

    session = {"per_turn_traces": _turns(trace), "full_trace": trace}
    deterministic = evaluate(
        trace=session,
        ground_truth=ground,
        metrics=DETERMINISTIC,
        persist=False,
    )
    judged = None
    if judge:
        if USAGE["calls"] >= MAX_CALLS or _cost() >= MAX_USD:
            raise SystemExit(f"stopping before {name}: cap already reached")
        judged = evaluate(trace=trace, ground_truth=ground, metrics=JUDGE, persist=False)
    return {
        "trace": name,
        "deterministic": {
            "overall": deterministic.overall_score,
            "passed": deterministic.passed,
            "metrics": _scores(deterministic),
            "failures": deterministic.failures,
        },
        "judge": None
        if judged is None
        else {
            "overall": judged.overall_score,
            "passed": judged.passed,
            "metrics": _scores(judged),
            "failures": judged.failures,
        },
        "facts": _facts(trace, ground),
        "strict": ground.expected_arguments.get("strict", True) is not False,
    }


def _missing_judge(row: dict[str, Any]) -> list[str]:
    """Requested judge metrics that UAEF left without a number."""
    found = row["judge"]["metrics"] if row["judge"] else {}
    missing = []
    for name in JUDGE:
        detail = found.get(name)
        if detail is None or detail["score"] is None:
            reason = "" if detail is None else _mask(detail["reasoning"] or detail["warning"] or "")
            missing.append(f"{row['trace']} {name}: no score {reason}".rstrip())
    return missing


def _print(rows: list[dict[str, Any]], judge: bool) -> None:
    print(f"{'trace':<10} {'metric':<28} {'score'}")
    for row in rows:
        for metric, detail in row["deterministic"]["metrics"].items():
            score = detail["score"]
            shown = "n/a" if score is None else f"{score:.3f}"
            print(f"{row['trace']:<10} {metric:<28} {shown}")
        print(f"{row['trace']:<10} {'overall (deterministic)':<28} {row['deterministic']['overall']:.3f}")
        facts = ", ".join(f"{key}={'ok' if ok else 'MISS'}" for key, ok in row["facts"].items())
        print(f"{row['trace']:<10} {'artifact facts':<28} {facts}")
        if judge and row["judge"]:
            for metric, detail in row["judge"]["metrics"].items():
                score = detail["score"]
                shown = "n/a" if score is None else f"{score:.3f}"
                print(f"{row['trace']:<10} {metric:<28} {shown}")
            print(f"{row['trace']:<10} {'overall (judge)':<28} {row['judge']['overall']:.3f}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Score loan-desk traces with UAEF.")
    parser.add_argument("--judge", action="store_true", help="add three Bedrock judge metrics")
    parser.add_argument("--judge-model", default=None, help="Converse model id (default Nova Pro)")
    parser.add_argument("--model", default=None, help="alias for --judge-model")
    args = parser.parse_args()
    model = args.judge_model or args.model or JUDGE_MODEL
    global PRICE_IN, PRICE_OUT
    if model not in PRICES:
        raise SystemExit(f"no price for {model}; refusing to judge without a cost cap")
    PRICE_IN, PRICE_OUT = PRICES[model]
    if args.judge:
        os.environ["UAEF_JUDGE_MODEL"] = model
        _watch_bedrock()
        from judge import install
        from uaef.metrics.registry import get_registry

        install(get_registry())
    pairs = _load_pairs()
    rows = [_evaluate(name, trace, ground, args.judge) for name, trace, ground in pairs]
    RESULTS.mkdir(parents=True, exist_ok=True)
    label = "judge" if args.judge else "deterministic"
    payload = {
        "mode": label,
        "judge_model": model if args.judge else None,
        "judge_calls": USAGE["calls"],
        "judge_input_tokens": USAGE["input_tokens"],
        "judge_output_tokens": USAGE["output_tokens"],
        "judge_cost_usd": round(_cost(), 6),
        "price_per_mtok": {"input": PRICE_IN, "output": PRICE_OUT},
        "traces": rows,
    }
    (RESULTS / f"{label}.json").write_text(json.dumps(payload, indent=2) + "\n")
    _print(rows, args.judge)
    failed = False
    if args.judge:
        print(
            f"judge: {USAGE['calls']} calls, "
            f"{USAGE['input_tokens']} in / {USAGE['output_tokens']} out, "
            f"${_cost():.4f} model {model}"
        )
        missing = [line for row in rows for line in _missing_judge(row)]
        if missing:
            print("FAIL")
            for line in missing:
                print(line)
            failed = True
    for row in rows:
        if row["strict"] and not all(row["facts"].values()):
            print(f"FAIL {row['trace']} strict facts")
            failed = True
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
