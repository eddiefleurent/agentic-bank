"""Mock credit bureau: the soft pull on a customer.

`Bureau` is the seam. A real bureau is an HTTPS client (consent, mTLS, timeouts) behind the same
`soft_pull`; callers do not change. Here it reads `bureau.json`, keyed by Cognito username.
"""

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol


@dataclass(frozen=True)
class CreditFile:
    score: int
    income_cents: int
    monthly_debt_cents: int


class Bureau(Protocol):
    def soft_pull(self, username: str) -> CreditFile | None: ...


class LocalBureau:
    def __init__(self) -> None:
        self._files = json.loads(Path(__file__).with_name("bureau.json").read_text())

    def soft_pull(self, username: str) -> CreditFile | None:
        raw = self._files.get(username)
        return CreditFile(**raw) if raw else None
