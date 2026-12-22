"""A service that verifies event signatures refuses to start without the signers to verify against.

With none, an enforcing service would drop every honest event and an observing one would report them all as refused.
"""

import pytest
from pydantic import ValidationError
from pydantic_settings import BaseSettings, SettingsConfigDict

from lakehouse.events.signature_doors import SignatureDoorSettings


class _Door(SignatureDoorSettings, BaseSettings):
    model_config = SettingsConfigDict(extra="ignore")


@pytest.mark.parametrize("mode", [pytest.param("observe", id="observing"), pytest.param("enforce", id="enforcing")])
def test_a_door_that_verifies_refuses_to_boot_without_signers(monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    monkeypatch.setenv("RASK_SIGNATURE_DOORS", mode)
    monkeypatch.delenv("RASK_EVENT_SIGNERS", raising=False)

    with pytest.raises(ValidationError, match="needs RASK_EVENT_SIGNERS"):
        _Door()
