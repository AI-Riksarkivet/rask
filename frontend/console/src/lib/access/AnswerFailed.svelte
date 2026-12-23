<script lang="ts">
	// Why the explorer has no answer.
	import * as Alert from '@ui-kit/core/alert';
	import { Button } from '@ui-kit/core/button';
	import { asSentence } from '#lib/sentence.ts';
	import { refusalReason } from './levels.ts';

	let { failure, onretry }: { failure: { status: number; detail: string }; onretry: () => void } =
		$props();

	// The catalog's own words tell what is wrong with a question it refuses.
	const why = $derived(
		failure.status === 400 || failure.status === 404
			? failure.detail
			: refusalReason(failure.status, failure.detail),
	);
</script>

<Alert.Root live="assertive" variant="destructive" size="sm">
	<Alert.Title>{asSentence(`This could not be answered: ${why}`)}</Alert.Title>
	<Alert.Description>
		<Button variant="secondary" size="xs" onclick={onretry}>Try again</Button>
	</Alert.Description>
</Alert.Root>
