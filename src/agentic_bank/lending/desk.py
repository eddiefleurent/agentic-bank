"""The loan desk's A2A executor: one task is a pre-qualification, two questions, one artifact.

`TaskUpdater` is used by hand so every state change is visible here: submitted, working,
input-required (purpose), working x3, input-required (term), completed with an artifact.
We do not use Strands' `StrandsA2AExecutor`: its tool-interrupt mapping works, but it hides the
lifecycle, keeps interrupt state in process memory and lets the model order the steps.

All task state sits in the metadata of the question the desk last asked (stage, amount,
purpose, options, bad_answers); the owner is not: tasks.py pins it in the task's own metadata.
The task store is therefore the only state: a restarted process, or a fresh Runtime microVM
with the session's storage remounted, resumes the task from it.
Code decides every number (`rules.py`); the model only classifies the purpose and explains.
"""

import asyncio
import os
import uuid
from datetime import UTC, datetime
from typing import Any

from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.events import EventQueue
from a2a.server.tasks import TaskUpdater
from a2a.types import (
    AgentCapabilities,
    AgentCard,
    AgentSkill,
    DataPart,
    InvalidParamsError,
    InvalidRequestError,
    Message,
    OpenIdConnectSecurityScheme,
    Part,
    Role,
    SecurityScheme,
    Task,
    TaskState,
    TextPart,
)
from a2a.utils.errors import ServerError

from agentic_bank.lending.bureau import Bureau, LocalBureau
from agentic_bank.lending.explain import classify_purpose, explain
from agentic_bank.lending.identity import Customer, customer_from_headers
from agentic_bank.lending.rules import (
    REJECTED_PURPOSES,
    Pricing,
    Purpose,
    check_request,
    make_offer,
    price,
)
from agentic_bank.lending.tasks import owner_of

MAX_BAD_ANSWERS = 3
SKILL_ID = "personal_loan_prequal"


def agent_card() -> AgentCard:
    """The card. `url` is advisory: the Runtime wrapper rewrites it from AGENTCORE_RUNTIME_URL."""
    card: dict[str, Any] = {}
    if oidc := os.environ.get("DESK_OIDC_URL"):
        card["security_schemes"] = {
            "cognito": SecurityScheme(root=OpenIdConnectSecurityScheme(open_id_connect_url=oidc))
        }
        card["security"] = [{"cognito": [os.environ.get("DESK_SCOPE", "prequal")]}]
    return AgentCard(
        name="Agentic Bank Underwriting Agent",
        description=(
            "Soft-pull personal loan pre-qualification. Asks for purpose and term; returns an "
            "offer. No hard pull, no commitment."
        ),
        url="http://localhost:9000/",
        version="0.1.0",
        protocol_version="0.3.0",
        preferred_transport="JSONRPC",
        capabilities=AgentCapabilities(streaming=True, push_notifications=False),
        default_input_modes=["text/plain", "application/json"],
        default_output_modes=["text/plain", "application/json"],
        skills=[
            AgentSkill(
                id=SKILL_ID,
                name="Personal loan pre-qualification",
                description=(
                    "Send {amount_cents}. The agent asks for purpose, then term, and returns a "
                    "prequal_offer artifact."
                ),
                tags=["lending", "soft-pull"],
                examples=["Pre-qualify me for $8,000"],
            )
        ],
        **card,
    )


def _data(message: Message | None) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for part in message.parts if message else []:
        if isinstance(part.root, DataPart):
            out.update(part.root.data)
    return out


def _text(message: Message | None) -> str:
    return " ".join(
        part.root.text
        for part in (message.parts if message else [])
        if isinstance(part.root, TextPart)
    ).strip()


def _parts(text: str, data: dict[str, Any] | None = None) -> list[Part]:
    parts = [Part(root=TextPart(text=text))]
    if data is not None:
        parts.append(Part(root=DataPart(data=data)))
    return parts


def _parked_state(task: Task) -> dict[str, Any] | None:
    """The state saved with the last question. When the customer's reply arrives the SDK moves
    the status message into `history`, so the newest agent message that carries state is it."""
    for message in [task.status.message, *reversed(task.history or [])]:
        if (
            message
            and message.role == Role.agent
            and message.metadata
            and "stage" in message.metadata
        ):
            return message.metadata
    return None


def _artifact(data: dict[str, Any], text: str) -> list[Part]:
    return [Part(root=DataPart(data=data)), Part(root=TextPart(text=text))]


class LoanDeskExecutor(AgentExecutor):
    def __init__(self, bureau: Bureau | None = None) -> None:
        self.bureau = bureau or LocalBureau()

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        if context.message is None or context.message.role != Role.user:
            raise ServerError(error=InvalidParamsError(message="messages must have role user"))
        updater = TaskUpdater(event_queue, context.task_id or "", context.context_id or "")
        customer = customer_from_headers()
        task = context.current_task
        if task is None:
            await self._start(context, updater, customer)
            return
        meta = _parked_state(task)
        if not meta or customer is None or owner_of(task) != customer.sub:
            # Not the owner (the store already hides such tasks; this is the second lock).
            raise ServerError(error=InvalidRequestError(message="not your task"))
        if meta["stage"] == "purpose":
            await self._purpose(context, updater, customer, meta)
        else:
            await self._term(context, updater, customer, meta)

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        await TaskUpdater(event_queue, context.task_id or "", context.context_id or "").cancel()

    async def _ask(
        self, updater: TaskUpdater, text: str, stage: str, meta: dict[str, Any], data: dict
    ) -> None:
        state = {**meta, "stage": stage}
        message = updater.new_agent_message(_parts(text, {"awaiting": stage, **data}), state)
        await updater.requires_input(message, final=True)

    async def _start(
        self, context: RequestContext, updater: TaskUpdater, customer: Customer | None
    ) -> None:
        if customer is None:
            await updater.reject(updater.new_agent_message(_parts("Sign in to use this agent.")))
            return
        amount = _data(context.message).get("amount_cents")
        if not isinstance(amount, int):
            reason = "send amount_cents as a data part"
        else:
            reason = check_request(amount, Purpose.other)
        if reason or not isinstance(amount, int):
            await updater.reject(updater.new_agent_message(_parts(f"Cannot start: {reason}.")))
            return
        await updater.submit()
        await updater.start_work(
            updater.new_agent_message(_parts(f"Verified customer {customer.username}"))
        )
        meta = {"amount_cents": amount, "bad_answers": 0}
        await self._ask(updater, "What is the loan for?", "purpose", meta, {})

    async def _work(self, updater: TaskUpdater, text: str) -> None:
        await updater.update_status(TaskState.working, updater.new_agent_message(_parts(text)))

    async def _purpose(
        self, context: RequestContext, updater: TaskUpdater, customer: Customer, meta: dict
    ) -> None:
        purpose = await asyncio.to_thread(classify_purpose, _text(context.message))
        if purpose in REJECTED_PURPOSES:
            await updater.reject(
                updater.new_agent_message(_parts(f"Not offered: purpose {purpose.value}."))
            )
            return
        file = self.bureau.soft_pull(customer.username)
        if file is None:
            await updater.reject(updater.new_agent_message(_parts("No credit file found.")))
            return
        amount = meta["amount_cents"]
        pricing = price(amount, purpose, file.score, file.income_cents, file.monthly_debt_cents)
        band = pricing.band or "below C"
        await self._work(
            updater, f"Soft pull: score band {band} (does not affect your credit score)"
        )
        await self._work(updater, "Debt-to-income checked for 4 terms")
        await self._work(updater, f"Priced {len(pricing.options)} terms")
        meta = {**meta, "purpose": purpose.value}
        if not pricing.options:
            await self._finish_declined(updater, pricing)
            return
        options = [o.choice() for o in pricing.options]
        terms = ", ".join(str(o["term_months"]) for o in options)
        await self._ask(
            updater,
            f"Which term do you want: {terms} months?",
            "term",
            {**meta, "options": options},
            {"options": options},
        )

    async def _term(
        self, context: RequestContext, updater: TaskUpdater, customer: Customer, meta: dict
    ) -> None:
        options = meta["options"]
        allowed = [o["term_months"] for o in options]
        asked = _data(context.message).get("term_months")
        term = asked if isinstance(asked, int) else -1
        if term not in allowed:
            bad = meta["bad_answers"] + 1
            if bad >= MAX_BAD_ANSWERS:
                await updater.failed(
                    updater.new_agent_message(_parts("Too many invalid answers. Start again."))
                )
                return
            await self._ask(
                updater,
                f"Choose one of {', '.join(map(str, allowed))}.",
                "term",
                {**meta, "bad_answers": bad},
                {"options": options},
            )
            return
        # The offer is rebuilt from code and the bureau, not from what the client sent back.
        file = self.bureau.soft_pull(customer.username)
        assert file is not None
        pricing = price(
            meta["amount_cents"],
            Purpose(meta["purpose"]),
            file.score,
            file.income_cents,
            file.monthly_debt_cents,
        )
        option = next(o for o in pricing.options if o.term_months == term)
        offer = make_offer(
            option,
            meta["amount_cents"],
            f"pq_{customer.username}_{uuid.uuid4().hex[:8]}",
            datetime.now(UTC),
        )
        text = await asyncio.to_thread(explain, offer)
        await updater.add_artifact(_artifact(offer, text), name="prequal_offer")
        await updater.complete()

    async def _finish_declined(self, updater: TaskUpdater, pricing: Pricing) -> None:
        decision = {"decision": "declined", "reason": pricing.reason}
        text = (
            "We cannot pre-qualify you on this credit profile."
            if pricing.reason == "score"
            else "No term keeps your debt-to-income inside our limit for this amount."
        )
        await updater.add_artifact(_artifact(decision, text), name="prequal_offer")
        await updater.complete()
