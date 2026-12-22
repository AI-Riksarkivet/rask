<script lang="ts">
	// The fields of a maintenance policy, with Save and Cancel. The caller writes the policy and shows a refusal.

	import { Button } from '@ui-kit/core/button';
	import { Checkbox } from '@ui-kit/core/checkbox';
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

	const uid = $props.id();
	const NUMBER = 'h-7 w-32 font-mono text-[0.8125rem]';
	const LABEL = 'flex flex-col gap-1';
</script>

<div class="text-muted-foreground flex flex-wrap items-end gap-3 text-xs">
	<label class={LABEL}
		>retention days <Input
			class={NUMBER}
			type="number"
			min="1"
			bind:value={draft.retention_days}
			placeholder={draft.retain_versions == null ? 'estate default' : 'no age limit'}
		/></label
	>
	<label class={LABEL}
		>retain versions <Input
			class={NUMBER}
			type="number"
			min="1"
			aria-describedby="{uid}-versions"
			bind:value={draft.retain_versions}
			placeholder="—"
		/></label
	>
	<label class={LABEL}
		>maintain every (h) <Input
			class={NUMBER}
			type="number"
			min="1"
			bind:value={draft.interval}
			placeholder="every pass"
		/></label
	>
	<label class={LABEL}
		>target rows/fragment <Input
			class={NUMBER}
			type="number"
			min="1024"
			bind:value={draft.target}
			placeholder="Lance default"
		/></label
	>
	<label class="flex items-center gap-1.5"
		><Checkbox bind:checked={draft.enabled} /> maintenance enabled</label
	>
	<div class="flex gap-2">
		<Button size="sm" disabled={busy} onclick={onsave}>Save policy</Button>
		<Button variant="ghost" size="sm" onclick={oncancel}>Cancel</Button>
	</div>
	<p id="{uid}-versions" class="max-w-[62ch] basis-full text-[0.8125rem]">
		Retain versions without retention days keeps only that many of the newest versions, however
		recent the others are.
	</p>
	<p class="max-w-[62ch] basis-full text-[0.8125rem]">
		Empty a field to take its value out of the policy.
	</p>
</div>
