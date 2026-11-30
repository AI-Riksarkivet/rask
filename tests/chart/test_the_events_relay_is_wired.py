"""The relay of the events the catalog owes the bus, end to end through the RENDER — a values key that renders nothing
is the bug.

Every control event, and every lifecycle marker a door files, is a row the catalog owes the bus (ADR 0230 §7). Its
door publishes it once its change is made, and the relay (`catalog/api/events_relay.py`) publishes what the bus did not take, on the catalog's own timer,
which runs when the catalog is given a period (`LANCE_EVENTS_RELAY_PERIOD_SECONDS`), and prunes the rows it sent after
the days git keeps them (`LANCE_EVENTS_SENT_RETENTION_DAYS`). A pipeline whose next step starts on a control event (a
tag's move) and polls nothing loses that step with the tag moved, the route 200 and every pod green, when no relay runs.
"""

import pathlib

from tests.chart.chart_render import render


REPO = pathlib.Path(__file__).resolve().parents[2]
CHART = REPO / "chart"


def _render(*set_values: str) -> list[dict]:
    sets = tuple(arg for value in set_values for arg in ("--set", value))
    return list(render("--set", "image.localImages=true", "--set-string", "auth.oidc.issuer=http://localhost:8080/dex", *sets))


def _catalog_env(docs: list[dict]) -> dict[str, str]:
    """The catalog container's plain-valued env, keyed by name (selected by LABEL, not by release name)."""
    for doc in docs:
        if doc.get("kind") != "Deployment":
            continue
        labels = ((doc["spec"]["template"].get("metadata") or {}).get("labels")) or {}
        if labels.get("app.kubernetes.io/component") != "catalog":
            continue
        env: dict[str, str] = {}
        for container in doc["spec"]["template"]["spec"].get("containers") or []:
            for item in container.get("env") or []:
                if "value" in item:
                    env[item["name"]] = str(item["value"])
        return env
    return {}


def test_the_relay_runs_whether_or_not_control_events_are_emitted() -> None:
    """The catalog is given the relay's period and its retention with control emission on and off: a door's filed lineage
    markers are rows it owes either way, and a filing a stopped door left is judged only by the relay."""
    on, off = _catalog_env(_render()), _catalog_env(_render("catalog.controlEmit=false"))

    relay = [
        (env.get("LANCE_CONTROL_EMIT_ENABLED"), float(env.get("LANCE_EVENTS_RELAY_PERIOD_SECONDS", 0)) > 0, env.get("LANCE_EVENTS_SENT_RETENTION_DAYS"))
        for env in (on, off)
    ]
    assert relay == [("true", True, "7"), ("false", True, "7")]
