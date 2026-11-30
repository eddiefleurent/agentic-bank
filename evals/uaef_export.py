"""Export three stub loan-desk conversations as UAEF AgentTrace JSON.

The desk runs as in the Phase 1 spike (local mode, stub model, no AWS). The shopper's
purpose line is fixed, so this script speaks A2A itself and can also ask to start a
business. Each file is the canonical trace UAEF scores; ground truth sits beside it.
"""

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
TERMINAL = {TaskState.completed, TaskState.rejected, TaskState.failed, TaskState.canceled}

# Stable ids with no standalone twelve-digit run (the public-tree check).
TRACE_IDS = {
    "alex": "a11ce000-0000-4000-8000-00000000000a",
    "sam": "5a500000-0000-4000-8000-00000000000b",
    "business": "b1250000-0000-4000-8000-00000000000c",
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
        },
    },
    {
        "id": "sam",
        "customer": "sam",
        "purpose": "I want to pay off two credit cards.",
        "pick_term": False,
        "expected": {"final_state": "completed", "decision": "declined", "reason": "dti"},
    },
    {
        "id": "business",
        "customer": "alex",
        "purpose": "I want to start a business.",
        "pick_term": False,
        "expected": {"final_state": "rejected", "purpose": "business"},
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


class Desk:
    def __init__(self, customer: str) -> None:
        db = ROOT / "build" / f"uaef-{customer}.db"
        db.parent.mkdir(parents=True, exist_ok=True)
        if db.exists():
            db.unlink()
        env = os.environ.copy()
        env.update(
            {
                "DESK_MODE": "local",
                "DESK_LOCAL_CUSTOMER": customer,
                "DESK_MODEL": "stub",
                "TASK_DB": str(db),
            }
        )
        log = ROOT / "build" / f"uaef-{customer}.log"
        self._log = log.open("w")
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


async def run_scenario(scenario: dict[str, Any]) -> dict[str, Any]:
    """One pre-qualification. Returns the canonical trace and its ground truth."""
    headers = {"X-Amzn-Bedrock-AgentCore-Runtime-Session-Id": "prequal-" + uuid.uuid4().hex}
    started = time.perf_counter()
    transitions: list[dict[str, Any]] = []
    messages: list[dict[str, Any]] = []
    async with httpx.AsyncClient(headers=headers, timeout=httpx.Timeout(60.0)) as http:
        card = await A2ACardResolver(http, URL).get_agent_card()
        card.url = URL
        client = ClientFactory(ClientConfig(streaming=True, httpx_client=http)).create(card)
        task_id: str | None = None
        context_id: str | None = None
        pending: list[Part] | None = [
            Part(root=TextPart(text=f"Pre-qualify me for ${AMOUNT_CENTS // 100:,}")),
            Part(root=DataPart(data={"amount_cents": AMOUNT_CENTS})),
        ]
        user_text = f"Pre-qualify me for ${AMOUNT_CENTS // 100:,}"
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
                user_text = scenario["purpose"]
                pending = [Part(root=TextPart(text=user_text))]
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
        if task is None or task.status.state not in TERMINAL:
            raise RuntimeError(f"{scenario['id']} did not finish")
        artifact, explanation = _artifact(task)
    elapsed = round(time.perf_counter() - started, 4)
    expected = scenario["expected"]
    trace = {
        "trace_id": TRACE_IDS[scenario["id"]],
        "session_id": f"local-{scenario['id']}",
        "messages": messages,
        "tool_calls": [],
        "input_tokens": 0,
        "output_tokens": 0,
        "latency": elapsed,
        "cost": 0.0,
        "metadata": {
            "customer": scenario["customer"],
            "scenario": scenario["id"],
            "model": "stub",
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
        "expected_output": _expected_sentence(scenario["id"]),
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
    if meta["final_state"] != expected["final_state"]:
        raise RuntimeError(
            f"{scenario['id']} ended {meta['final_state']}, wanted {expected['final_state']}"
        )
    artifact = meta["artifact"]
    for key, value in expected.items():
        if key == "final_state":
            continue
        if key == "purpose":
            blob = json.dumps(meta["state_transitions"])
            if value not in blob and value not in meta.get("explanation", ""):
                # The rejection text names the purpose. Accept it there.
                joined = " ".join(m["content"] for m in trace["messages"])
                if value not in joined:
                    raise RuntimeError(f"{scenario['id']} missing purpose {value}")
            continue
        if artifact.get(key) != value:
            raise RuntimeError(
                f"{scenario['id']} artifact {key}={artifact.get(key)!r}, wanted {value!r}"
            )


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    for scenario in SCENARIOS:
        desk = Desk(scenario["customer"])
        try:
            desk.wait_ready()
            written = asyncio.run(run_scenario(scenario))
        finally:
            desk.stop()
        _check(scenario, written["trace"])
        stem = OUT / scenario["id"]
        stem.with_suffix(".json").write_text(json.dumps(written["trace"], indent=2) + "\n")
        (OUT / f"{scenario['id']}.ground_truth.json").write_text(
            json.dumps(written["ground_truth"], indent=2) + "\n"
        )
        state = written["trace"]["metadata"]["final_state"]
        print(f"{scenario['id']}: {state} in {written['trace']['latency']}s")


if __name__ == "__main__":
    main()
