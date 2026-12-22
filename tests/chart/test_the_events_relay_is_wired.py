"""The chart gives the catalog the period and the retention of its events relay, which publishes the events the bus did not
take when their change was made. With no period the relay does not run, and such an event is lost with nothing to report it."""

from tests.chart.chart_render import render


def _render(*set_values: str) -> list[dict]:
    sets = tuple(arg for value in set_values for arg in ("--set", value))
    return list(render("--set", "image.localImages=true", "--set-string", "auth.oidc.issuer=http://localhost:8080/dex", *sets))


def _catalog_env(docs: list[dict]) -> dict[str, str]:
    """The catalog container's plain-valued environment, by name."""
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
    """With control events off the catalog still owes the bus its lineage events, which only the relay sends again."""
    on, off = (_catalog_env(_render("catalog.eventsRelay.sentRetentionDays=9", *extra)) for extra in ((), ("catalog.controlEmit=false",)))

    relay = [
        (env.get("LANCE_CONTROL_EMIT_ENABLED"), float(env.get("LANCE_EVENTS_RELAY_PERIOD_SECONDS", 0)) > 0, env.get("LANCE_EVENTS_SENT_RETENTION_DAYS"))
        for env in (on, off)
    ]
    assert relay == [("true", True, "9"), ("false", True, "9")]
