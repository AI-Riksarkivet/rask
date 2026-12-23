<script lang="ts">
	// In place of a page or a list that the catalog did not give. What it did not answer is asked for again by itself, and
	// what it refused is not.
	import * as Alert from '@ui-kit/core/alert';
	import { Button } from '@ui-kit/core/button';
	import { unconfirmed } from './api/client.ts';
	import { askAgain } from './ask-again.ts';
	import { failedInWords } from './failed-in-words.ts';

	let {
		what,
		failure,
		onretry,
	}: {
		/** What could not be read, to open a sentence: "The table". */
		what: string;
		failure: { status: number; detail?: string };
		/** Left out for a feed, which has a pace of its own. It must leave this on the screen until there is an answer. */
		onretry?: () => void;
	} = $props();

	const passing = $derived(failure.status === 429 || unconfirmed(failure));

	$effect(() => {
		if (!passing) return;
		return askAgain(() => onretry?.());
	});
</script>

<Alert.Root variant="destructive" size="sm" data-testid="read-failed">
	<Alert.Title>{what} could not be read: {failedInWords(failure)}.</Alert.Title>
	{#if onretry}
		<Alert.Description>
			<Button variant="secondary" size="sm" onclick={onretry}>Try again</Button>
		</Alert.Description>
	{/if}
</Alert.Root>
