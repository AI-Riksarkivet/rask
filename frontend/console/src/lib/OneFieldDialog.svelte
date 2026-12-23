<script lang="ts">
	// A dialog that changes one text. Mount it to open it; it starts from `initial` each time.
	import { untrack } from 'svelte';
	import * as Alert from '@ui-kit/core/alert';
	import { Button } from '@ui-kit/core/button';
	import { Dialog } from '@ui-kit/core/dialog';
	import * as Field from '@ui-kit/core/field';
	import { Input } from '@ui-kit/core/input';
	import { unlessBusy } from './unless-busy.ts';

	let {
		title,
		explanation,
		label,
		initial,
		required = false,
		maxlength,
		action,
		save,
		onclose,
	}: {
		title: string;
		explanation: string;
		label: string;
		initial: string;
		required?: boolean;
		maxlength?: number;
		action: string;
		/** Makes the change with the trimmed text, and answers why it failed or `null`. */
		save: (text: string) => Promise<string | null>;
		/** After a change, and when the reader leaves without one. */
		onclose: () => void;
	} = $props();

	let text = $state(untrack(() => initial));
	let busy = $state(false);
	let problem = $state<string | null>(null);
	const wanted = $derived(text.trim());
	const ready = $derived(!busy && wanted !== initial && !(required && wanted === ''));

	async function submit(): Promise<void> {
		if (!ready) return;
		busy = true;
		problem = null;
		try {
			problem = await save(wanted);
			if (problem === null) onclose();
		} finally {
			busy = false;
		}
	}
</script>

<Dialog.Root
	bind:open={
		() => true,
		unlessBusy(
			() => busy,
			(open) => {
				if (!open) onclose();
			},
		)
	}
>
	<Dialog.Content>
		<Dialog.Title>{title}</Dialog.Title>
		<Dialog.Description>{explanation}</Dialog.Description>
		<form
			class="flex flex-col gap-4"
			onsubmit={(event) => {
				event.preventDefault();
				void submit();
			}}
		>
			<Field.Root {label}>
				{#snippet children(control)}
					<Input {...control} autocomplete="off" {maxlength} bind:value={text} />
				{/snippet}
			</Field.Root>
			{#if problem}
				<Alert.Root live="assertive" variant="destructive" size="sm"
					><Alert.Title>{problem}</Alert.Title></Alert.Root
				>
			{/if}
			<div class="flex justify-end gap-2">
				<Button type="button" variant="ghost" disabled={busy} onclick={onclose}>Cancel</Button>
				<Button type="submit" disabled={!ready}>{action}</Button>
			</div>
		</form>
	</Dialog.Content>
</Dialog.Root>
