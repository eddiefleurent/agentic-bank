"""A task is visible only to the customer who made it; the owner cannot be rewritten by a client."""

import asyncio

import pytest
from a2a.server.tasks import InMemoryTaskStore
from a2a.types import Task, TaskState, TaskStatus

from agentic_bank.lending.tasks import OwnedTaskStore, owner_of


def task(**fields) -> Task:
    return Task(id="t-1", context_id="c-1", status=TaskStatus(state=TaskState.submitted), **fields)


def as_customer(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    monkeypatch.setenv("DESK_MODE", "local")
    monkeypatch.setenv("DESK_LOCAL_CUSTOMER", name)


def test_only_the_owner_sees_the_task(monkeypatch: pytest.MonkeyPatch) -> None:
    store = OwnedTaskStore(InMemoryTaskStore())
    as_customer(monkeypatch, "alex")
    asyncio.run(store.save(task()))
    assert asyncio.run(store.get("t-1")) is not None
    as_customer(monkeypatch, "sam")
    assert asyncio.run(store.get("t-1")) is None


def test_owner_is_pinned_against_client_supplied_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
    store = OwnedTaskStore(InMemoryTaskStore())
    as_customer(monkeypatch, "alex")
    asyncio.run(store.save(task()))
    forged = task(metadata={"owner_sub": "local-sam"})
    asyncio.run(store.save(forged))
    saved = asyncio.run(store.get("t-1"))
    assert saved is not None and owner_of(saved) == "local-alex"


def test_no_caller_sees_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    store = OwnedTaskStore(InMemoryTaskStore())
    as_customer(monkeypatch, "alex")
    asyncio.run(store.save(task()))
    monkeypatch.delenv("DESK_LOCAL_CUSTOMER")
    assert asyncio.run(store.get("t-1")) is None
