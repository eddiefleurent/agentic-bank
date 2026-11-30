"""The customer's shopping agent: a LangGraph graph that talks to the bank's A2A loan desk.

    discover -> start -> route --input-required (purpose)--> answer_purpose -> route
                                --input-required (term)-----> choose_term -> route
                                --completed/rejected/failed--> report

A2A's `input-required` and LangGraph's `interrupt()` are the same idea on two sides of the wire:
the desk parks the task and asks; here the term question parks the graph until a human answers
(or `--auto` answers for them). The desk knows nothing about LangGraph and this graph knows
nothing about Strands: the Agent Card and the wire format are the whole contract.
"""

import asyncio
import os
import uuid
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, TypedDict

import httpx
from a2a.client import (
    A2ACardResolver,
    A2AClientHTTPError,
    Client,
    ClientConfig,
    ClientFactory,
)
from a2a.client.errors import A2AClientJSONRPCError
from a2a.types import (
    DataPart,
    Message,
    Part,
    Role,
    Task,
    TaskIdParams,
    TaskState,
    TaskStatusUpdateEvent,
    TextPart,
)
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

MODEL_ID = "openai.gpt-oss-120b-1:0"
REGION = "us-east-1"
# What the customer told their agent: it answers the desk's questions from this, nothing else.
PURPOSE = "I want to pay off two credit cards."
DEFAULT_CEILING = Decimal("260.00")  # monthly payment the customer can live with
IN_PROGRESS = -32054  # "Session operation in progress": the A2A-on-AgentCore contract says retry


class State(TypedDict, total=False):
    url: str
    amount_cents: int
    task_id: str
    context_id: str
    state: str
    awaiting: str
    options: list[dict[str, Any]]
    offer: dict[str, Any]
    summary: str


def _data(message: Message | None) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for part in message.parts if message else []:
        if isinstance(part.root, DataPart):
            out.update(part.root.data)
    return out


def _text(message: Message | None) -> str:
    return " ".join(
        p.root.text for p in (message.parts if message else []) if isinstance(p.root, TextPart)
    )


def _busy(error: Exception) -> bool:
    # Only "session operation in progress" is transient; other 409s are permanent.
    if isinstance(error, A2AClientHTTPError):
        return error.status_code == 409 and "in progress" in str(error).lower()
    return isinstance(error, A2AClientJSONRPCError) and error.error.code == IN_PROGRESS


def new_session_id() -> str:
    """44 characters, the same for the whole task: AgentCore routes a session to one microVM."""
    return "prequal-" + str(uuid.uuid4())


@dataclass
class Shopper:
    """One customer's agent run: holds the HTTP client; the graph state stays serialisable."""

    http: httpx.AsyncClient
    auto: bool = False
    ceiling: Decimal = DEFAULT_CEILING
    client: Client | None = None

    def build(self) -> Any:
        graph = StateGraph(State)  # ty: ignore[invalid-argument-type]  # total=False TypedDict
        graph.add_node("discover", self.discover)
        graph.add_node("start", self.start)
        graph.add_node("route", lambda state: {})
        graph.add_node("answer_purpose", self.answer_purpose)
        graph.add_node("choose_term", self.choose_term)
        graph.add_node("report", self.report)
        graph.add_edge(START, "discover")
        graph.add_edge("discover", "start")
        graph.add_edge("start", "route")
        graph.add_conditional_edges("route", self.next_step)
        graph.add_edge("answer_purpose", "route")
        graph.add_edge("choose_term", "route")
        graph.add_edge("report", END)
        return graph.compile(checkpointer=InMemorySaver())

    @staticmethod
    def next_step(state: State) -> str:
        if state["state"] == TaskState.input_required.value:
            return "answer_purpose" if state["awaiting"] == "purpose" else "choose_term"
        return "report"

    async def discover(self, state: State) -> State:
        url = state["url"]
        card = await A2ACardResolver(self.http, url).get_agent_card()
        # Behind a proxy (AgentCore) the card's own url is advisory: talk where we fetched it.
        card.url = url
        self.client = ClientFactory(ClientConfig(streaming=True, httpx_client=self.http)).create(
            card
        )
        skill = card.skills[0].id if card.skills else "?"
        print(f"card: {card.name}, skill {skill}, streaming={card.capabilities.streaming}")
        return {}

    async def _send(self, state: State, parts: list[Part]) -> State:
        """Send one message (streaming) and print every status update as it arrives."""
        assert self.client is not None
        message = Message(
            role=Role.user,
            message_id=str(uuid.uuid4()),
            parts=parts,
            task_id=state.get("task_id"),
            context_id=state.get("context_id"),
        )
        last = await self._stream_with_retry(message)
        if last is None:
            raise RuntimeError("the desk sent no task")
        meta = _data(last.status.message)
        offer = next(
            (
                _data(Message(role=Role.agent, message_id="x", parts=a.parts))
                for a in last.artifacts or []
            ),
            {},
        )
        text = next(
            (
                _text(Message(role=Role.agent, message_id="x", parts=a.parts))
                for a in last.artifacts or []
            ),
            "",
        )
        return {
            "task_id": last.id,
            "context_id": last.context_id,
            "state": last.status.state.value,
            "awaiting": meta.get("awaiting", ""),
            "options": meta.get("options", []),
            "offer": offer,
            "summary": text,
        }

    async def _stream_with_retry(self, message: Message) -> Task | None:
        """Send and print updates. A session-operation conflict (HTTP 409 or -32054) is retried."""
        assert self.client is not None
        for attempt in range(5):
            last: Task | None = None
            try:
                async for event in self.client.send_message(message):
                    if isinstance(event, Message):
                        print(f"message: {_text(event)}")
                        continue
                    last, update = event
                    if isinstance(update, TaskStatusUpdateEvent):
                        print(f"  {update.status.state.value}: {_text(update.status.message)}")
                return last
            except (A2AClientHTTPError, A2AClientJSONRPCError) as error:
                if not _busy(error) or attempt == 4:
                    raise
                await asyncio.sleep(2**attempt)
        return None

    async def start(self, state: State) -> State:
        parts = [
            Part(root=TextPart(text=f"Pre-qualify me for ${state['amount_cents'] // 100:,}")),
            Part(root=DataPart(data={"amount_cents": state["amount_cents"]})),
        ]
        return await self._send(state, parts)

    async def answer_purpose(self, state: State) -> State:
        if os.environ.get("SHOPPER_MODEL", "bedrock") == "stub":
            answer = PURPOSE
        else:
            from langchain_aws import ChatBedrockConverse

            model = ChatBedrockConverse(model=MODEL_ID, region_name=REGION, max_tokens=200)
            reply = await model.ainvoke(
                f"You are a customer's shopping agent. Brief: {PURPOSE} I want the cheapest loan "
                f"with a payment under ${self.ceiling} a month.\n"
                "The bank's agent asks: What is the loan for? Answer in one short sentence, "
                "using only the brief."
            )
            answer = reply.text.strip()
        print(f"  shopper answers: {answer}")
        return await self._send(state, [Part(root=TextPart(text=answer))])

    async def choose_term(self, state: State) -> State:
        options = state["options"]
        if self.auto:
            fits = [o for o in options if Decimal(o["monthly"]) <= self.ceiling]
            if not fits:
                # Never pick a payment over the customer's ceiling: hang up and say so.
                print(f"  no term fits under ${self.ceiling} a month")
                if self.client is not None:
                    await self.client.cancel_task(TaskIdParams(id=state["task_id"]))
                return {"state": "no_fit"}
            term = min(o["term_months"] for o in fits)  # shortest term that fits = least interest
            print(f"  shopper picks {term} months (auto)")
        else:
            term = int(interrupt({"question": "Which term?", "options": options}))
        return await self._send(state, [Part(root=DataPart(data={"term_months": term}))])

    async def report(self, state: State) -> State:
        print(f"final state: {state['state']}")
        if state["state"] == "no_fit":
            print("no term fits the monthly budget: try a smaller --amount or a higher --ceiling")
        if state["offer"]:
            print(f"offer: {state['offer']}")
            print(f"desk says: {state['summary']}")
        return {}


async def run(
    url: str,
    token: str | None,
    auto: bool,
    amount_cents: int,
    ask: Any = input,
    ceiling: Decimal = DEFAULT_CEILING,
) -> State:
    """Run one pre-qualification; `ask(prompt)` answers the term question when not `auto`."""
    headers = {"X-Amzn-Bedrock-AgentCore-Runtime-Session-Id": new_session_id()}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    session_id = headers["X-Amzn-Bedrock-AgentCore-Runtime-Session-Id"]
    async with httpx.AsyncClient(headers=headers, timeout=httpx.Timeout(120.0)) as http:
        graph = Shopper(http, auto, ceiling).build()
        config: Any = {"configurable": {"thread_id": session_id}}
        step: Any = {"url": url, "amount_cents": amount_cents}
        while True:
            result = await graph.ainvoke(step, config)
            if not (pending := result.get("__interrupt__")):
                return result
            options = pending[0].value["options"]
            shown = ", ".join(f"{o['term_months']}mo ${o['monthly']}" for o in options)
            step = Command(resume=ask(f"Choose a term ({shown}): "))
