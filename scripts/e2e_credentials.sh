# shellcheck shell=bash
# Sourced by the e2e scripts. Each credential is a file in CREDENTIALS, which the suites find through
# LANCE_E2E_CREDENTIALS, and never an exported value: every process the run starts would inherit that.
# The sourcing script removes the directory when it exits.

CREDENTIALS="$(mktemp -d)"

# keep NAME VALUE: write the credential NAME, readable by this user alone. printf is a builtin, so VALUE reaches no argv.
keep() { (umask 077; printf '%s' "$2" > "$CREDENTIALS/$1"); }

# authorized TOKEN CURL-ARGS...: curl with TOKEN as its bearer. The header is read on stdin, so the token reaches no argv;
# pass a request body with -d.
authorized() { local token="$1"; shift; printf 'authorization: Bearer %s\n' "$token" | curl -H @- "$@"; }

# password_grant TOKEN-URL CLIENT SECRET SCOPE USERNAME PASSWORD: the identity token Dex issues. The form is read on
# stdin, so no secret reaches an argv.
password_grant() {
  printf 'grant_type=password&client_id=%s&client_secret=%s&scope=%s&username=%s&password=%s' "$2" "$3" "$4" "$5" "$6" \
    | curl -s -m 20 "$1" --data @- \
    | uv run python -c "import sys,json;print(json.load(sys.stdin).get('id_token',''))"
}
