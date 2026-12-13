<script lang="ts">
	// Who a member or an assignment is about: a principal key typed or pasted, or, for a reader the
	// catalog lets search its principal directory (whoever may grant), one found by name, email or key.
	// The value is always the key the doors take; a found principal fills it. A search the catalog
	// refuses offers nothing and leaves typing as it is.
	import { Input } from '@riksarkivet/ui/input';
	import { Button } from '@riksarkivet/ui/button';
	import { searchPrincipals } from '#lib/remote/people.api.ts';

	let {
		value = $bindable(''),
		label,
		searchable,
	}: {
		/** The principal key (or userset) the form sends. */
		value?: string;
		/** The field's accessible name. */
		label: string;
		/** Whether to offer the directory: the reader may grant here. */
		searchable: boolean;
	} = $props();

	/** The text searched, settled a moment after typing stops, so a word typed asks once. */
	let term = $state('');
	let timer: ReturnType<typeof setTimeout> | undefined;

	function typed(next: string): void {
		value = next;
		clearTimeout(timer);
		const text = next.trim();
		timer = setTimeout(() => (term = text.length >= 2 ? text : ''), 250);
	}

	// The read and its answer are two deriveds: state a derived creates is not tracked by that same
	// derived, so one that created the read and read its answer would never see the answer land.
	const search = $derived(searchable && term !== '' ? searchPrincipals(term) : null);
	const found = $derived(search?.current);
	const hits = $derived(found?.ok ? found.data.filter((p) => p.principal !== value.trim()) : []);

	function choose(key: string): void {
		clearTimeout(timer);
		value = key;
		term = '';
	}
</script>

<span class="flex min-w-0 flex-[1_1_260px] flex-col gap-1" data-slot="principal-field">
	<Input
		class="font-mono text-xs"
		placeholder={searchable ? 'name, email or principal key' : 'principal key, like dex~08a8684b…'}
		aria-label={label}
		bind:value={() => value, typed}
	/>
	{#if hits.length > 0}
		<ul class="m-0 flex list-none flex-col gap-0.5 p-0" aria-label="Principals found">
			{#each hits as hit (hit.principal)}
				<li>
					<Button
						variant="ghost"
						size="xs"
						class="h-auto justify-start gap-2 py-0.5 text-left"
						onclick={() => choose(hit.principal)}
					>
						<span>{hit.display_name ?? hit.principal}</span>
						{#if hit.email}<span class="text-muted-foreground">{hit.email}</span>{/if}
						<span class="text-muted-foreground font-mono">{hit.principal}</span>
					</Button>
				</li>
			{/each}
		</ul>
	{/if}
</span>
