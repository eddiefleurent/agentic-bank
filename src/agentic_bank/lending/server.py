"""Entrypoint: serve the loan desk over A2A on port 9000 (the AgentCore Runtime A2A contract).

    DESK_MODE=local DESK_LOCAL_CUSTOMER=alex DESK_MODEL=stub \\
        uv run python -m agentic_bank.lending.server

The task store is SQLite (`TASK_DB`, default build/tasks.db), opened on first use (see tasks.py).
On AgentCore Runtime that path is on session storage (/mnt/session), which is remounted when the
same session id comes back.
"""

import os

from bedrock_agentcore.runtime import serve_a2a

from agentic_bank.lending.desk import LoanDeskExecutor, agent_card
from agentic_bank.lending.tasks import OwnedTaskStore


def main() -> None:
    # In the Runtime the proxy reaches us from outside the process: bind all interfaces, port 9000.
    runtime = os.environ.get("DESK_MODE") != "local"
    serve_a2a(
        LoanDeskExecutor(),
        agent_card(),
        task_store=OwnedTaskStore(),
        **({"host": "0.0.0.0", "port": 9000} if runtime else {}),
    )


if __name__ == "__main__":
    main()
