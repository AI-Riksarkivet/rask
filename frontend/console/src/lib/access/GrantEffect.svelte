<script lang="ts">
	// The grant dialog's "Effect" box: asks the store what a grant would change, and writes nothing. Key it by
	// the grant it describes, or an answer outlives its question.
	import * as Alert from '@ui-kit/core/alert';
	import { Button } from '@ui-kit/core/button';
	import { simulate } from '../remote/access.api';

	type Props = {
		user: string;
		relation: string;
		object: string | null;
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
		if (!subject || !rel || !object || !ready) return;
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

<div class="border-border flex flex-col gap-2 rounded-md border p-2">
	<div class="flex items-center justify-between gap-2">
		<span class="text-[0.8125rem]">Effect</span>
		<Button
			size="sm"
			variant="outline"
			disabled={previewing || !ready || !user.trim() || !relation.trim()}
			onclick={runPreview}
		>
			{previewing ? 'Checking…' : 'Simulate'}
		</Button>
	</div>
	{#if previewFailed}
		<Alert.Root variant="warning" size="sm">
			<Alert.Title>
				Could not simulate — the store did not answer. Granting anyway is still possible; its effect
				is simply unknown.
			</Alert.Title>
		</Alert.Root>
	{:else if preview === null}
		<p class="text-muted-foreground text-[0.8125rem]">
			Ask the store what this would change, without writing it.
		</p>
	{:else if preview.baseline}
		<Alert.Root variant="warning" size="sm" role="status">
			<Alert.Title>No change.</Alert.Title>
			<Alert.Description>
				This subject already holds <span class="font-mono">{relation}</span> here — inherited, not stored.
				The tuple would be redundant.
			</Alert.Description>
		</Alert.Root>
	{:else if preview.allowed}
		<Alert.Root variant="success" size="sm">
			<Alert.Title>Grants access.</Alert.Title>
			<Alert.Description>
				Currently denied; after this write <span class="font-mono">{relation}</span> resolves.
			</Alert.Description>
		</Alert.Root>
	{:else}
		<Alert.Root variant="destructive" size="sm" role="status">
			<Alert.Title>Would not take effect.</Alert.Title>
			<Alert.Description>
				Even with this tuple the permission still does not resolve — the model excludes it, or
				something else is required.
			</Alert.Description>
		</Alert.Root>
	{/if}
</div>
