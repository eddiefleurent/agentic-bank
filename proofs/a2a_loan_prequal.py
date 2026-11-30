"""Proof: the loan desk is an A2A agent that checks the token before any code runs, keeps a paused
task across a Runtime session restart, and never lets another customer resume it.

    uv run python proofs/a2a_loan_prequal.py [--no-recycle]

WRITTEN, NOT RUN. Needs the Runtime deployed (`loan_desk_enabled = true`, docs/a2a.md), AWS
credentials able to read SSM and Cognito (and `bedrock-agentcore:StopRuntimeSession` for the
recycle step), and the credential files for alex and sam (scripts/setup_customer.py). Takes about
ten minutes: four sign-ins each wait for a fresh TOTP window, and when SigV4 is refused on an
OAuth Runtime the recycle step waits 150 s for the idle timeout instead.

Numbers are checked against `lending/rules.py` run locally. Tokens, ARNs and payloads are never
printed: only PASS/FAIL lines.
"""

import argparse
import asyncio
import json
import os
import sys
import time
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import quote

import boto3
import httpx
from _common import REGION, Stack, check, run
from botocore.exceptions import ClientError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agentic_bank.lending.bureau import LocalBureau  # noqa: E402
from agentic_bank.lending.rules import Purpose, price  # noqa: E402
from shopper.graph import run as shop  # noqa: E402

RUNTIME_ARN_PARAM = "/agentic-bank/loan-desk-runtime-arn"
SESSION_HEADER = "X-Amzn-Bedrock-AgentCore-Runtime-Session-Id"
IN_PROGRESS = -32054  # "Session operation in progress": the contract says clients must retry
AMOUNT_CENTS = 800_000


def new_session() -> str:
    return "prequal-" + str(uuid.uuid4())  # 44 characters, the same for the whole task


def headers(token: str | None, session: str | None = None) -> dict[str, str]:
    out = {"Accept": "application/json, text/event-stream"}
    if token:
        out["Authorization"] = f"Bearer {token}"
    if session:
        out[SESSION_HEADER] = session
    return out


def rpc(
    url: str,
    token: str,
    session: str,
    params: dict[str, Any],
    method: str = "message/stream",
) -> tuple[int, list[dict[str, Any]]]:
    """POST one JSON-RPC call; return (HTTP status, the `result` or `error` of each event).

    The reply is SSE for message/stream and plain JSON otherwise, and the body is parsed on any
    status (a 409 session conflict carries a JSON error). A conflict is retried with backoff.
    """
    body = {"jsonrpc": "2.0", "id": str(uuid.uuid4()), "method": method, "params": params}
    status, events = 0, []
    for attempt in range(6):
        events = []
        with httpx.stream(
            "POST", url, json=body, headers=headers(token, session), timeout=120
        ) as response:
            status = response.status_code
            if "text/event-stream" in response.headers.get("content-type", ""):
                raw = [ln[5:].strip() for ln in response.iter_lines() if ln.startswith("data:")]
            else:
                raw = [response.read().decode()]
        for item in raw:
            try:
                message = json.loads(item)
            except ValueError:
                continue
            events.append(message.get("result") or {"error": message.get("error")})
        # Retry only the documented transient conflict; any other 409 is a real answer.
        busy = any(error_code(e) == IN_PROGRESS for e in events)
        if not busy:
            return status, events
        time.sleep(2**attempt)
    return status, events


def error_code(event: dict[str, Any]) -> int | None:
    error = event.get("error")
    return error.get("code") if isinstance(error, dict) else None


def denied(status: int, events: list[dict[str, Any]]) -> bool:
    """An explicit refusal: HTTP 401/403/404, or JSON-RPC invalid-request / task-not-found."""
    return status in (401, 403, 404) or any(error_code(e) in (-32600, -32001) for e in events)


def message(parts: list[dict[str, Any]], task: dict[str, str] | None = None) -> dict[str, Any]:
    msg: dict[str, Any] = {"role": "user", "messageId": str(uuid.uuid4()), "parts": parts}
    if task:
        msg.update(taskId=task["task_id"], contextId=task["context_id"])
    return {"message": msg}


def text(value: str) -> dict[str, Any]:
    return {"kind": "text", "text": value}


def data(value: dict[str, Any]) -> dict[str, Any]:
    return {"kind": "data", "data": value}


def states(events: list[dict[str, Any]]) -> list[str]:
    return [e["status"]["state"] for e in events if "status" in e]


def question(events: list[dict[str, Any]]) -> dict[str, Any]:
    """Metadata and data of the last status message: what the desk is waiting for."""
    status = next((e["status"] for e in reversed(events) if "status" in e), {})
    msg = status.get("message") or {}
    out: dict[str, Any] = dict(msg.get("metadata") or {})
    for part in msg.get("parts", []):
        if part.get("kind") == "data":
            out.update(part["data"])
    return out


def ids(events: list[dict[str, Any]]) -> dict[str, str]:
    first = next(e for e in events if "contextId" in e)
    return {"task_id": first.get("taskId") or first["id"], "context_id": first["contextId"]}


def offer(events: list[dict[str, Any]]) -> dict[str, Any]:
    for event in events:
        for part in event.get("artifact", {}).get("parts", []):
            if part.get("kind") == "data":
                return part["data"]
    return {}


def expected_options(user: str) -> list[dict[str, Any]]:
    file = LocalBureau().soft_pull(user)
    assert file is not None
    pricing = price(
        AMOUNT_CENTS,
        Purpose.debt_consolidation,
        file.score,
        file.income_cents,
        file.monthly_debt_cents,
    )
    return [o.choice() for o in pricing.options]


def stop_session(arn: str, session: str, recycle_wait: int) -> None:
    """End the session so the next call gets a fresh microVM (or wait out the idle timeout)."""
    client = boto3.client("bedrock-agentcore", region_name=REGION)
    try:
        client.stop_runtime_session(runtimeSessionId=session, agentRuntimeArn=arn)
    except ClientError:  # SigV4 may be refused on an OAuth Runtime
        time.sleep(recycle_wait)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--recycle", action=argparse.BooleanOptionalAction, default=True)
    args = parser.parse_args()

    stack = Stack()
    arn = boto3.client("ssm", region_name=REGION).get_parameter(Name=RUNTIME_ARN_PARAM)[
        "Parameter"
    ]["Value"]
    host = f"https://bedrock-agentcore.{REGION}.amazonaws.com"
    url = f"{host}/runtimes/{quote(arn, safe='')}/invocations/"
    card_url = url + ".well-known/agent-card.json"

    # 1-2: refused before any code runs.
    reply = httpx.get(card_url, timeout=30)
    check(
        "no token: card GET is 401 with WWW-Authenticate resource_metadata",
        reply.status_code == 401
        and "resource_metadata" in reply.headers.get("www-authenticate", ""),
    )
    proof_token = stack.token_without_scope("alex")
    reply = httpx.get(card_url, headers=headers(proof_token), timeout=30)
    check("alex token from the proof client: 403", reply.status_code == 403)
    read_only = stack.token_with_scope("alex", ("read",))
    reply = httpx.get(card_url, headers=headers(read_only), timeout=30)
    check("alex agent token with only read: 403", reply.status_code == 403)

    # 3: the card.
    alex = stack.token_with_scope("alex", ("prequal",))
    reply = httpx.get(card_url, headers=headers(alex), timeout=30)
    card = reply.json() if reply.status_code == 200 else {}
    check(
        "alex with prequal: card loads, skill personal_loan_prequal, streaming true",
        reply.status_code == 200
        and [s["id"] for s in card.get("skills", [])] == ["personal_loan_prequal"]
        and card.get("capabilities", {}).get("streaming") is True,
    )

    # 4: two input-required turns, each preceded by streamed progress.
    session = new_session()
    _, events = rpc(
        url,
        alex,
        session,
        message([text("Pre-qualify me for $8,000"), data({"amount_cents": AMOUNT_CENTS})]),
    )
    task = ids(events) if events else {}
    seen = states(events)
    check(
        "turn 1: working, then input-required asking for the purpose",
        "working" in seen
        and seen[-1] == "input-required"
        and question(events).get("awaiting") == "purpose",
    )
    _, events = rpc(url, alex, session, message([text("Paying off two credit cards")], task))
    seen = states(events)
    asked = question(events)
    check(
        "turn 2: working updates, then input-required for the term",
        seen.count("working") >= 1
        and seen[-1] == "input-required"
        and asked.get("awaiting") == "term",
    )
    check(
        "the options equal rules.py run locally", asked.get("options") == expected_options("alex")
    )

    # 5: a term that is not offered keeps the task parked.
    _, events = rpc(url, alex, session, message([data({"term_months": 72})], task))
    asked = question(events)
    check(
        "bad term 72: still input-required, bad_answers is 1",
        states(events)[-1:] == ["input-required"] and asked.get("bad_answers") == 1,
    )

    # 6: another customer cannot resume it.
    sam = stack.token_with_scope("sam", ("prequal",))
    status, events = rpc(url, sam, session, message([data({"term_months": 36})], task))
    check(
        "sam resumes alex's task (message/stream): explicit denial, no artifact",
        denied(status, events) and not offer(events) and "completed" not in states(events),
    )
    status, events = rpc(url, sam, session, {"id": task["task_id"]}, "tasks/get")
    check(
        "sam reads alex's task (tasks/get): explicit denial, nothing returned",
        denied(status, events) and not any("status" in e for e in events),
    )

    # 7: the session restarts; the task comes back from session storage.
    if args.recycle:
        stop_session(arn, session, 150)
    _, events = rpc(url, alex, session, message([data({"term_months": 36})], task))
    final = offer(events)
    thirty_six = next(o for o in expected_options("alex") if o["term_months"] == 36)
    check(
        "after a session restart, term 36 completes with the offer from rules.py",
        states(events)[-1:] == ["completed"]
        and final.get("monthly") == thirty_six["monthly"] == "252.50"
        and final.get("apr") == thirty_six["apr"]
        and final.get("total_interest") == "1090.00",
    )

    # 8: sam's own task is a DTI decline, which is an answer, not an error.
    sam_session = new_session()
    _, events = rpc(
        url,
        sam,
        sam_session,
        message([text("Pre-qualify me for $8,000"), data({"amount_cents": AMOUNT_CENTS})]),
    )
    sam_task = ids(events) if events else {}
    _, events = rpc(url, sam, sam_session, message([text("Consolidating credit cards")], sam_task))
    declined = offer(events)
    check(
        "sam's own task: completed, declined, reason dti",
        states(events)[-1:] == ["completed"]
        and declined == {"decision": "declined", "reason": "dti"},
    )

    # 9: the LangGraph shopper, in this process, against the Runtime.
    os.environ.setdefault("SHOPPER_MODEL", "stub")
    result = asyncio.run(shop(url, alex, True, AMOUNT_CENTS))
    check(
        "the LangGraph shopper (--auto, stub model) ends completed",
        result.get("state") == "completed",
    )


if __name__ == "__main__":
    run(main)
