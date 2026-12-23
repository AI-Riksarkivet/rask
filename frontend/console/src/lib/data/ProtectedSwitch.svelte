<script lang="ts">
	// The switch that protects a table, a namespace or a warehouse. Clearing the protection needs the name typed.
	import * as Alert from '@ui-kit/core/alert';
	import * as Field from '@ui-kit/core/field';
	import { Switch } from '@ui-kit/core/switch';
	import { Subject } from '#lib/access/identity/index.ts';
	import { ConfirmByName } from '@ui-kit/core/confirm-by-name';
	import { failedInWords } from '#lib/failed-in-words.ts';
	import { formInPanel } from '#lib/settings/open-forms.ts';
	import type { ProtectionOf } from './protection.svelte.ts';

	let {
		protection,
		kind,
		name,
		path,
		stops,
		may,
	}: {
		protection: ProtectionOf;
		/** `table`. */
		kind: string;
		/** Typed to clear the protection. */
		name: string;
		/** The whole of its name. */
		path: string;
		/** What it stops, after "nobody can": `rename, deregister or drop`. */
		stops: string;
		/** Whether the reader may change it. */
		may: boolean;
	} = $props();

	const read = $derived(protection.read);
	formInPanel({ typed: () => false, busy: () => protection.busy });
</script>

<div class="flex flex-col gap-1.5" data-testid="{kind}-protection">
	<Field.Root label="Protected" inline>
		{#snippet children(control)}
			<Switch
				{...control}
				bind:checked={() => protection.on, (next) => protection.press(next)}
				disabled={protection.busy || read?.ok !== true || !may}
			/>
		{/snippet}
	</Field.Root>
	<p class="text-muted-foreground text-sm">
		{#if read === undefined}
			Reading whether the {kind} is protected…
		{:else if !read.ok}
			Whether the {kind} is protected could not be read: {failedInWords(read)}.
		{:else if protection.on}
			{#if protection.by !== null}
				<Subject value={protection.by} class="text-foreground" /> protected it.
			{/if}
			Nobody can {stops} it until the protection is cleared.
		{:else}
			While it is on, nobody can {stops} the {kind}.
		{/if}
	</p>
	{#if protection.problem && !protection.clearing}
		<Alert.Root live="assertive" variant="destructive" size="sm"
			><Alert.Title>{protection.problem}</Alert.Title></Alert.Root
		>
	{/if}
</div>

<ConfirmByName
	bind:open={() => protection.clearing, (open) => (protection.clearing = open)}
	title="Clear the protection of {name}"
	{name}
	actionLabel="Clear protection"
	busy={protection.busy}
	error={protection.problem}
	onconfirm={() => protection.set(false)}
>
	Whoever may {stops} <strong>{path}</strong> can then do so.
</ConfirmByName>
