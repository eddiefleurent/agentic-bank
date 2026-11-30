"""CLI: python -m shopper --url URL [--token-file F] [--auto] [--amount 8000] [--ceiling 260]"""

import argparse
import asyncio
from decimal import Decimal
from pathlib import Path

from shopper.graph import DEFAULT_CEILING, run


def main() -> None:
    parser = argparse.ArgumentParser(description="The customer's agent asks the bank's loan desk.")
    parser.add_argument("--url", required=True, help="the desk, or the AgentCore Runtime URL")
    parser.add_argument("--token-file", type=Path, help="file holding the customer's access token")
    parser.add_argument("--auto", action="store_true", help="pick the term without asking")
    parser.add_argument("--amount", type=int, default=8000, help="dollars")
    parser.add_argument(
        "--ceiling", type=Decimal, default=DEFAULT_CEILING, help="monthly payment limit, dollars"
    )
    args = parser.parse_args()
    token = args.token_file.read_text().strip() if args.token_file else None
    asyncio.run(run(args.url, token, args.auto, args.amount * 100, ask=_ask, ceiling=args.ceiling))


def _ask(prompt: str) -> int:
    while True:  # "36 months" or a typo asks again; the bank's task stays parked meanwhile
        digits = "".join(c for c in input(prompt) if c.isdigit())
        if digits:
            return int(digits)
        print("Please type the number of months, e.g. 36.")


if __name__ == "__main__":
    main()
