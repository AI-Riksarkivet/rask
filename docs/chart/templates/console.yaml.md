# chart/templates/console.yaml

## `{{- if .Values.console.enabled }}`

The console is a single-page app with no backend (ADR 0193). Its image holds the static build and `serve.ts`, the server
that sends it. The browser signs in, keeps its tokens in memory and calls `/api/*` on the same origin with its own token,
which each service checks.

With `console.enabled: false` nothing below is rendered.

## `{{- $config := dict "signIn" false -}}`

The `config.json` the browser starts from. It holds no secret. With `auth.enabled` it names the issuer, the console's
public client and the scopes.

The chart adds two scopes to `console.oidc.scopes`, so that no value can leave them out. The first is the lakehouse's
audience, without which every service refuses the token. The second is `federated:id`, added when `auth.oidc.connectors`
names Dex connectors, because a token without that claim is refused then.

With `auth.enabled` off it is `{"signIn": false}` and the console sends no token. The pod carries a checksum of the file,
so a change restarts it.

## `automountServiceAccountToken: false`

The console's server calls nothing, so its account mounts no token and holds no grant. It has an account of its own so
that a grant to the namespace's `default` does not reach it.

## `- { name: PORT, value: {{ .Values.console.port | quote }} }`

`serve.ts` sends each file as the brotli or gzip copy the build wrote beside it, where the request accepts one, so the
Gateway need not compress the console. It listens on `PORT`, which the image sets to 3000. The Service and the probes use `console.port`, so the server
is told it too.

## `command: ["bun", "-e", "await Bun.sleep(...)"]`

The pause gives the Gateway time to stop sending requests before the server stops. The image has no `sleep` or shell, so
`bun` does it.

## `{{- if .Values.route.enabled }}`

The route sends `/` to the console on the same Gateway and hostnames as the APIs, so the browser needs no CORS. The
Gateway picks the longest matching prefix, so `/api/*` routes win. An `/api/*` path that no route names reaches
`serve.ts`, which answers 404.
