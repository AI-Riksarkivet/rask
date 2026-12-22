"""The secret store's HTTP API, mocked for the root conftest's `secret_store` fixture."""

from collections.abc import Mapping
from typing import Final

import httpx
import respx


class SecretStoreDouble:
    """A store that admits every login, honours every token and answers the secrets a test has it `hold`.

    A read of any other secret is not mocked and fails the test. The answers have the shapes OpenBao gives; it refuses a
    secret outside the policy, an unknown token and a wrong account with 403, and an unknown role with 400.
    """

    ADDRESS: Final = "http://secret-store.test:8200"
    ROLE: Final = "rask-test"
    LOGIN: Final = f"{ADDRESS}/v1/auth/kubernetes/login"
    #: Where a token asks the store about itself.
    LOOKUP: Final = f"{ADDRESS}/v1/auth/token/lookup-self"
    #: Where a secret is read: `f"{SECRETS}/<name>"`.
    SECRETS: Final = f"{ADDRESS}/v1/secret/data"
    #: Where the database engine issues a credential: `f"{CREDENTIALS}/<engine role>"`.
    CREDENTIALS: Final = f"{ADDRESS}/v1/database/creds"
    #: Where a token ends itself, and every lease issued under it.
    REVOKE_SELF: Final = f"{ADDRESS}/v1/auth/token/revoke-self"
    #: The store token the double's login issues.
    TOKEN: Final = "s.offline-suite"  # noqa: S105 — a test value no store issued

    def __init__(self) -> None:
        # A router of its own works beside respx's global one: a request is tried against every started router. The login
        # may go uncalled, so the fixture checks through `unread` that every held secret was read.
        self.router: Final = respx.MockRouter(assert_all_called=False)
        #: The login; mock it again to refuse one.
        self.login: Final = self.router.post(self.LOGIN).mock(return_value=self.logged_in())
        #: A token asking about itself; mock it again with `refused()` to have the store drop the token.
        self.lookup: Final = self.router.get(self.LOOKUP).mock(return_value=self.honoured())
        #: A token ending itself.
        self.revoke_self: Final = self.router.post(self.REVOKE_SELF).mock(return_value=httpx.Response(204))
        self._held: dict[str, respx.Route] = {}

    def hold(self, name: str, fields: Mapping[str, str] | httpx.Response) -> respx.Route:
        """Answer every later read of secret `name` with `fields`; returns the route.

        The fixture fails a test that never reads a secret it had the store hold.
        """
        route = self.router.get(f"{self.SECRETS}/{name}").mock(return_value=fields if isinstance(fields, httpx.Response) else self.held(fields))
        self._held[name] = route
        return route

    def issue(self, engine_role: str, *, username: str, password: str, lease_seconds: int = 1800) -> respx.Route:
        """Answer every later issue of a database credential to `engine_role` with this one; returns the route."""
        answer = {
            "lease_id": f"database/creds/{engine_role}/offline-suite",
            "lease_duration": lease_seconds,
            "renewable": True,
            "data": {"username": username, "password": password},
        }
        return self.router.get(f"{self.CREDENTIALS}/{engine_role}").mock(return_value=httpx.Response(200, json=answer))

    def unread(self) -> list[str]:
        """The held secrets nothing read."""
        return sorted(name for name, route in self._held.items() if not route.called)

    @classmethod
    def logged_in(cls, *, token: str = TOKEN, lease_seconds: int = 900) -> httpx.Response:
        """The store's answer to a login it admits."""
        return httpx.Response(200, json={"auth": {"client_token": token, "lease_duration": lease_seconds, "renewable": True}})

    @staticmethod
    def honoured() -> httpx.Response:
        """The store's answer to a token it honours asking about itself."""
        return httpx.Response(200, json={"data": {"display_name": "kubernetes-default-rask-sa-test", "ttl": 899}})

    @staticmethod
    def held(fields: Mapping[str, str]) -> httpx.Response:
        """The store's answer to a read of a secret holding `fields`."""
        return httpx.Response(200, json={"data": {"data": dict(fields), "metadata": {"version": 1}}})

    @staticmethod
    def refused(status: int = 403, reason: str = "permission denied") -> httpx.Response:
        """The store's refusal: 403 for what a token may not read or a login it does not admit, 400 for a role it does not hold."""
        return httpx.Response(status, json={"errors": [reason]})
