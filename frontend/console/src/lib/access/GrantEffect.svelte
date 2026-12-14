<script lang="ts">
	// The grant dialog's "Effect" box: ASSERT BEFORE YOU GRANT. Nothing is written: the store evaluates
	// the tuple as a hypothesis and answers with the delta. Offered rather than forced, because a
	// required round trip before every write turns a two-field dialog into a wizard. The dialog keys
	// this box by the grant it describes, so an answer never outlives the inputs it was asked about.
	import * as Alert from '@riksarkivet/ui/alert';
	import { Button } from '@riksarkivet/ui/button';
	import { simulate } from '../remote/access.api';

	type Props = {
		user: string;
		relation: string;
		object: string | null;
		/** Whether the grant carries what its condition needs; the store is not asked otherwise. */
		ready: boolean;
	};

	let { user, relation, object, ready }: Props = $props();

	/**
	 * What the proposed grant would actually change, answered by the store BEFORE anything is written.
	 *
	 * `allowed` on its own is unusable here: a grant that unlocks access and a grant that changes
	 * nothing both come back true. Only the delta against `baseline` separates them, and "this grant is
	 * a no-op" turns out to be the more common finding — a concentric model means the subject often
	 * already holds the access by inheritance, and granting again just adds a tuple somebody must later
	 * reason about when revoking.
	 */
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
			// The question is deliberately about the RELATION BEING GRANTED, on the object in hand —
			// "would writing this tuple make this true" — rather than some derived `can_*` the dialog
			// would have to guess at.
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
			// A rejected remote call is a transport failure, not a verdict — the dialog says so.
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
		<!-- The finding people least expect: in a concentric model the subject often already
		     holds the access by inheritance, so the grant adds a tuple that changes nothing and
		     that someone must later reason about when revoking. -->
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
