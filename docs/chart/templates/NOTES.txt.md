# chart/templates/NOTES.txt

## `{{- $root := . }}`

`dex`, `auth` and `networkPolicy` are read through `with`, so these notes leave out the lines of one the values drop.

Do not write `| default <number>` here or in any template: Helm's `default` also replaces an explicit 0. Use `hasKey` with
`ternary`.

## `{{- if .Values.route.enabled }}`

The address shown is the first of `route.hostnames`, or the Gateway's own when the routes name no host. The chart does not
know the Gateway's address, so the banner names the Gateway from `route.parentRefs`.
