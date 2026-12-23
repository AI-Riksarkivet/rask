<script lang="ts" generics="T">
	// Asks before a write that takes something away. The caller says in `children` what stops working and what stays.
	import type { Snippet } from 'svelte';
	import { AlertDialog } from '@ui-kit/core/alert-dialog';
	import { buttonVariants } from '@ui-kit/core/button';
	import { unlessBusy } from './unless-busy.ts';

	let {
		about = $bindable(),
		title,
		actionLabel,
		busy,
		onconfirm,
		children,
	}: {
		/** What the question is about. It is asked while this is set. */
		about: T | null;
		title: (about: T) => string;
		actionLabel: (about: T) => string;
		busy: boolean;
		/** Makes the write. The question closes once it is answered, so the caller shows the outcome on its page. */
		onconfirm: (about: T) => Promise<void>;
		children: Snippet<[T]>;
	} = $props();

	let last: T | null = null;
	/** `about`, or its last value, which the dialog still shows while it closes. */
	const shown = $derived.by(() => {
		if (about !== null) last = about;
		return last;
	});

	async function confirm(): Promise<void> {
		if (busy || about === null) return;
		try {
			await onconfirm(about);
		} finally {
			about = null;
		}
	}
</script>

{#if shown !== null}
	<AlertDialog.Root
		bind:open={
			() => about !== null,
			unlessBusy(
				() => busy,
				(open) => {
					if (!open) about = null;
				},
			)
		}
	>
		<AlertDialog.Content>
			<AlertDialog.Title>{title(shown)}</AlertDialog.Title>
			<AlertDialog.Description>{@render children(shown)}</AlertDialog.Description>
			<div class="flex justify-end gap-2">
				<AlertDialog.Cancel disabled={busy}>Cancel</AlertDialog.Cancel>
				<AlertDialog.Action
					class={buttonVariants({ variant: 'destructive' })}
					disabled={busy}
					onclick={confirm}>{actionLabel(shown)}</AlertDialog.Action
				>
			</div>
		</AlertDialog.Content>
	</AlertDialog.Root>
{/if}
