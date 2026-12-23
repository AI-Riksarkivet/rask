<script lang="ts">
	// The form of a maintenance policy. The caller writes the policy and shows a refusal.
	import { Button } from '@ui-kit/core/button';
	import { Checkbox } from '@ui-kit/core/checkbox';
	import * as Field from '@ui-kit/core/field';
	import { Input } from '@ui-kit/core/input';
	import type { PolicyDraft } from '#lib/policies.ts';

	let {
		draft = $bindable(),
		busy,
		onsave,
		oncancel,
	}: {
		draft: PolicyDraft;
		busy: boolean;
		onsave: () => void;
		oncancel: () => void;
	} = $props();
</script>

<form
	class="flex max-w-4xl flex-col gap-4"
	aria-label="Maintenance policy"
	onsubmit={(event) => {
		event.preventDefault();
		onsave();
	}}
>
	<Field.Group>
		<Field.Root
			label="Keep old versions for (days)"
			description="Empty: the estate’s default, or no age limit where only a number of versions is set."
		>
			{#snippet children(control)}
				<Input {...control} type="number" min="1" bind:value={draft.retention_days} />
			{/snippet}
		</Field.Root>
		<Field.Root
			label="Keep at least this many versions"
			description="Empty: only the days count. Set without days: only this many of the newest are kept, however recent the others are."
		>
			{#snippet children(control)}
				<Input {...control} type="number" min="1" bind:value={draft.retain_versions} />
			{/snippet}
		</Field.Root>
		<Field.Root label="Maintain at most every (hours)" description="Empty: on every pass.">
			{#snippet children(control)}
				<Input {...control} type="number" min="1" bind:value={draft.interval} />
			{/snippet}
		</Field.Root>
		<Field.Root label="Rows per fragment" description="Empty: Lance’s default.">
			{#snippet children(control)}
				<Input {...control} type="number" min="1024" bind:value={draft.target} />
			{/snippet}
		</Field.Root>
	</Field.Group>
	<label class="flex items-center gap-2 text-sm">
		<Checkbox bind:checked={draft.enabled} /> Maintenance on
	</label>
	<p class="text-muted-foreground text-sm">Empty a field to take its value out of the policy.</p>
	<div class="flex gap-2">
		<Button type="submit" disabled={busy}>Save policy</Button>
		<Button variant="ghost" onclick={oncancel}>Cancel</Button>
	</div>
</form>
