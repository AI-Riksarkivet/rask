# shellcheck shell=sh
# The catalog's database, its three base roles and the issuer, provisioned with provision.sql beside this file, by the
# fixture's Job (templates/provision.yaml) and by the Dagger lane's database (.dagger/catalog_database.go), which run it
# as it stands.
#
#   sh provision.sh <migrator> <catalog> <maintenance> <issuer> <ender> <database>
#
# libpq's PG* variables name the server and its superuser, PGPASSFILE where the pgpass goes. The superuser's password
# is the file /run/secrets/postgres-superuser/password, and the issuer's the file /run/secrets/database-issuer/password.
# Nothing secret is an argument or a variable.
set -eu
# shellcheck disable=SC3040 # the sh this runs under, dash, postgres:19.0's, takes it and fails a failed producer's pipe (measured 2026-12-21)
set -o pipefail
umask 077
# A pgpass field escapes `:` and `\` (libpq, "The Password File"); libpq ignores one any other account may read.
printf '*:*:*:%s:%s\n' "$PGUSER" "$(sed 's/[\\:]/\\&/g' /run/secrets/postgres-superuser/password)" > "$PGPASSFILE"
until pg_isready -q; do echo wait-postgres; sleep 2; done
psql -X -q -v migrator="$1" -v catalog="$2" -v maintenance="$3" -v issuer="$4" -v ender="$5" -v database="$6" \
  -v issuer_password_file=/run/secrets/database-issuer/password -f "$(dirname "$0")/provision.sql"
echo "provisioned database $6, the base roles $1, $2, $3, the issuer $4 and the ender $5"
