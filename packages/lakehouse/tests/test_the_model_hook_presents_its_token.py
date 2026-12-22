"""The chart's `openfga-model` hook signs in to OpenFGA with its Job's token, and fails when that cannot work.

Retried and then passed over, as an outage is, a refused token would leave the model unwritten in a release that succeeded.
"""

from pathlib import Path

import pytest

from lakehouse.governed.auth import write_model
from lakehouse.governed.machine_identity import IdentityTokenUnavailableError
from tests.unit.openfga_stub import BY_NAME, Recorded, openfga


@pytest.mark.parametrize(("presented", "outcome"), [pytest.param("admitted", (0, 0), id="admitted"), pytest.param("wrong", (1, 1), id="refused")])
def test_the_model_hook_presents_its_token_and_fails_when_refused(
    presented: str, outcome: tuple[int, int], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    admitted = tmp_path / "admitted"
    admitted.write_text("the-jobs-projected-token\n")
    token = admitted if presented == "admitted" else tmp_path / "wrong"
    token.write_text(admitted.read_text() if presented == "admitted" else "another-token\n")
    recorded = Recorded()
    monkeypatch.setattr(write_model, "_ATTEMPT_SECONDS", 0)

    with openfga(BY_NAME, recorded, token_file=admitted) as url:
        monkeypatch.setenv("FGA_API_URL", url)
        monkeypatch.setenv("RASK_FGA_TOKEN_FILE", str(token))
        monkeypatch.delenv("RASK_FGA_STORE_ID", raising=False)
        code = write_model.main()

    assert (code, recorded.refused) == outcome, capsys.readouterr()


def test_the_model_hook_fails_when_it_cannot_read_its_token(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    admitted = tmp_path / "admitted"
    admitted.write_text("the-jobs-projected-token\n")
    recorded = Recorded()
    monkeypatch.setattr(write_model, "_ATTEMPT_SECONDS", 0)

    with openfga(BY_NAME, recorded, token_file=admitted) as url:
        monkeypatch.setenv("FGA_API_URL", url)
        monkeypatch.setenv("RASK_FGA_TOKEN_FILE", str(tmp_path / "never-projected"))
        monkeypatch.delenv("RASK_FGA_STORE_ID", raising=False)
        with pytest.raises(IdentityTokenUnavailableError, match="never-projected"):
            write_model.main()

    assert recorded.refused == 0
