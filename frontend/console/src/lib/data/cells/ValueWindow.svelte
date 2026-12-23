<script lang="ts" module>
	export type OpenedValue = {
		/** Its column and its row. */
		about: string;
		/** Its column's type, in a few words. */
		type: string;
		/** All of it. */
		text: string;
		code: boolean;
		/** What opened it, where the focus goes back to. */
		from: HTMLElement;
	};
</script>

<script lang="ts">
	// A value that is too long for its cell, in full.
	import * as CodeBlock from '@ui-kit/core/code-block';
	import { Button } from '@ui-kit/core/button';
	import { CopyButton } from '@ui-kit/core/copy-button';
	import { Dialog } from '@ui-kit/core/dialog';
	import { X } from '@lucide/svelte';
	import { lastOf } from '#lib/last-of.svelte.ts';

	let { opened = $bindable() }: { opened: OpenedValue | null } = $props();

	const held = lastOf(() => opened);
	const shown = $derived(held());
</script>

<Dialog.Root
	bind:open={
		() => opened !== null,
		(open) => {
			if (!open) opened = null;
		}
	}
>
	<Dialog.Content
		class="max-h-[calc(100vh-4rem)] max-w-3xl grid-rows-[auto_minmax(0,1fr)] gap-4 p-5"
		data-testid="value-window"
		onCloseAutoFocus={(event) => {
			// Bits UI 2.18.1 gives the focus back in the page's own window alone, and a panel can have one of its own.
			event.preventDefault();
			shown?.from.focus();
		}}
	>
		{#if shown !== null}
			<div class="flex items-start gap-2">
				<div class="mr-auto min-w-0">
					<Dialog.Title class="truncate">{shown.about}</Dialog.Title>
					<Dialog.Description>{shown.type}</Dialog.Description>
				</div>
				<CopyButton value={shown.text} label="the value" />
				<Button variant="ghost" size="icon-sm" aria-label="Close" onclick={() => (opened = null)}
					><X aria-hidden="true" /></Button
				>
			</div>
			{#if shown.code}
				<CodeBlock.Root class="min-h-0 overflow-auto">
					<CodeBlock.Content code={shown.text} wrap aria-label={shown.about} />
				</CodeBlock.Root>
			{:else}
				<!-- A region that scrolls is reached by the keyboard. -->
				<!-- svelte-ignore a11y_no_noninteractive_tabindex -->
				<div
					role="region"
					aria-label={shown.about}
					tabindex="0"
					class="min-h-0 overflow-auto rounded-md border p-4 text-sm [overflow-wrap:anywhere] whitespace-pre-wrap"
				>
					{shown.text}
				</div>
			{/if}
		{/if}
	</Dialog.Content>
</Dialog.Root>
