#!/usr/bin/env python3
"""Print the principal of one of the Dex fixture's static users, read from its values file.

A principal is `<idp id>~<user id>`. The install needs `auth.bootstrapAdmin` on its command line, before Dex runs and can
mint a token to read it from.

Usage:  uv run python scripts/dex_principal.py alice@example.com
"""

import argparse
from pathlib import Path

import yaml


FIXTURE_VALUES = Path(__file__).resolve().parents[1] / "deploy" / "fixtures" / "dex" / "chart" / "values.yaml"

#: The idp id the chart gives the development Dex's password database (`lance.oidcConnectors`).
DEV_IDP = "dex"


def fixture_user_id(email: str, values: Path = FIXTURE_VALUES) -> str:
    """The `userID` the fixture declares for `email`. Raises `LookupError` when it declares none."""
    users = yaml.safe_load(values.read_text(encoding="utf-8"))["users"]
    for user in users:
        if user["email"] == email:
            return str(user["userID"])
    raise LookupError(f"the Dex fixture ({values}) declares no user {email!r}")


def main() -> int:
    parser = argparse.ArgumentParser(description="The principal one of the Dex fixture's static users is.")
    parser.add_argument("email", help="the user's email, as deploy/fixtures/dex/chart/values.yaml lists it")
    args = parser.parse_args()
    print(f"{DEV_IDP}~{fixture_user_id(args.email)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
