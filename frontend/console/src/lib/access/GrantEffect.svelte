<script lang="ts">
	// Asks the store what a grant would change, and writes nothing. Key it by the grant it is about, or an answer
	// outlives its question.
	import * as Alert from '@ui-kit/core/alert';
	import { Button } from '@ui-kit/core/button';
	import { simulate } from '../remote/access.api';

	type Props = {
		user: string;
		relation: string;
		object: string;
		/** Whether the grant carries what its condition needs. */
		ready: boolean;
	};

	let { user, relation, object, ready }: Props = $props();

	/** The answer with the grant, and without it (`baseline`). */
	let preview = $state<{ allowed: boolean; baseline: boolean } | null>(null);
	let previewing = $state(false);
	let previewFailed = $state(false);

	async function runPreview(): Promise<void> {
		const subject = user.trim();
		const rel = relation.trim();
		if (!subject || !rel || !ready) return;
		previewing = true;
		preview = null;
		previewFailed = false;
		try {
			const res = await simulate({
				user: subject,
				relation: rel,
				object,
				hypothetical: [{ user: subject, relation: rel, object }],
			});
			if (!res.ok) {
				previewFailed = true;
				return;
			}
			preview = { allowed: res.data.allowed, baseline: res.data.baseline };
		} catch (err) {
			console.error(`simulate transport failure: ${String(err)}`);
			previewFailed = true;
		} finally {
			previewing = false;
		}
	}
</script>

<div class="flex flex-col gap-2 rounded-lg border p-3">
	<div class="flex items-center justify-between gap-2">
		<span class="text-muted-foreground text-sm">What this grant changes</span>
		<Button
			size="sm"
			variant="secondary"
			disabled={previewing || !ready || !user.trim() || !relation.trim()}
			onclick={runPreview}
		>
			{previewing ? 'Asking…' : 'Try it first'}
		</Button>
	</div>
	{#if previewFailed}
		<Alert.Root variant="warning" size="sm">
			<Alert.Title>This could not be tried, because the store did not answer.</Alert.Title>
		</Alert.Root>
	{:else if preview?.baseline}
		<Alert.Root variant="warning" size="sm" role="status">
			<Alert.Title>Nothing: they hold this here already.</Alert.Title>
		</Alert.Root>
	{:else if preview?.allowed}
		<Alert.Root variant="success" size="sm">
			<Alert.Title>They do not hold this now, and the grant gives it to them.</Alert.Title>
		</Alert.Root>
	{:else if preview}
		<Alert.Root variant="destructive" size="sm" role="status">
			<Alert.Title>Nothing: even with this grant the model does not let them have it.</Alert.Title>
		</Alert.Root>
	{/if}
</div>
