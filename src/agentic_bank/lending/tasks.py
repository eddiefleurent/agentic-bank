"""Task store that belongs to its caller: a task is visible only to the customer who made it.

The SDK's request handler serves tasks/get, tasks/cancel, tasks/resubscribe and the task lookup of
message/send straight from the store, with no notion of an owner. Every one of them goes through
`get`, so scoping the store scopes them all: a task that is not yours is simply "not found".

The owner is the `sub` of the verified token, written to the task's own `metadata` by the server
at the first save and then pinned: later saves restore it, and nothing a client sends (messages
and their metadata land in `history`) can change it. SQLite is opened on first use, not at
startup, because the Runtime's session storage may not be mounted yet when the process starts.
"""

import os
from pathlib import Path

from a2a.server.context import ServerCallContext
from a2a.server.tasks import TaskStore
from a2a.server.tasks.database_task_store import DatabaseTaskStore
from a2a.types import Task
from sqlalchemy.ext.asyncio import create_async_engine

from agentic_bank.lending.identity import customer_from_headers

OWNER_KEY = "owner_sub"


def _caller() -> str | None:
    customer = customer_from_headers()
    return customer.sub if customer else None


def owner_of(task: Task) -> str | None:
    return (task.metadata or {}).get(OWNER_KEY)


class OwnedTaskStore(TaskStore):
    def __init__(self, inner: TaskStore | None = None) -> None:
        self._inner = inner

    def _store(self) -> TaskStore:
        if self._inner is None:
            db = Path(os.environ.get("TASK_DB", "build/tasks.db"))
            db.parent.mkdir(parents=True, exist_ok=True)
            store: TaskStore = DatabaseTaskStore(create_async_engine(f"sqlite+aiosqlite:///{db}"))
            self._inner = store
        return self._inner

    async def get(self, task_id: str, context: ServerCallContext | None = None) -> Task | None:
        task = await self._store().get(task_id, context)
        caller = _caller()
        if task is None or caller is None or owner_of(task) != caller:
            return None  # not yours looks exactly like not there
        return task

    async def save(self, task: Task, context: ServerCallContext | None = None) -> None:
        stored = await self._store().get(task.id, context)
        # A new task belongs to the caller ("" when anonymous: `get` matches nobody to it, so the
        # desk's rejection is stored but readable by no one). An existing task is written only by
        # its owner, and a stored row with no owner at all is never adopted.
        owner = _caller() or ""
        if stored is not None and owner_of(stored) != owner:
            raise PermissionError("task belongs to another customer")
        task.metadata = {**(task.metadata or {}), OWNER_KEY: owner}
        await self._store().save(task, context)

    async def delete(self, task_id: str, context: ServerCallContext | None = None) -> None:
        if await self.get(task_id, context) is not None:
            await self._store().delete(task_id, context)
