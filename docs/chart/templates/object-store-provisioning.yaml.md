# chart/templates/object-store-provisioning.yaml

## `apiVersion: batch/v1`

Creates the development store's buckets and writes each workload's policy under its ServiceAccount's name. A platform's S3
gets nothing from this Job: its operator makes the buckets, and the policies from `object-store-identities.yaml`.

A run replaces a policy of the same name, creates every bucket before it writes a policy, and exits on the first refusal.
A policy naming a bucket that does not exist would be accepted and grant nothing.

## `"helm.sh/hook": {{ $phase }}`

There are two Jobs. The first provisions, before an upgrade's pods start, because a pod whose account names no policy
cannot start. The second provisions again with `--prune`, after the pods are replaced. It removes every user but the root
and every policy of rask's that git no longer declares. Pruning earlier would cut off the old pods, which still use those
policies.

On an install the first Job is a plain object, because it waits for a root credential that the release itself creates.
Under Argo CD, which renders every sync as an install, it is a `Sync` hook and the prune a `PostSync` hook.

A pre-upgrade hook runs before Helm applies the release's templates, so it may only read a Secret key the previous release
already published. Renaming `object-store-secret-key` in an upgrade would deadlock it: the pod waits for the new key, and
Helm waits for the pod before it creates the key.

## `"helm.sh/hook-weight": "5"`

After `openfga-model`, whose weight is 0.

## `backoffLimit: 20`

On an empty cluster the store starts after this Job's first pods, because its root credential exists only once rask is
installed. Each pod's wait for the store is bounded, and twenty retries outlast that start.

## `ttlSecondsAfterFinished: 3600`

The Job's name carries the revision, so `before-hook-creation` never matches an older run. Without this every upgrade
leaves a finished pod behind.

## `securityContext: { fsGroup: 10001 }`

The image runs as uid 10001 and the root secret's file belongs to root. The group is what lets the process read it.

## `volumes:`

RustFS signs every session with the root secret, so whoever reads it can forge a session for anybody
(GHSA-m77q-r63m-pj89). Only this Job and the store mount it, as a file, since an argument or the environment would show it
in the pod.

## `{{- range compact $buckets | uniq }}`

The buckets the estate itself needs: the control root (`objectStore.bucket`), `lance.platformBuckets` and one for each
`catalog.multibase.dataBases` entry. Nothing else creates them. The catalog creates a warehouse's bucket when the
warehouse is made. No bucket is ever deleted here.

## `{{- range $component := include "lance.objectStoreIdentities" $ | fromJsonArray }}`

The policy travels as an argument. A mounted ConfigMap would still be the previous revision's in a pre-upgrade hook, and
missing on the upgrade that adds it.
