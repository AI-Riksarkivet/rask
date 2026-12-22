# chart/templates/nats-stream-job.yaml

## `{{- range $phase := list "declare" "retire" }}`

Two Jobs from one script. No service may create a stream or a consumer, so these Jobs bring the ones on the bus to what the
chart declares.

The declare Job is a plain object, applied beside the Deployments ("BOOTSTRAP JOBS" in `_helpers.tpl.md`). A service whose
consumer does not exist yet keeps asking until it does.

The retire Job removes consumers the chart no longer declares. It runs after the upgrade, when the old pods have been
replaced. One that is still stopping has its pulls refused until it ends.

## `ttlSecondsAfterFinished: 3600`

The Job's name carries the revision, so `before-hook-creation` never matches an older run. Without this every upgrade
leaves a finished pod behind.

## `labels:`

The policies of the bus admit the component `nats-stream`. Without the label the pod reaches no bus.

## `seccompProfile: { type: RuntimeDefault }`

The nats-box image runs as root, with no capabilities and a read-only root filesystem, so the pod cannot use
`lance.podSecurityContext`, which sets `runAsNonRoot`.

## `- { name: BUS_TOKEN_FILE, value: {{ include "lance.busTokenFile" $ | quote }} }`

The Job connects as the bus user `admin` by presenting its ServiceAccount token.

## `bus() { NATS_TOKEN=$(cat "$BUS_TOKEN_FILE") nats --server "$S" --connection-name admin $FIRST ${BUS_CA_FILE:+--tlsca "$BUS_CA_FILE"} "$@"; }`

Make every `nats` call through this function. It reads the token file each time, because the kubelet replaces the token.
The connection name is the user the signer checks the token against. `--tlsfirst` finishes the TLS handshake before
anything is sent.

## `consumer_of() {`

Prints a consumer's info, or nothing when the server answers that it does not exist (error 10014). Any other answer is
retried and then fails the Job. Do not use `nats consumer info` here: it cannot tell a missing consumer from a failed read,
and acting on a failed read removes consumers that are in use.

## `converge_stream() {`

Creates the stream, or edits it to the declared config, so that a changed age or replica count reaches a running bus. For a
change JetStream refuses in place, the Job fails with the server's reason and the command to run by hand.

Keep `limits` on a stream that several consumers read. The template's own comment says what `workqueue` and `interest`
would lose. `allow_direct` is on because `nats stream add` sets it by default.

## `converge_bucket() {`

A key-value bucket needs JetStream's own update request. `nats stream edit` asks a question about a bucket that `-f` does
not answer, and `nats kv edit` cannot keep rollups off (natscli 0.5.1). The CLI exits 0 whatever the answer, so the script
reads it: the config means applied, an error names a change that is refused, and anything else means the bus did not take
the request.

## `converge_consumer() {`

As for a stream. JetStream refuses to change where a consumer starts and its `max_waiting`. The server adds `_nats.*` keys to
the metadata, and an edit without them still succeeds.

## `declare_stream DLQ "dlq.>"`

For a subscriber outside the release that wants to set a message aside. The lakehouse publishes nothing here.

## `converge_stream MAINTENANCE_TASKS`

The queue holds one task for each subject and refuses a second, so a table is never queued twice (ADR 0198 §2).

`MAINTENANCE_SCHEDULES` holds when each task is next due. It is a stream of its own because a stream that holds schedules
may not refuse new messages. The server turns rollups on and `deny_purge` off for such a stream, whatever is declared. One
publish with `Nats-Rollup: all` therefore clears every schedule. The worker sets the audit's and the scan's again within 15
minutes, and the next audit queues each table.

The script reads the stream back because a server older than 2.12 ignores `allow_msg_schedules` and reports success, and
then no schedule ever fires.

## `printf '%s' '{"name":"KV_MAINTENANCE_CLAIMS",...}' > "$HOME/KV_MAINTENANCE_CLAIMS.json"`

A worker claims a table here before its pass and renews the claim with each heartbeat (ADR 0198). A claim expires one ack
wait after its last renewal. Without it, an acknowledgement that the network delayed could free a table's task while
another worker is still on that table. Rollups stay off, because with them one publish by a worker could clear every claim.

## `{{- if gt (mul 2 (int (required "maintenance.queue.heartbeatSeconds is required" $queue.heartbeatSeconds))) $ackWait }}`

JetStream gives a task to another worker when a heartbeat misses the ack wait, while the first may still be running. The
heartbeat must be at most half the ack wait, so that one late heartbeat does no harm.

## `converge_stream STORE_EVENTS`

Each write to a rask bucket, published by the store and read by maintenance (ADR 0198 §3). The duplicate window must cover
the store's own retries: RustFS 1.0.3 refuses a stream with a window under 274 s at its 30 s ack timeout.

The stream drops its oldest events at `maintenance.queue.storeEventsMaxBytes`, so that a long maintenance outage cannot
fill the disk it shares with the other streams. A lost event costs nothing but time, because a table's daily recheck finds
the change. An event is about 2 KB.

## `declare_stream CATALOG_CONTROL "catalog.control.>"`

Rendered with `catalog.controlEmit`. Every catalog replica must see every event, so each reads the stream by sequence and
no consumer is declared.

## `{{- range $consumers }}`

Both phases read `lance.busConsumers`, so the retire phase never removes a consumer the chart declares.

## `MARK='"rask.dev/release":"{{ $.Release.Name }}"'`

The declare phase puts this mark on each consumer. The retire phase removes a consumer only when it carries the mark and is
not declared. Others belong to subscribers outside the release. A stream is never removed, because it holds data.
