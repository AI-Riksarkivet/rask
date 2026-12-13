<script lang="ts">
	// One rendered principal, wherever the console shows one: its name, and its key behind a control
	// that copies it. A person's name is what the catalog's names door answers the reader (batched for
	// the page, `#lib/remote/principal-names.svelte.ts`); a machine's is its ServiceAccount's or client's,
	// read off its key; anything else, and a person whose name is not the reader's to see, shows its key.
	// The key is what every door takes back, so it is what the copy writes and what the title holds.
	// A name authorizes nothing: it is for reading.
	import type { ClassValue } from 'svelte/elements';
	import { CopyButton } from '@riksarkivet/ui/copy-button';
	import { principalKey } from '../principal.ts';
	import { principalLabel } from '#lib/remote/principal-names.svelte.ts';

	let {
		value,
		fallback = 'system',
		truncate = false,
		class: className = undefined,
	}: {
		/** The raw subject — a principal key, a stored `user:<id>`, a userset, or `null` for a
		 *  system/unattributed action. */
		value: string | null | undefined;
		/** What to render when there is no subject at all. `system` reads correctly for control events. */
		fallback?: string;
		/** One line, cut with an ellipsis where the room ends, for a list that scans by row; the whole key
		 *  is still in its title and what the copy control writes. */
		truncate?: boolean;
		/** Classes for the root, in clsx form. A parent's scoped class never reaches a child's element,
		 *  so a caller styles a subject with utilities. */
		class?: ClassValue;
	} = $props();

	const key = $derived(value ? principalKey(value) : null);
	const label = $derived(key === null ? null : principalLabel(key));
	const shown = $derived(label?.text ?? fallback);
	const named = $derived(key !== null && shown !== key);
	const title = $derived(label?.title ?? (truncate ? shown : undefined));
</script>

<span data-slot="subject" data-key={key} class={['subject', { truncate, named }, className]}>
	<span class="id" {title}>{shown}</span>
	{#if key}
		<CopyButton value={key} label={key} class="nodrag" />
	{/if}
</span>

<style>
	.subject {
		display: inline-flex;
		align-items: center;
		gap: 2px;
		min-width: 0;
		max-width: 100%;
		vertical-align: middle;
	}
	.id {
		font-family: ui-monospace, monospace;
		overflow-wrap: anywhere;
		user-select: all;
	}
	/* A name is words, not an identifier: it reads in the page's own face. */
	.named .id {
		font-family: inherit;
		user-select: text;
	}
	.truncate .id {
		min-width: 0;
		overflow: hidden;
		text-overflow: ellipsis;
		white-space: nowrap;
	}
</style>
