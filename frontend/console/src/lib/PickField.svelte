<script lang="ts" module>
	/** One thing to pick. */
	export type PickRow = {
		value: string;
		label: string;
		/** Said beside the label. */
		detail?: string | undefined;
		/** What the catalog calls it, at the row's end. */
		code?: string | undefined;
	};
	export type PickGroup = { heading: string; rows: readonly PickRow[] };
</script>

<script lang="ts">
	// A field that opens a list to pick from. The text as typed can always be used, so that a key can be pasted.
	import * as Combobox from '@ui-kit/core/combobox';

	let {
		value = $bindable(''),
		typed = $bindable(''),
		label,
		shown,
		groups,
		noun,
		placeholder,
		searchPlaceholder,
		empty,
		loading = false,
		id,
	}: {
		value?: string;
		/** The text in the search field, which decides what the owner puts in `groups`. */
		typed?: string;
		label: string;
		/** What stands in the field for the value picked; empty for none. */
		shown: string;
		groups: readonly PickGroup[];
		noun: { one: string; other: string };
		placeholder: string;
		searchPlaceholder: string;
		/** Said when nothing is typed and nothing is offered. */
		empty: string;
		loading?: boolean;
		/** The field's id, by which a visible label names it. */
		id?: string;
	} = $props();

	let open = $state(false);

	const text = $derived(typed.trim());
	const offered = $derived(groups.filter((group) => group.rows.length > 0));

	function choose(next: string): void {
		value = next;
		typed = '';
		open = false;
	}
</script>

<Combobox.Root bind:open>
	<Combobox.Trigger
		{id}
		aria-label={label}
		title={value || undefined}
		class={['w-full', { 'font-mono': shown !== '' && shown === value }]}
	>
		{#if shown}{shown}{:else}<span class="text-muted-foreground font-sans">{placeholder}</span>{/if}
	</Combobox.Trigger>
	<Combobox.Content shouldFilter={false} label={`${label}: search`} {noun} class="min-w-80">
		<Combobox.Input bind:value={typed} placeholder={searchPlaceholder} />
		{#if loading}
			<Combobox.Loading>Searching…</Combobox.Loading>
		{:else if text === '' && offered.length === 0}
			<Combobox.Empty>{empty}</Combobox.Empty>
		{/if}
		<Combobox.List>
			{#each offered as group (group.heading)}
				<Combobox.Group heading={group.heading}>
					{#each group.rows as row (row.value)}
						<!-- One value can stand in two groups, and a row's own must be unique. -->
						<Combobox.Item
							value={`${group.heading}:${row.value}`}
							onSelect={() => choose(row.value)}
						>
							<span>{row.label}</span>
							{#if row.detail}<span class="text-muted-foreground">{row.detail}</span>{/if}
							{#if row.code}
								<span class="text-muted-foreground ms-auto font-mono text-xs">{row.code}</span>
							{/if}
						</Combobox.Item>
					{/each}
				</Combobox.Group>
			{/each}
			{#if text !== ''}
				<Combobox.Item value={`typed:${text}`} onSelect={() => choose(text)}>
					Use <span class="font-mono">{text}</span>
				</Combobox.Item>
			{/if}
		</Combobox.List>
	</Combobox.Content>
</Combobox.Root>
