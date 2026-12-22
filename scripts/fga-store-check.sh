#!/usr/bin/env bash
# Check that the running OpenFGA store holds the authorization model of this checkout. `make fga-test` compares only the
# repository's own two files. The store is read from the catalog's pod, at the address and with the token the catalog uses.
set -euo pipefail

# The deployed estate, unless the caller names another context.
: "${RASK_EXPECT_CONTEXT:=default}"
export RASK_EXPECT_CONTEXT


NS="${NS:-default}"
POD="$(kubectl -n "$NS" get pods -o name | grep -m1 'rask-catalog' || true)"
[ -n "$POD" ] || { echo "!! no rask-catalog pod in namespace $NS"; exit 1; }
POD="${POD#pod/}"
API="$(kubectl -n "$NS" exec "$POD" -c catalog -- printenv RASK_FGA_API_URL)"
[ -n "$API" ] || { echo "!! the catalog declares no RASK_FGA_API_URL"; exit 1; }

# This half runs in the catalog's container, so it uses the standard library alone and holds one page at a time: what it
# buffers counts against that pod's memory limit. scripts/_fga_store_check.py decides, from the checkout, because the
# image may be older.
FETCH='
import json, os, sys, urllib.parse, urllib.request
api = os.environ["RASK_FGA_API_URL"].rstrip("/")
token_file = os.environ.get("RASK_FGA_TOKEN_FILE")
def get(path):
    # The pod projects this token for OpenFGA and the kubelet replaces it, so it is read for each request.
    headers = {"Authorization": "Bearer " + open(token_file).read().strip()} if token_file else {}
    with urllib.request.urlopen(urllib.request.Request(api + path, headers=headers), timeout=30) as r:
        return json.load(r)
if sys.argv[1] == "stores":
    print(json.dumps({"pinned": os.environ.get("RASK_FGA_STORE_ID", ""), "stores": get("/stores?name=lance-catalog").get("stores") or []}))
    raise SystemExit(0)
store, bound, size, token = sys.argv[2], int(sys.argv[3]), int(sys.argv[4]), ""
for _ in range(bound):
    page = get(f"/stores/{store}/authorization-models?page_size={size}" + (f"&continuation_token={urllib.parse.quote(token)}" if token else ""))
    print(json.dumps(page), flush=True)
    token = page.get("continuation_token") or ""
    if not token:
        raise SystemExit(0)
raise SystemExit(f"store {store}: model history longer than {bound} pages of {size}; this check reads it whole and refuses past the page bound the writers use")
'

# The store the services use: the catalog's `RASK_FGA_STORE_ID`, or else the newest one named `lance-catalog`.
PLAN="$(kubectl -n "$NS" exec "$POD" -c catalog -- python -c "$FETCH" stores | uv run python scripts/_fga_store_check.py plan)"
read -r STORE MAX_PAGES PAGE_SIZE <<<"$PLAN"

# The whole history is read, because each service checks against the model its own image carries, which need not be the
# newest.
PAGES="$(mktemp)"
trap 'rm -f "$PAGES"' EXIT
kubectl -n "$NS" exec "$POD" -c catalog -- python -c "$FETCH" models "$STORE" "$MAX_PAGES" "$PAGE_SIZE" > "$PAGES"
uv run python scripts/_fga_store_check.py compare "$STORE" < "$PAGES"
