<script lang="ts">
	// An in-app link whose href `#lib/scope.ts` already resolved: a catalog object's or a project's page,
	// built with `resolve()` in the route-id form there, where the project in the URL is decided once.
	// Everything else an anchor takes passes through.
	import type { HTMLAnchorAttributes } from 'svelte/elements';

	let { href, children, ...rest }: HTMLAnchorAttributes & { href: string } = $props();
</script>

<!-- eslint-disable-next-line svelte/no-navigation-without-resolve -- an href #lib/scope.ts resolved -->
<a {href} {...rest}>{@render children?.()}</a>
