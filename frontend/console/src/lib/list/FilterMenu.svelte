<script lang="ts">
	// The filters of a list behind one button, with what is picked beside it, each pick removable. Adapted from Baby UI's
	// `filter-menu` (Apache-2.0) onto the design system's own parts.
	import { ChevronDown, ListFilter, X } from '@lucide/svelte';
	import { Badge } from '@ui-kit/core/badge';
	import { Button } from '@ui-kit/core/button';
	import { Checkbox } from '@ui-kit/core/checkbox';
	import * as Collapsible from '@ui-kit/core/collapsible';
	import * as Popover from '@ui-kit/core/popover';
	import type { Filter } from './filters.ts';
	import type { ListView } from './list-view.svelte.ts';

	let { view, filters }: { view: ListView; filters: readonly Filter[] } = $props();

	/** Each with its picks. One that nothing listed has any more, from an old link, can still be taken away. */
	const offered = $derived(
		filters.map((filter) => {
			const picked = view.picks(filter.name);
			const gone = picked.filter((value) => !filter.options.some((o) => o.value === value));
			return {
				...filter,
				picked,
				options: [...filter.options, ...gone.map((value) => ({ value, label: value }))],
			};
		}),
	);
	const chips = $derived(
		offered.flatMap(({ name, label, options, picked }) =>
			options
				.filter(({ value }) => picked.includes(value))
				.map((option) => ({ name, value: option.value, text: `${label}: ${option.label}` })),
		),
	);

	function toggle(name: string, value: string, on: boolean): void {
		const others = view.picks(name).filter((picked) => picked !== value);
		view.pick({ [name]: on ? [...others, value] : others });
	}
	const clear = (): void => view.pick(Object.fromEntries(filters.map(({ name }) => [name, []])));
</script>

<Popover.Root>
	<Popover.Trigger>
		{#snippet child({ props })}
			<Button {...props} variant="secondary"><ListFilter aria-hidden="true" /> Filter</Button>
		{/snippet}
	</Popover.Trigger>
	<Popover.Content
		align="start"
		class="max-h-96 overflow-y-auto p-1.5"
		role="dialog"
		aria-label="Filter"
	>
		{#each offered as { name, label, options, picked } (name)}
			<Collapsible.Root open>
				<Collapsible.Trigger
					class="group hover:bg-muted focus-visible:ring-ring flex w-full items-center gap-2 rounded-md px-2.5 py-1.5 text-sm outline-none focus-visible:ring-2"
				>
					<span class="min-w-0 flex-1 text-start">{label}</span>
					{#if picked.length > 0}<Badge variant="secondary">{picked.length} picked</Badge>{/if}
					<ChevronDown
						size={14}
						class="text-muted-foreground transition-transform group-data-[state=open]:rotate-180"
						aria-hidden="true"
					/>
				</Collapsible.Trigger>
				<Collapsible.Content>
					<div class="flex flex-col gap-1.5 px-2.5 pt-1 pb-2.5" role="group" aria-label={label}>
						{#each options as option (option.value)}
							<label class="flex items-center gap-2 text-sm">
								<Checkbox
									bind:checked={
										() => picked.includes(option.value), (on) => toggle(name, option.value, on)
									}
								/>
								<span class="min-w-0 [overflow-wrap:anywhere]">{option.label}</span>
							</label>
						{:else}
							<p class="text-muted-foreground m-0 text-sm">Nothing here to filter by.</p>
						{/each}
					</div>
				</Collapsible.Content>
			</Collapsible.Root>
		{/each}
	</Popover.Content>
</Popover.Root>
{#if chips.length > 0}
	<ul class="m-0 flex list-none flex-wrap items-center gap-1.5 p-0" aria-label="Filters">
		{#each chips as { name, value, text } (`${name}:${value}`)}
			<li class="flex">
				<Badge variant="secondary" class="gap-1 pr-1">
					{text}
					<button
						type="button"
						class="text-muted-foreground hover:text-foreground focus-visible:ring-ring grid size-4 place-items-center rounded-full outline-none focus-visible:ring-2"
						aria-label="Remove {text}"
						onclick={() => toggle(name, value, false)}><X size={12} aria-hidden="true" /></button
					>
				</Badge>
			</li>
		{/each}
	</ul>
	{#if chips.length > 1}<Button variant="ghost" size="sm" onclick={clear}>Clear all</Button>{/if}
{/if}
