<script lang="ts">
	// Says why a page's write controls are missing when the catalog did not answer what the reader may do.
	import * as Alert from '@ui-kit/core/alert';
	import type { Gate } from '#lib/remote/my-permissions.svelte.ts';

	let { gates }: { gates: readonly Gate[] } = $props();

	const reason = $derived.by(() => {
		for (const gate of gates) if (gate.state === 'unanswered') return gate.reason;
		return null;
	});
</script>

{#if reason !== null}
	<Alert.Root variant="info" size="sm" data-testid="permissions-unanswered">
		<Alert.Title>
			What you may change here could not be read ({reason}), so no write control is offered.
		</Alert.Title>
	</Alert.Root>
{/if}
