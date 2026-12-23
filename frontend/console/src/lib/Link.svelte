<script lang="ts" module>
	/** How a link in a line of quiet text looks. */
	export const TEXT_LINK = 'hover:text-foreground underline underline-offset-2';
</script>

<script lang="ts">
	// An in-app link whose href `#lib/scope.ts` already resolved.
	import type { HTMLAnchorAttributes } from 'svelte/elements';

	let { href, children, ...rest }: HTMLAnchorAttributes & { href: string } = $props();
</script>

<!-- eslint-disable-next-line svelte/no-navigation-without-resolve -- an href #lib/scope.ts resolved -->
<a {href} {...rest}>{@render children?.()}</a>
