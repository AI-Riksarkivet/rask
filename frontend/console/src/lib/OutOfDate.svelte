<script lang="ts">
	// Says that the console may show what is no longer true, while the catalog does not answer a read made again, or that
	// some of the reader's rights could not be read, and asks again by itself. An ended session has its own notice.
	import * as Alert from '@ui-kit/core/alert';
	import { Button } from '@ui-kit/core/button';
	import { askAgain } from './ask-again.ts';
	import { auth } from './auth.svelte.ts';
	import { unanswered } from './reads.svelte.ts';
	import { unanswered as unansweredRights } from './remote/my-permissions.svelte.ts';

	const rights = $derived(unansweredRights());
	const waiting = $derived([...unanswered, ...rights]);
	const shown = $derived(waiting.length > 0 && !auth.ended);

	$effect(() => {
		if (!shown) return;
		return askAgain(() => {
			for (const read of waiting) read.touch();
		});
	});

	/** Only while the reader's own press is out, because a screen reader reads the button out as it changes. */
	let reading = $state(false);

	async function readAgain(): Promise<void> {
		reading = true;
		await Promise.allSettled(waiting.map((read) => read.refresh()));
		reading = false;
	}
</script>

{#if shown}
	<div class="px-6 pt-4">
		<Alert.Root variant="warning" size="sm" live="polite" data-testid="out-of-date">
			<Alert.Title>
				{#if unanswered.size > 0}
					The catalog could not be read again, so what you see may be out of date.
				{/if}
				{#if rights.length > 0}
					Some of your rights could not be read, so actions you are allowed may be missing here.
				{/if}
			</Alert.Title>
			<Alert.Description>
				<Button variant="secondary" size="sm" disabled={reading} onclick={readAgain}>
					{reading ? 'Reading…' : 'Try again'}
				</Button>
			</Alert.Description>
		</Alert.Root>
	</div>
{/if}
