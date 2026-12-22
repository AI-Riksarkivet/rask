<script lang="ts">
	// An in-app link whose href `#lib/scope.ts` already resolved.
	import type { HTMLAnchorAttributes } from 'svelte/elements';

	let { href, children, ...rest }: HTMLAnchorAttributes & { href: string } = $props();
</script>

<!-- eslint-disable-next-line svelte/no-navigation-without-resolve -- an href #lib/scope.ts resolved -->
<a {href} {...rest}>{@render children?.()}</a>
