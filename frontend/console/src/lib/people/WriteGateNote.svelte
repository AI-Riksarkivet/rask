<script lang="ts">
	// The one line a page prints where its write controls would be when the catalog did not answer what
	// the reader may do there: no control is offered on a verdict nobody read, and the reader is told
	// why, rather than shown a page that looks read-only by design.
	import type { Gate } from '#lib/remote/my-permissions.svelte.ts';

	let { gates }: { gates: readonly Gate[] } = $props();

	const reason = $derived.by(() => {
		for (const gate of gates) if (gate.state === 'unanswered') return gate.reason;
		return null;
	});
</script>

{#if reason !== null}
	<p class="text-muted-foreground text-xs" role="status" data-testid="permissions-unanswered">
		What you may change here could not be read ({reason}), so no write control is offered.
	</p>
{/if}
