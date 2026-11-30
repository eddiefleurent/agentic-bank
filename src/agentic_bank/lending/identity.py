"""Who is the customer: the token's subject, never anything in the message.

On AgentCore Runtime the JWT authorizer has already verified the bearer token before this code
runs, and `request_header_allowlist` passes the Authorization header through. So the payload is
decoded here without checking the signature again. No header means no customer, and the task is
rejected rather than guessed at. `DESK_MODE=local` (a laptop run) takes the name from
`DESK_LOCAL_CUSTOMER` instead.
"""

import base64
import json
import os
from dataclasses import dataclass

from bedrock_agentcore.runtime import BedrockAgentCoreContext


@dataclass(frozen=True)
class Customer:
    sub: str
    username: str


def _payload(bearer: str) -> dict:
    token = bearer.removeprefix("Bearer ").strip()
    body = token.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))


def customer_from_headers() -> Customer | None:
    if os.environ.get("DESK_MODE") == "local":
        name = os.environ.get("DESK_LOCAL_CUSTOMER")
        return Customer(sub=f"local-{name}", username=name) if name else None
    headers = BedrockAgentCoreContext.get_request_headers() or {}
    bearer = headers.get("Authorization")
    if not bearer:
        return None
    try:
        claims = _payload(bearer)
        return Customer(sub=str(claims["sub"]), username=str(claims["username"]))
    except IndexError, KeyError, ValueError:
        return None
