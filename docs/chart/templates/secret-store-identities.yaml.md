# chart/templates/secret-store-identities.yaml

## `{{- range $app, $reads := include "lance.storeReads" . | fromJson }}`

The secret store's roles and policies, one pair for each app that reads the store (ADR 0169). They render in every mode.
The development store's seed applies them as they are, and the operator of a platform's store creates the same ones from a
production render.

## `policy-{{ $role }}.json: {{ include "lance.storePolicy" (list $ $reads.api (hasKey ($.Values.openbao.externalReaders | default d...`

An app may read the secrets its code reads, each by its full path, and nothing else. It may also ask the store about its
own token. An app from `openbao.externalReaders` may renew its token as well. A lakehouse service logs in again instead.

## `role-{{ $role }}.json: {{ dict "bound_service_account_names" (list $reads.sa) "bound_service_account_namespaces" (list $.Release.Namespace) "audience" (include "lance.storeAudience" $) "token_policies" (list $role) "token_ttl" $ttl "token_max_ttl" $maxTtl "token_no_default_policy" true | toJson | quote }}`

The role admits only the app's own ServiceAccount, with a token projected for `openbao.identity.audience`.
`token_no_default_policy` leaves out the store's default policy, which would add permissions of its own.

A service takes a lease of a minute to an hour, so `lance.storeTokenSeconds` refuses any other `tokenTtl`. A blank one is
refused because the store would apply its own default.

## `policy-{{ $es.role }}.json: {{ include "lance.storePolicy" (list . (include "lance.esoReads" . | fromJsonArray) true) | quote }}`

The External Secrets Operator (ESO) reads what the ExternalSecrets of the chart and of the fixtures name
(`lance.esoReads`), for the pods that do not log in themselves. It is one identity for all of them. It logs in with its own
pod's token, so its role names no audience.

## `policy-{{ $db.role }}.json: {{ dict "path" $grants | toJson | quote }}`

The role that is issued one consumer's database credential. Its tokens live as long as the credential, because the store
revokes a credential when the token that read it ends. The migration Job may also end its own token, which it does when the
migration is done.

## `database-role-{{ $name }}.json: {{ $role | toJson | quote }}`

The body of `<mount>/roles/<name>` in the store's database engine, one for each consumer of the catalog's database.
`docs/OPERATORS.md` § 9 tells a platform's operator how to write them.
