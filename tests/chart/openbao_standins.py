"""Stand-ins for the `bao`, `nk` and `nsc` CLIs, for the tests that run the scripts the chart renders and the operator's own.

A shared plain module, as `chart_render.py` is, so two tests that run a script against the same CLI contract exercise one
stand-in instead of two that drift. Both keep every call they receive and fail loudly on one the scripts have no business
making, so a script that starts calling a tool nobody measured goes red instead of passing against a double that shrugs.
"""

from pathlib import Path


#: Answers by BAO_ADDR from two directories of `key=value` files, `$STORES/local` for 127.0.0.1:8200 and `$STORES/served` only
#: at $SERVICE_ADDR. A store holding `<name>.refused` refuses the connection, `<name>.forbidden` answers 403, and
#: `local.readonly` fails every write; the messages are OpenBao 2.2.0's, measured on the estate 2026-10-02. A `key=@file` argument
#: stores the file's content, as the CLI does, and a subcommand the scripts have no business calling fails loudly. A list prints
#: a JSON array of names, or `{}` with exit 2 when it names none, and a delete of an absent name succeeds (openbao 2.2.0's
#: `kv list`, `kv metadata delete`, `list auth/<path>/role`, `delete auth/<path>/role/<name>`, `policy list`, `policy delete`,
#: measured 2026-11-07); the policy list always holds the built-in `default` and `root`. The database secrets engine is
#: kept as `<name>.database` once enabled at `database`: a connection written to `database/config/<name>` is stored like a
#: kv secret (`key=@file` read), and a role written from `@file` to `database/roles/<name>` is listed and deleted as an
#: auth role is.
#:
#: The pod's own server starts uninitialized, as `server` with an in-memory store does (measured on openbao 2.2.0 2026-10-18:
#: `bao status` exits 2 and prints `"initialized": false`): `$STORES/local.state` holds `sealed` or `unsealed` once the seed
#: initializes it with STANDIN_UNSEAL_KEY and STANDIN_INIT_TOKEN, and its absence is a new server. The served store is always
#: unsealed. A store answers only a token in `<name>.tokens`, the one in BAO_TOKEN or else in $HOME/.vault-token, as the CLI
#: picks it; the init token is admitted once the store is initialized and leaves it when revoked.
BAO = """\
#!/bin/sh
case "$BAO_ADDR" in
  http://127.0.0.1:8200) name=local ;;
  "$SERVICE_ADDR") name=served ;;
  *) echo "Get \\"$BAO_ADDR/v1/sys/internal/ui/mounts/secret\\": dial tcp: lookup: no such host" >&2; exit 2 ;;
esac
store="$STORES/$name"
echo "$BAO_ADDR $*" >> "$STORES/calls"
if [ "$name" = served ]; then state=unsealed; else state=$(cat "$store.state" 2>/dev/null || echo uninitialized); fi
if [ "$1" = status ]; then
  [ -e "$store.refused" ] && { echo "Error checking seal status: connection refused" >&2; exit 1; }
  case "$state" in
    uninitialized) printf '{\\n  "initialized": false,\\n  "sealed": true\\n}\\n'; exit 2 ;;
    sealed) printf '{\\n  "initialized": true,\\n  "sealed": true\\n}\\n'; exit 2 ;;
  esac
  printf '{\\n  "initialized": true,\\n  "sealed": false\\n}\\n'; exit 0
fi
if [ "$1 $2" = "operator init" ]; then
  [ "$*" = "operator init -key-shares=1 -key-threshold=1 -format=json" ] || { echo "bao stand-in: unexpected init: $*" >&2; exit 99; }
  [ "$state" = uninitialized ] || { echo "Error initializing: Vault is already initialized" >&2; exit 2; }
  echo sealed > "$store.state"; echo "$STANDIN_INIT_TOKEN" > "$store.tokens"
  printf '{\\n  "unseal_keys_b64": [\\n    "%s"\\n  ],\\n  "unseal_threshold": 1,\\n  "root_token": "%s"\\n}\\n' "$STANDIN_UNSEAL_KEY" "$STANDIN_INIT_TOKEN"
  exit 0
fi
if [ "$*" = "write sys/unseal key=-" ]; then
  [ "$(cat)" = "$STANDIN_UNSEAL_KEY" ] || { echo "Error unsealing: invalid key" >&2; exit 2; }
  echo unsealed > "$store.state"; exit 0
fi
[ "$state" = unsealed ] || { printf 'Error making API request.\\n\\nCode: 503. Errors:\\n\\n* Vault is sealed\\n' >&2; exit 2; }
if [ -e "$store.refused" ]; then
  echo "Get \\"$BAO_ADDR/v1/sys/internal/ui/mounts/secret\\": dial tcp 10.43.63.224:8200: connect: connection refused" >&2; exit 2
fi
if [ -e "$store.forbidden" ]; then printf 'Error making API request.\\n\\nCode: 403. Errors:\\n\\n* permission denied\\n' >&2; exit 2; fi
token=${BAO_TOKEN:-$(cat "$HOME/.vault-token" 2>/dev/null)}
grep -qxF -- "$token" "$store.tokens" 2>/dev/null || { printf 'Error making API request.\\n\\nCode: 403. Errors:\\n\\n* permission denied\\n' >&2; exit 2; }
case "$*" in
  "token lookup") exit 0 ;;
  "token revoke -self") grep -vxF -- "$token" "$store.tokens" > "$store.tokens.new"; mv "$store.tokens.new" "$store.tokens"; exit 0 ;;
  "write auth/token/create -")
    body=$(cat); id=${body#*\\"id\\":\\"}; id=${id%%\\"*}
    case "$body" in *'"policies":["root"]'*'"no_parent":true'*) ;; *) echo "bao stand-in: unexpected token request: $body" >&2; exit 99 ;; esac
    echo "$id" >> "$store.tokens"; exit 0 ;;
  "secrets list -format=json")
    printf '{\\n  "cubbyhole/": {}'; [ -e "$store.kv" ] && printf ',\\n  "secret/": {}'; [ -d "$store.database" ] && printf ',\\n  "database/": {}'; printf '\\n}\\n'; exit 0 ;;
  "secrets enable -path=secret -version=2 kv") : > "$store.kv"; exit 0 ;;
  "secrets enable -path=database database") [ ! -d "$store.database" ] || { printf 'Error enabling: path is already in use at database/\\n' >&2; exit 2; }; mkdir -p "$store.database/roles"; exit 0 ;;
esac
if [ "$1" = kv ] && [ "$name" = local ] && [ ! -e "$store.kv" ]; then printf 'Error making API request.\\n\\nCode: 404. Errors:\\n\\n* no handler for route "secret/data"\\n' >&2; exit 2; fi
if [ "$1 $2" = "policy write" ]; then mkdir -p "$store.policies"; cp "$4" "$store.policies/$3"; exit 0; fi
listing() {
  names=$(cat)
  [ -n "$names" ] || { printf '{}\\n'; exit 2; }
  printf '[\\n%s\\n]\\n' "$(printf '%s\\n' "$names" | sed 's/.*/  "&"/; $!s/$/,/')"; exit 0
}
case "$*" in
  "kv list -format=json secret/") { [ -d "$store/secret" ] && find "$store/secret" -mindepth 1 -maxdepth 1 -type f -exec basename {} \\; | sort; } | listing; exit ;;
  "kv metadata delete secret/"*) [ -e "$store.readonly" ] && { echo "Error deleting $4" >&2; exit 2; }; rm -f "$store/$4"; exit 0 ;;
  "list -format=json auth/"*"/role") { [ -d "$store.roles" ] && ls "$store.roles"; } | listing; exit ;;
  "delete auth/"*"/role/"*) rm -f "$store.roles/${2##*/}"; exit 0 ;;
  "policy list -format=json") { printf 'default\\nroot\\n'; [ -d "$store.policies" ] && ls "$store.policies"; } | sort | listing; exit ;;
  "policy delete "*) rm -f "$store.policies/$3"; exit 0 ;;
  "list -format=json database/roles") { [ -d "$store.database/roles" ] && ls "$store.database/roles"; } | listing; exit ;;
  "delete database/roles/"*) rm -f "$store.database/roles/${2##*/}"; exit 0 ;;
esac
if [ "${1%% *} ${2%%/*}" = "write database" ]; then
  [ -d "$store.database" ] || { printf 'Error writing data to %s: Code: 404. Errors:\\n\\n* no handler for route "%s"\\n' "$2" "$2" >&2; exit 2; }
  case "$2" in
    database/roles/*) [ "$#" -eq 3 ] && [ "${3#@}" != "$3" ] || { echo "bao stand-in: a database role is written from one file: $*" >&2; exit 99; }; cp "${3#@}" "$store.database/roles/${2##*/}"; exit 0 ;;
    database/config/*)
      key=$2; shift 2; mkdir -p "$store.database/config"
      for arg in "$@"; do
        case "$arg" in
          *=@*) printf '%s=%s\\n' "${arg%%=@*}" "$(cat "${arg#*=@}")" ;;
          *) printf '%s\\n' "$arg" ;;
        esac
      done > "$store.database/config/${key##*/}"
      exit 0 ;;
  esac
fi
if [ "$1" = write ] && [ "${2#auth/*/role/}" != "$2" ] && [ "${3#@}" != "$3" ]; then mkdir -p "$store.roles"; cp "${3#@}" "$store.roles/${2##*/}"; exit 0; fi
if [ "$1 $2" = "kv put" ]; then
  [ -e "$store.readonly" ] && { echo "Error writing data to $3" >&2; exit 2; }
  key=$3; shift 3
  mkdir -p "$(dirname "$store/$key")"
  for arg in "$@"; do
    case "$arg" in
      *=@*) printf '%s=%s\\n' "${arg%%=@*}" "$(cat "${arg#*=@}")" ;;
      *) printf '%s\\n' "$arg" ;;
    esac
  done > "$store/$key"
  exit 0
fi
if [ "$1 $2" = "kv get" ]; then
  field=${3#-field=}
  if [ -f "$store/$4" ] && line=$(grep "^$field=" "$store/$4"); then printf '%s\\n' "${line#*=}"; exit 0; fi
  echo "No value found at ${4%%/*}/data/${4#*/}" >&2; exit 2
fi
case "$1" in auth|write|policy) exit 0 ;; esac
echo "bao stand-in: unhandled call: $*" >&2; exit 99
"""

#: `nk -gen user -pubout` hands out the next generated pair from $NK_PAIRS (two lines: the seed, then the public key), fails on the
#: call numbers in NK_FAIL and prints one line of garbage on those in NK_GARBAGE. Any other call is a script calling a tool the
#: measurement did not cover.
NK = """\
#!/bin/sh
n=$(cat "$NK_STATE" 2>/dev/null || echo 0)
n=$((n + 1))
echo "$n" > "$NK_STATE"
[ "$*" = "-gen user -pubout" ] || { echo "nk stand-in: unexpected call: $*" >&2; exit 99; }
case " $NK_FAIL " in *" $n "*) echo "nk: boom" >&2; exit 1 ;; esac
case " $NK_GARBAGE " in *" $n "*) echo "not a key"; exit 0 ;; esac
sed -n "$((2 * n - 1)),$((2 * n))p" "$NK_PAIRS"
"""


#: nsc 2.15's calls the dev seed makes ([[XC-078]]), measured as uid 65532 in natsio/nats-box:0.19.7 on 2026-10-04 and on nsc
#: 2.15.0 on 2026-11-15, against state kept under the `-H` directory so a carried root is just that directory again. A JWT
#: is `eyJ.<base64 of a JSON claim>`. An account's names its key (`account`), the user keys revoked in it (`revocations`,
#: key -> the time credentials issued up to are refused, now unless `--at` names one, `*` for every key; a later
#: revocation of a key replaces its time), its signing keys (`signing_keys`: in APP each a scope object, `kind`, `key`,
#: `role` and `template` in that order, as nsc writes them; in AUTH each a key) and AUTH's callout (`authorization`), and a
#: `jti` that each edit moves, as nsc signs the account again for each. `generate nkey --account --store` prints the new
#: public key and keeps its seed as keys/A/<two characters>/<key>.nk, where nsc keeps it. A user's carries its issue time,
#: issuer, key and the grants it was given, sorted, with `>` written `\u003e`, as nsc 2.15.0 writes them (measured
#: 2026-11-07); the tests decode them. Keys are base32, as nkeys are. Every call is appended to $NSC_CALLS, a non-empty
#: $NSC_FAIL fails them all, and anything else the seed has no business calling fails loudly.
NSC = """\
#!/bin/sh
[ "$1" = -H ] || { echo "nsc stand-in: -H <dir> must come first: $*" >&2; exit 99; }
d=$2; shift 2
echo "$*" >> "$NSC_CALLS"
[ -z "$NSC_FAIL" ] || { echo "nsc: boom" >&2; exit 1; }
jwt() { printf 'eyJ.%s' "$(printf '%s' "$1" | base64 | tr -d '\\n=')"; }
key() { printf '%s%s' "$1" "$(od -An -N28 -tx1 /dev/urandom | tr -d ' \\n' | tr 0-9a-f A-P | cut -c1-$2)"; }
allow() { printf '%s' "$1" | tr ',' '\\n' | grep . | sort -u | sed 's/>/\\\\u003e/g; s/.*/"&"/' | paste -sd, -; }
account() { [ -f "$d/$1.pub" ] || { echo "Error: account $1 not found" >&2; exit 1; }; }
sign() {
  n=$(( $(cat "$d/jti" 2>/dev/null || echo 0) + 1 )); echo "$n" > "$d/jti"
  rev=$( [ -f "$d/$1.revoked" ] && awk '{at[$1] = $2} END {for (k in at) printf "%s\\"%s\\":%s", (n++ ? "," : ""), k, at[k]}' "$d/$1.revoked")
  sk=
  if [ "$1" = APP ]; then
    for k in $(cat "$d/APP.sk" 2>/dev/null); do
      sk="$sk${sk:+,}{\\"kind\\":\\"user_scope\\",\\"key\\":\\"$k\\",\\"role\\":\\"$(cat "$d/scope/$k.role" 2>/dev/null)\\",\\"template\\":{\\"pub\\":{\\"allow\\":[$(allow "$(cat "$d/scope/$k.pub" 2>/dev/null)")]},\\"sub\\":{\\"allow\\":[$(allow "$(cat "$d/scope/$k.sub" 2>/dev/null)")]},\\"subs\\":-1,\\"data\\":-1,\\"payload\\":-1},\\"description\\":\\"\\"}"
    done
  else
    sk=$(sed 's/.*/"&"/' "$d/$1.sk" 2>/dev/null | paste -sd, -)
  fi
  authz=$(cat "$d/$1.authz" 2>/dev/null)
  jwt "{\\"jti\\":\\"$n\\",\\"account\\":\\"$(cat "$d/$1.pub")\\",\\"nats\\":{\\"revocations\\":{$rev},\\"signing_keys\\":[$sk],\\"authorization\\":{$authz}}}" > "$d/$1.jwt"
}
drop() { grep -vxF "$2" "$1" > "$1.new" 2>/dev/null; mv "$1.new" "$1"; }
case "$*" in
  "add operator -n rask --sys") jwt "{\\"operator\\":\\"$(key O 55)\\"}" > "$d/operator"
    key A 55 > "$d/SYS.pub"; sign SYS ;;
  "add account -n APP"|"add account -n AUTH") [ ! -f "$d/$4.pub" ] || { echo "Error: account $4 exists" >&2; exit 1; }; key A 55 > "$d/$4.pub"; sign "$4" ;;
  "edit account -n APP --js-tier 0 --js-disk-storage -1 --js-mem-storage 0 --js-streams -1 --js-consumer -1") account APP ;;
  "delete user -a SYS -n sys") account SYS ;;
  "describe operator --raw") cat "$d/operator" ;;
  "describe account -n SYS --raw"|"describe account -n APP --raw"|"describe account -n AUTH --raw") account "$4"; cat "$d/$4.jwt" ;;
  "describe account -n SYS --field sub"|"describe account -n APP --field sub"|"describe account -n AUTH --field sub") account "$4"; printf '"%s"\\n' "$(cat "$d/$4.pub")" ;;
  "generate nkey --account --store")
    k=$(key A 55); mkdir -p "$d/keys/A/$(printf '%s' "$k" | cut -c2-3)"; key SA 56 > "$d/keys/A/$(printf '%s' "$k" | cut -c2-3)/$k.nk"
    printf '%s\\n' "$k"; echo "account key stored $d/keys/A/$k.nk" >&2 ;;
  "edit account -n "*" --sk "*) [ "$#" -eq 6 ] || { echo "nsc stand-in: unexpected edit: $*" >&2; exit 99; }; account "$4"; echo "$6" >> "$d/$4.sk"; sign "$4" ;;
  "edit account -n "*" --rm-sk "*) [ "$#" -eq 6 ] || { echo "nsc stand-in: unexpected edit: $*" >&2; exit 99; }; account "$4"; drop "$d/$4.sk" "$6"; rm -f "$d/scope/$6".*; sign "$4" ;;
  "edit signing-key -a APP --sk "*" --rm "*)
    [ "$#" -eq 8 ] || { echo "nsc stand-in: unexpected edit: $*" >&2; exit 99; }
    for x in $(printf '%s' "$8" | tr ',' ' '); do for f in pub sub; do [ ! -f "$d/scope/$6.$f" ] || { tr ',' '\\n' < "$d/scope/$6.$f" | grep -vxF "$x" | paste -sd, - > "$d/scope/$6.$f.new"; mv "$d/scope/$6.$f.new" "$d/scope/$6.$f"; }; done; done
    sign APP ;;
  "edit signing-key -a APP --sk "*" --role "*" --allow-pub "*" --allow-sub "*)
    [ "$#" -eq 12 ] || { echo "nsc stand-in: unexpected edit: $*" >&2; exit 99; }
    grep -qxF "$6" "$d/APP.sk" || { echo "Error: $6 is not a signing key of APP" >&2; exit 1; }
    mkdir -p "$d/scope"; printf '%s' "$8" > "$d/scope/$6.role"
    printf '%s,%s' "$(cat "$d/scope/$6.pub" 2>/dev/null)" "${10}" > "$d/scope/$6.pub"; printf '%s,%s' "$(cat "$d/scope/$6.sub" 2>/dev/null)" "${12}" > "$d/scope/$6.sub"
    sign APP ;;
  "add user -a APP -n "*" -k "*" --allow-pub "*" --allow-sub "*)
    [ "$#" -eq 12 ] || { echo "nsc stand-in: unexpected add user: $*" >&2; exit 99; }
    account APP; mkdir -p "$d/users"
    [ ! -f "$d/users/$6.jwt" ] || { echo "Error: user $6 already exists" >&2; exit 1; }
    jwt "{\\"iat\\":$(date +%s),\\"iss\\":\\"$(cat "$d/APP.pub")\\",\\"name\\":\\"$6\\",\\"sub\\":\\"$8\\",\\"nats\\":{\\"pub\\":{\\"allow\\":[$(allow "${10}")]},\\"sub\\":{\\"allow\\":[$(allow "${12}")]},\\"type\\":\\"user\\",\\"version\\":2}}" > "$d/users/$6.jwt" ;;
  "add user -a AUTH -n callout -k "*" --allow-sub \\$SYS.REQ.USER.AUTH --deny-pub > --allow-pub-response")
    account AUTH; mkdir -p "$d/users"
    jwt "{\\"iat\\":$(date +%s),\\"iss\\":\\"$(cat "$d/AUTH.pub")\\",\\"name\\":\\"callout\\",\\"sub\\":\\"$8\\",\\"nats\\":{\\"pub\\":{\\"deny\\":[\\"\\\\u003e\\"]},\\"sub\\":{\\"allow\\":[\\"\\$SYS.REQ.USER.AUTH\\"]},\\"resp\\":{\\"max\\":1,\\"ttl\\":0},\\"type\\":\\"user\\",\\"version\\":2}}" > "$d/users/AUTH-callout.jwt" ;;
  "add user -a AUTH -n sentinel --bearer --deny-pubsub >")
    account AUTH; mkdir -p "$d/users"
    jwt "{\\"iat\\":$(date +%s),\\"iss\\":\\"$(cat "$d/AUTH.pub")\\",\\"name\\":\\"sentinel\\",\\"sub\\":\\"$(key U 55)\\",\\"nats\\":{\\"pub\\":{\\"deny\\":[\\"\\\\u003e\\"]},\\"sub\\":{\\"deny\\":[\\"\\\\u003e\\"]},\\"subs\\":-1,\\"data\\":-1,\\"payload\\":-1,\\"bearer_token\\":true,\\"type\\":\\"user\\",\\"version\\":2}}" > "$d/users/AUTH-sentinel.jwt" ;;
  "describe user -a APP -n "*" --raw") cat "$d/users/$6.jwt" ;;
  "describe user -a AUTH -n "*" --raw") cat "$d/users/AUTH-$6.jwt" ;;
  "edit authcallout -a AUTH --auth-user "*" --allowed-account "*)
    [ "$#" -eq 8 ] || { echo "nsc stand-in: unexpected callout: $*" >&2; exit 99; }
    account AUTH; printf '"auth_users":["%s"],"allowed_accounts":["%s"]' "$6" "$8" > "$d/AUTH.authz"; sign AUTH ;;
  "edit authcallout -a AUTH --rm-auth-user "*|"edit authcallout -a AUTH --rm-allowed-account "*)
    account AUTH; sed "s/\\"$6\\"//; s/\\[,/[/; s/,\\]/]/; s/,,/,/" "$d/AUTH.authz" > "$d/AUTH.authz.new"; mv "$d/AUTH.authz.new" "$d/AUTH.authz"; sign AUTH ;;
  "revocations add-user -a APP -u "*|"revocations add-user -a AUTH -u "*)
    case "$#" in
      6) at=$(date +%s) ;;
      8) [ "$7" = --at ] || { echo "nsc stand-in: unexpected revocation: $*" >&2; exit 99; }; at=$8 ;;
      *) echo "nsc stand-in: unexpected revocation: $*" >&2; exit 99 ;;
    esac
    account "$4"; echo "$6 $at" >> "$d/$4.revoked"; sign "$4" ;;
  *) echo "nsc stand-in: unhandled call: $*" >&2; exit 99 ;;
esac
"""


def install(directory: Path, **scripts: str) -> None:
    """Write each stand-in into `directory` as an executable named by its keyword."""
    for name, body in scripts.items():
        (directory / name).write_text(body)
        (directory / name).chmod(0o755)
