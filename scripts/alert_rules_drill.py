"""Run every alert rule against a real GreptimeDB and check that it accepts the expression.

GreptimeDB refuses some PromQL that promtool accepts, and a refused rule never fires. `make alert-rules-check` tests what
the rules mean; this tests only that the engine takes them.

Usage:
    uv run python scripts/alert_rules_drill.py                # finds the k3s ClusterIP
    RASK_GREPTIME_URL=http://host:4000 uv run python scripts/alert_rules_drill.py

Exits 0 when at least one rule evaluates and none is refused, 1 when a rule is refused or none evaluates, and 2 when no
store is reachable. A rule over a metric the store has never seen is inconclusive: it is listed, and does not fail the run.
"""

import http.client
import json
import os
import shutil
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import yaml


REPO = Path(__file__).resolve().parents[1]
RULES = REPO / "deploy/alerting/rules.yml"


def resolve_datasource() -> str | None:
    """`RASK_GREPTIME_URL`, else the observability fixture's ClusterIP on k3s, else None."""
    if url := os.environ.get("RASK_GREPTIME_URL"):
        return url.rstrip("/")
    kubectl = shutil.which("kubectl")
    if not kubectl:
        return None
    # The default context may be another cluster.
    env = {**os.environ, "KUBECONFIG": os.environ.get("KUBECONFIG", str(Path.home() / ".kube/k3s.yaml"))}
    try:
        out = subprocess.run(  # noqa: S603 - argv is a literal; kubectl resolved via shutil.which
            [kubectl, "get", "svc", "greptimedb", "--namespace", "observability", "-o", "jsonpath={.spec.clusterIP}"],
            capture_output=True,
            text=True,
            timeout=30,
            env=env,
            check=False,
        )
    except OSError, subprocess.SubprocessError:
        return None
    ip = out.stdout.strip()
    return f"http://{ip}:4000" if ip and out.returncode == 0 else None


def alert_rules() -> list[tuple[str, str]]:
    doc = yaml.safe_load(RULES.read_text())
    return [(rule["alert"], str(rule["expr"])) for group in doc["groups"] for rule in group.get("rules", []) if "alert" in rule]


#: GreptimeDB cannot plan a `histogram_quantile` over a metric with no data and answers with this, for a correct expression.
_ABSENT_SERIES = "No field named"


def evaluate(base: str, expr: str) -> tuple[bool, str]:
    query = urllib.parse.urlencode({"query": expr})
    url = f"{base}/v1/prometheus/api/v1/query?{query}"
    if not url.startswith(("http://", "https://")):
        return False, f"refusing non-HTTP datasource {base!r}"
    try:
        with urllib.request.urlopen(url, timeout=20) as resp:  # noqa: S310 - scheme checked above
            body = json.load(resp)
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode(errors="replace")[:200]
        except OSError, http.client.HTTPException:
            detail = ""
        return False, f"HTTP {exc.code} {detail}"
    except (OSError, http.client.HTTPException, ValueError) as exc:  # ValueError: a body that is not JSON
        return False, f"{type(exc).__name__}: {exc}"
    if body.get("status") != "success":
        return False, f"status={body.get('status')} {str(body)[:200]}"
    return True, ""


def main() -> int:
    base = resolve_datasource()
    if not base:
        print("alert-rules-drill: no reachable GreptimeDB (set RASK_GREPTIME_URL or start k3s) — SKIPPED")
        return 2

    rules = alert_rules()
    if not rules:
        print(f"alert-rules-drill: parsed ZERO rules out of {RULES} — the drill would pass vacuously")
        return 1

    verdicts = [(name, evaluate(base, expr)) for name, expr in rules]
    failures = [(name, why) for name, (ok, why) in verdicts if not ok and _ABSENT_SERIES not in why]
    inconclusive = [name for name, (ok, why) in verdicts if not ok and _ABSENT_SERIES in why]
    print(f"alert-rules-drill: replayed {len(rules)} rules against {base}")
    if inconclusive:
        print(f"  {len(inconclusive)} rule(s) INCONCLUSIVE here — the metric has no series in this store, so the engine cannot plan it:")
        for name in inconclusive:
            print(f"    ? {name}")
    if failures:
        print(f"  {len(failures)} rule(s) the production engine REFUSES — they can never fire:")
        for name, why in failures:
            print(f"    - {name}: {why}")
        return 1
    if len(inconclusive) == len(rules):
        print("  NO rule reached a verdict: the store planned none of them, so the engine accepted nothing this run could see")
        return 1
    print("  all evaluable" if not inconclusive else "  every rule the store can plan is evaluable")
    return 0


if __name__ == "__main__":
    sys.exit(main())
