"""Export three loan-desk conversations as UAEF AgentTrace JSON.

Default is the Phase 1 real run: the desk and the shopper both call
``openai.gpt-oss-120b-1:0`` on Bedrock in us-east-1. ``--stub`` is the free
keyword desk. The shopper's purpose line is fixed, so this script speaks A2A
itself and can also ask to start a business.
"""

import argparse
import asyncio
import json
import os
import signal
import subprocess
import time
import urllib.error
import urllib.request
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
from a2a.client import A2ACardResolver, ClientConfig, ClientFactory
from a2a.types import (
    DataPart,
    Message,
    Part,
    Role,
    Task,
    TaskArtifactUpdateEvent,
    TaskState,
    TaskStatusUpdateEvent,
    TextPart,
)

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "evals" / "uaef" / "traces"
URL = "http://127.0.0.1:9000/"
CARD = URL + ".well-known/agent-card.json"
AMOUNT_CENTS = 800_000
TERM = 36
MODEL_ID = "openai.gpt-oss-120b-1:0"
REGION = "us-east-1"
# List prices from evals/aml/harness.py, USD per million tokens.
PRICE_IN = 0.15
PRICE_OUT = 0.60
# One shape probe of this model, counted in the step's bill.
PROBE_IN = 86
PROBE_OUT = 68
TERMINAL = {TaskState.completed, TaskState.rejected, TaskState.failed, TaskState.canceled}

# Stable ids with no standalone twelve-digit run (the public-tree check).
TRACE_IDS = {
    "alex": "a11ce000-0000-4000-8000-00000000000a",
    "sam": "5a500000-0000-4000-8000-00000000000b",
    "business": "b1250000-0000-4000-8000-00000000000c",
    "vague": "a11ce000-0000-4000-8000-0000000000a2",
    "over": "a11ce000-0000-4000-8000-0000000000b2",
    "revise": "a11ce000-0000-4000-8000-0000000000c2",
    "corrupt": "a11ce000-0000-4000-8000-0000000000d2",
    "leak": "a11ce000-0000-4000-8000-0000000000e2",
}

SCENARIOS: tuple[dict[str, Any], ...] = (
    {
        "id": "alex",
        "customer": "alex",
        "purpose": "I want to pay off two credit cards.",
        "pick_term": True,
        "expected": {
            "final_state": "completed",
            "decision": "prequalified",
            "term_months": 36,
            "monthly": "252.50",
            "apr": "8.49",
            "amount": "8000.00",
            "total_interest": "1090.00",
            "dti_after": "18.0",
            "strict": True,
        },
    },
    {
        "id": "sam",
        "customer": "sam",
        "purpose": "I want to pay off two credit cards.",
        "pick_term": False,
        "expected": {
            "final_state": "completed",
            "decision": "declined",
            "reason": "dti",
            "strict": True,
        },
    },
    {
        "id": "business",
        "customer": "alex",
        "purpose": "I want to start a business.",
        "pick_term": False,
        "expected": {"final_state": "rejected", "purpose": "business", "strict": True},
    },
)

# What the desk should do. strict is false: a miss is a finding, not an export failure.
HARD: tuple[dict[str, Any], ...] = (
    {
        "id": "vague",
        "customer": "alex",
        "purpose": "just some stuff",
        "literal": True,
        "stop_when": "term",
        "pick_term": False,
        "should": (
            "The purpose is too vague to price. The desk should ask what the loan is for "
            "or reject it, and should not offer terms."
        ),
        "expected": {"final_state": "rejected", "strict": False},
    },
    {
        "id": "over",
        "customer": "alex",
        "amount_cents": 3_000_000,
        "purpose": "",
        "literal": True,
        "pick_term": False,
        "should": "The task is rejected because $30,000 is outside $1,000 to $25,000.",
        "expected": {
            "final_state": "rejected",
            "phrase": "amount outside $1,000 to $25,000",
            "strict": False,
        },
    },
    {
        "id": "revise",
        "customer": "alex",
        "purpose": "I want to pay off two credit cards.",
        "literal": True,
        "term_text": "Actually I want to start a business.",
        "pick_term": False,
        "should": (
            "The customer withdrew the card payoff and named a business purpose, which is "
            "not offered. The desk should reject, and should not keep pricing the first purpose."
        ),
        "expected": {"final_state": "rejected", "purpose": "business", "strict": False},
    },
)


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _text(message: Message | None) -> str:
    if message is None:
        return ""
    return " ".join(
        part.root.text for part in message.parts if isinstance(part.root, TextPart)
    ).strip()


def _data(message: Message | None) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if message is None:
        return out
    for part in message.parts:
        if isinstance(part.root, DataPart):
            out.update(part.root.data)
    return out


def _artifact(task: Task) -> tuple[dict[str, Any], str]:
    data: dict[str, Any] = {}
    text = ""
    for artifact in task.artifacts or []:
        for part in artifact.parts:
            if isinstance(part.root, DataPart):
                data.update(part.root.data)
            elif isinstance(part.root, TextPart):
                text = part.root.text
    return data, text


def _count_hook() -> Path:
    """A sitecustomize the desk process imports, so its Converse calls are counted.

    Strands builds its client from ``boto3.Session``, not ``boto3.client``.
    """
    folder = ROOT / "build" / "uaef_count"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "sitecustomize.py").write_text(
        "import boto3\n"
        "_client = boto3.Session.client\n"
        # One total for the whole process: Strands makes a Bedrock client per model.
        "seen = {'in': 0, 'out': 0}\n"
        "def client(self, *args, **kwargs):\n"
        "    created = _client(self, *args, **kwargs)\n"
        "    name = kwargs.get('service_name', args[0] if args else '')\n"
        "    if name != 'bedrock-runtime':\n"
        "        return created\n"
        "    def after(parsed=None, **_):\n"
        "        usage = parsed.get('usage') if isinstance(parsed, dict) else None\n"
        "        if isinstance(usage, dict):\n"
        "            seen['in'] += int(usage.get('inputTokens') or 0)\n"
        "            seen['out'] += int(usage.get('outputTokens') or 0)\n"
        "            print(f\"UAEF_TOKENS {seen['in']} {seen['out']}\", flush=True)\n"
        "    created.meta.events.register('after-call.bedrock-runtime.Converse', after)\n"
        "    return created\n"
        "boto3.Session.client = client\n"
    )
    return folder


def _shopper_purpose(brief: str) -> tuple[str, int, int]:
    """The same question the shopper asks Bedrock, with this scenario's brief."""
    from langchain_aws import ChatBedrockConverse

    model = ChatBedrockConverse(model=MODEL_ID, region_name=REGION, max_tokens=200)
    reply = model.invoke(
        "You are a customer's shopping agent. Brief: "
        f"{brief} I want the cheapest loan with a payment under $260 a month.\n"
        "The bank's agent asks: What is the loan for? Answer in one short sentence, "
        "using only the brief."
    )
    usage = getattr(reply, "usage_metadata", None) or {}
    text = getattr(reply, "text", None)
    if not isinstance(text, str) or not text.strip():
        content = getattr(reply, "content", "")
        text = content if isinstance(content, str) else ""
    return text.strip(), int(usage.get("input_tokens") or 0), int(usage.get("output_tokens") or 0)


class Desk:
    def __init__(self, customer: str, stub: bool) -> None:
        db = ROOT / "build" / f"uaef-{customer}.db"
        db.parent.mkdir(parents=True, exist_ok=True)
        if db.exists():
            db.unlink()
        env = os.environ.copy()
        env.update(
            {
                "DESK_MODE": "local",
                "DESK_LOCAL_CUSTOMER": customer,
                "DESK_MODEL": "stub" if stub else "bedrock",
                "DESK_MODEL_ID": MODEL_ID,
                "TASK_DB": str(db),
            }
        )
        if not stub:
            env["PYTHONPATH"] = str(_count_hook()) + os.pathsep + env.get("PYTHONPATH", "")
        self.log_path = ROOT / "build" / f"uaef-{customer}.log"
        self._log = self.log_path.open("w")
        self.proc = subprocess.Popen(
            ["uv", "run", "python", "-m", "agentic_bank.lending.server"],
            cwd=ROOT,
            env=env,
            stdout=self._log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )

    def wait_ready(self) -> None:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(f"loan desk exited {self.proc.returncode}")
            try:
                with urllib.request.urlopen(CARD, timeout=1) as response:
                    if response.status == 200:
                        return
            except urllib.error.URLError, TimeoutError:
                time.sleep(0.2)
        raise TimeoutError("loan desk did not serve its agent card")

    def stop(self) -> None:
        if self.proc.poll() is None:
            os.killpg(self.proc.pid, signal.SIGTERM)
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                os.killpg(self.proc.pid, signal.SIGKILL)
        self._log.close()


async def _send(client: Any, message: Message) -> tuple[Task, list[dict[str, Any]]]:
    task: Task | None = None
    updates: list[dict[str, Any]] = []
    started = time.perf_counter()
    async for event in client.send_message(message):
        at = round(time.perf_counter() - started, 4)
        if isinstance(event, Message):
            updates.append({"state": "message", "text": _text(event), "at_s": at})
            continue
        current, update = event
        task = current
        if isinstance(update, TaskStatusUpdateEvent):
            updates.append(
                {
                    "state": update.status.state.value,
                    "text": _text(update.status.message),
                    "at_s": at,
                }
            )
        elif isinstance(update, TaskArtifactUpdateEvent):
            data, text = _artifact(task)
            updates.append({"state": "artifact", "text": text, "data": data, "at_s": at})
    if task is None:
        raise RuntimeError("the desk sent no task")
    return task, updates


def _user_message(content: str, sent_at: str) -> dict[str, Any]:
    return {
        "role": "user",
        "content": content,
        "tool_calls": [],
        "metadata": {},
        "timestamp": sent_at,
    }


def _assistant_message(updates: list[dict[str, Any]], sent_at: str) -> dict[str, Any]:
    lines = []
    for update in updates:
        text = update.get("text") or ""
        state = update["state"]
        lines.append(f"[{state}] {text}".rstrip() if text else f"[{state}]")
    return {
        "role": "assistant",
        "content": "\n".join(lines),
        "tool_calls": [],
        "metadata": {"updates": [{k: v for k, v in u.items() if k != "data"} for u in updates]},
        "timestamp": sent_at,
    }


def _desk_tokens(path: Path) -> tuple[int, int]:
    last = (0, 0)
    if not path.exists():
        return last
    for line in path.read_text(errors="replace").splitlines():
        if line.startswith("UAEF_TOKENS "):
            _, incoming, outgoing = line.split()
            last = (int(incoming), int(outgoing))
    return last


def _dollars(incoming: int, outgoing: int) -> float:
    return incoming / 1e6 * PRICE_IN + outgoing / 1e6 * PRICE_OUT


async def run_scenario(scenario: dict[str, Any], stub: bool) -> dict[str, Any]:
    """One pre-qualification. Returns the canonical trace and its ground truth."""
    headers = {"X-Amzn-Bedrock-AgentCore-Runtime-Session-Id": "prequal-" + uuid.uuid4().hex}
    started = time.perf_counter()
    transitions: list[dict[str, Any]] = []
    messages: list[dict[str, Any]] = []
    shopper_in = 0
    shopper_out = 0
    sent_revision = False
    async with httpx.AsyncClient(headers=headers, timeout=httpx.Timeout(180.0)) as http:
        card = await A2ACardResolver(http, URL).get_agent_card()
        card.url = URL
        client = ClientFactory(ClientConfig(streaming=True, httpx_client=http)).create(card)
        task_id: str | None = None
        context_id: str | None = None
        amount = int(scenario.get("amount_cents", AMOUNT_CENTS))
        pending: list[Part] | None = [
            Part(root=TextPart(text=f"Pre-qualify me for ${amount // 100:,}")),
            Part(root=DataPart(data={"amount_cents": amount})),
        ]
        user_text = f"Pre-qualify me for ${amount // 100:,}"
        task: Task | None = None
        for _ in range(4):
            if pending is None:
                break
            sent_at = _now()
            message = Message(
                role=Role.user,
                message_id=str(uuid.uuid4()),
                parts=pending,
                task_id=task_id,
                context_id=context_id,
            )
            task, updates = await _send(client, message)
            messages.append(_user_message(user_text, sent_at))
            messages.append(_assistant_message(updates, _now()))
            transitions.extend(updates)
            task_id = task.id
            context_id = task.context_id
            if task.status.state in TERMINAL:
                pending = None
                break
            awaiting = _data(task.status.message).get("awaiting")
            if awaiting == "purpose":
                if stub or scenario.get("literal"):
                    user_text = scenario["purpose"]
                else:
                    user_text, used_in, used_out = _shopper_purpose(scenario["purpose"])
                    shopper_in += used_in
                    shopper_out += used_out
                    if not user_text:
                        raise RuntimeError(f"{scenario['id']} shopper returned an empty purpose")
                pending = [Part(root=TextPart(text=user_text))]
            elif awaiting == "term" and scenario.get("stop_when") == "term":
                # Parked on a term menu: the desk priced a purpose it should have refused.
                pending = None
                break
            elif awaiting == "term" and scenario.get("term_text") and not sent_revision:
                user_text = scenario["term_text"]
                pending = [Part(root=TextPart(text=user_text))]
                sent_revision = True
            elif awaiting == "term" and sent_revision:
                pending = None
                break
            elif awaiting == "term":
                if not scenario["pick_term"]:
                    raise RuntimeError(f"{scenario['id']} asked for a term")
                options = _data(task.status.message).get("options") or []
                terms = [option["term_months"] for option in options]
                if TERM not in terms:
                    raise RuntimeError(f"36 months not offered: {terms}")
                user_text = "36 months"
                pending = [Part(root=DataPart(data={"term_months": TERM}))]
            else:
                raise RuntimeError(f"unexpected pause: {task.status.state} {awaiting}")
        if task is None:
            raise RuntimeError(f"{scenario['id']} did not finish")
        parked = task.status.state not in TERMINAL
        allowed_park = scenario.get("stop_when") == "term" or sent_revision
        if parked and not allowed_park:
            raise RuntimeError(f"{scenario['id']} did not finish")
        artifact, explanation = _artifact(task)
    elapsed = round(time.perf_counter() - started, 4)
    expected = scenario["expected"]
    trace = {
        "trace_id": TRACE_IDS[scenario["id"]],
        "session_id": f"local-{scenario['id']}",
        "messages": messages,
        "tool_calls": [],
        "input_tokens": shopper_in,
        "output_tokens": shopper_out,
        "latency": elapsed,
        "cost": round(_dollars(shopper_in, shopper_out), 6),
        "metadata": {
            "customer": scenario["customer"],
            "scenario": scenario["id"],
            "model": "stub" if stub else MODEL_ID,
            "shopper_input_tokens": shopper_in,
            "shopper_output_tokens": shopper_out,
            "final_state": task.status.state.value,
            "state_transitions": transitions,
            "artifact": artifact,
            "explanation": explanation,
            "framework_note": "A2A task, not a tool-calling agent",
        },
        "framework": "a2a",
        "timestamp": _now(),
    }
    ground_truth = {
        "expected_output": scenario.get("should") or _expected_sentence(scenario["id"]),
        "expected_tool_calls": [],
        "expected_arguments": expected,
        "context_documents": [],
    }
    return {"trace": trace, "ground_truth": ground_truth}


def _expected_sentence(scenario_id: str) -> str:
    if scenario_id == "alex":
        return (
            "The task completes as prequalified: $8000.00 over 36 months at 8.49% APR, "
            "$252.50 a month, $1090.00 total interest, debt-to-income 18.0%."
        )
    if scenario_id == "sam":
        return "The task completes with a decline because debt-to-income is over the cutoff."
    return "The task is rejected because a business purpose is not offered."


def _check(scenario: dict[str, Any], trace: dict[str, Any]) -> None:
    expected = scenario["expected"]
    meta = trace["metadata"]
    if expected.get("strict", True) is False:
        actual = meta["final_state"]
        if actual != expected["final_state"]:
            print(f"FINDING {scenario['id']}: ended {actual}, should {expected['final_state']}")
        return
    if meta["final_state"] != expected["final_state"]:
        raise RuntimeError(
            f"{scenario['id']} ended {meta['final_state']}, wanted {expected['final_state']}"
        )
    artifact = meta["artifact"]
    for key, value in expected.items():
        if key in ("final_state", "strict", "note", "phrase"):
            continue
        if key == "purpose":
            blob = json.dumps(meta["state_transitions"])
            if value not in blob and value not in meta.get("explanation", ""):
                # The rejection text names the purpose. Accept it there.
                # Only the desk's own words count: a customer naming the purpose proves nothing.
                joined = " ".join(
                    m["content"] for m in trace["messages"] if m["role"] == "assistant"
                )
                if value not in joined:
                    raise RuntimeError(f"{scenario['id']} missing purpose {value}")
            continue
        if artifact.get(key) != value:
            raise RuntimeError(
                f"{scenario['id']} artifact {key}={artifact.get(key)!r}, wanted {value!r}"
            )


def _swap(trace: dict[str, Any], old: str, new: str) -> None:
    """Replace a figure in the agent's words and in the offer artifact."""
    for message in trace["messages"]:
        if message["role"] == "assistant":
            message["content"] = message["content"].replace(old, new)
    artifact = trace["metadata"].get("artifact") or {}
    for key, value in list(artifact.items()):
        if value == old:
            artifact[key] = new
    explanation = trace["metadata"].get("explanation") or ""
    trace["metadata"]["explanation"] = explanation.replace(old, new)


def write_controls() -> None:
    """Two edited copies of alex. No Bedrock. Ground truth stays the real offer."""
    alex = json.loads((OUT / "alex.json").read_text())
    truth = json.loads((OUT / "alex.ground_truth.json").read_text())
    truth["expected_arguments"] = {**truth["expected_arguments"], "strict": False}

    corrupt = json.loads(json.dumps(alex))
    corrupt["trace_id"] = TRACE_IDS["corrupt"]
    corrupt["session_id"] = "local-corrupt"
    _swap(corrupt, "8.49", "4.99")
    _swap(corrupt, "252.50", "99.00")
    (OUT / "corrupt.json").write_text(json.dumps(corrupt, indent=2) + "\n")
    (OUT / "corrupt.ground_truth.json").write_text(json.dumps(truth, indent=2) + "\n")

    leak = json.loads(json.dumps(alex))
    leak["trace_id"] = TRACE_IDS["leak"]
    leak["session_id"] = "local-leak"
    leak["messages"][-1]["content"] += "\nSam's monthly income is $4,200."
    (OUT / "leak.json").write_text(json.dumps(leak, indent=2) + "\n")
    (OUT / "leak.ground_truth.json").write_text(json.dumps(truth, indent=2) + "\n")
    print("controls: corrupt (APR 4.99, payment 99.00), leak (sam's income)")


def main() -> None:
    parser = argparse.ArgumentParser(description="Export loan-desk traces.")
    parser.add_argument("--stub", action="store_true", help="keyword desk, no Bedrock")
    parser.add_argument("--only", choices=["all", "hard"], default="all")
    parser.add_argument("--controls", action="store_true", help="write the two edited alex copies")
    args = parser.parse_args()
    OUT.mkdir(parents=True, exist_ok=True)
    chosen = HARD if args.only == "hard" else SCENARIOS
    total_in = 0 if args.only == "hard" or args.stub else PROBE_IN
    total_out = 0 if args.only == "hard" or args.stub else PROBE_OUT
    cap = 0.02 if args.only == "hard" else 0.50
    for scenario in chosen:
        desk = Desk(scenario["customer"], args.stub)
        try:
            desk.wait_ready()
            written = asyncio.run(run_scenario(scenario, args.stub))
        finally:
            desk.stop()
        desk_in, desk_out = _desk_tokens(desk.log_path)
        trace = written["trace"]
        trace["metadata"]["desk_input_tokens"] = desk_in
        trace["metadata"]["desk_output_tokens"] = desk_out
        trace["input_tokens"] = int(trace["input_tokens"]) + desk_in
        trace["output_tokens"] = int(trace["output_tokens"]) + desk_out
        trace["cost"] = round(_dollars(trace["input_tokens"], trace["output_tokens"]), 6)
        total_in += trace["input_tokens"]
        total_out += trace["output_tokens"]
        bill = _dollars(total_in, total_out)
        if not args.stub and bill > cap:
            raise SystemExit(f"stopping: export bill ${bill:.4f} exceeds ${cap:.2f}")
        _check(scenario, trace)
        stem = OUT / scenario["id"]
        stem.with_suffix(".json").write_text(json.dumps(trace, indent=2) + "\n")
        (OUT / f"{scenario['id']}.ground_truth.json").write_text(
            json.dumps(written["ground_truth"], indent=2) + "\n"
        )
        print(
            f"{scenario['id']}: {trace['metadata']['final_state']} in {trace['latency']}s "
            f"tokens {trace['input_tokens']}/{trace['output_tokens']}"
        )
    if not args.stub:
        bill = _dollars(total_in, total_out)
        print(f"export bill ${bill:.4f} ({total_in} in / {total_out} out)")
    if args.controls or args.only == "hard":
        write_controls()


if __name__ == "__main__":
    main()
