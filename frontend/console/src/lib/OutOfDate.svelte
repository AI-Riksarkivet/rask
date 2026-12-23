<script lang="ts">
	// Says that the console may show what is no longer true, while the catalog does not answer a read made again, and makes
	// it again by itself. An ended session has its own notice.
	import * as Alert from '@ui-kit/core/alert';
	import { Button } from '@ui-kit/core/button';
	import { auth } from './auth.svelte.ts';
	import { unanswered } from './reads.svelte.ts';

	/** The first wait before the reads are made again. Each one after it is twice as long, up to the longest. */
	const FIRST_WAIT_MS = 2000;
	const LONGEST_WAIT_MS = 30_000;

	const shown = $derived(unanswered.size > 0 && !auth.ended);

	$effect(() => {
		if (!shown) return;
		let wait = FIRST_WAIT_MS;
		let timer = setTimeout(function again() {
			for (const read of unanswered) read.touch();
			wait = Math.min(wait * 2, LONGEST_WAIT_MS);
			timer = setTimeout(again, wait);
		}, wait);
		return () => clearTimeout(timer);
	});

	/** Only while the reader's own press is out, because a screen reader reads the button out as it changes. */
	let reading = $state(false);

	async function readAgain(): Promise<void> {
		reading = true;
		await Promise.allSettled([...unanswered].map((read) => read.refresh()));
		reading = false;
	}
</script>

{#if shown}
	<div class="px-6 pt-4">
		<Alert.Root variant="warning" size="sm" live="polite" data-testid="out-of-date">
			<Alert.Title>
				The catalog could not be read again, so what you see may be out of date.
			</Alert.Title>
			<Alert.Description>
				<Button variant="secondary" size="sm" disabled={reading} onclick={readAgain}>
					{reading ? 'Reading…' : 'Try again'}
				</Button>
			</Alert.Description>
		</Alert.Root>
	</div>
{/if}
