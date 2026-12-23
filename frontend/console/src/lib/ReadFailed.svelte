<script lang="ts">
	// In place of a page or a list that the catalog did not give.
	import * as Alert from '@ui-kit/core/alert';
	import { Button } from '@ui-kit/core/button';
	import { failedInWords } from './failed-in-words.ts';

	let {
		what,
		failure,
		onretry,
	}: {
		/** What could not be read, to open a sentence: "The table". */
		what: string;
		failure: { status: number; detail?: string };
		/** Left out for a feed, which asks again by itself unless it was refused. */
		onretry?: () => void;
	} = $props();
</script>

<Alert.Root variant="destructive" size="sm" data-testid="read-failed">
	<Alert.Title>{what} could not be read: {failedInWords(failure)}.</Alert.Title>
	{#if onretry}
		<Alert.Description>
			<Button variant="secondary" size="sm" onclick={onretry}>Try again</Button>
		</Alert.Description>
	{/if}
</Alert.Root>
