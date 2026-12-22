<script lang="ts">
	import { ChevronRight } from '@lucide/svelte';
	import * as Collapsible from '@ui-kit/core/collapsible';
	import * as Sidebar from '@ui-kit/core/sidebar';
	import { useSidebar } from '@ui-kit/core/sidebar';
	import { mergeProps } from 'bits-ui';
	import type { Snippet } from 'svelte';
	import type { PageNav, PageNavGroup, PageNavLeaf } from './nav-config.ts';

	// The sidebar's rows, in groups.
	let { pathname = '', nav = null }: { pathname?: string; nav?: PageNav | null } = $props();

	const sidebar = useSidebar();

	/** By label, the groups that the reader opened or closed. */
	let chosen = $state<Record<string, boolean>>({});

	function groupOpen(group: PageNavGroup, p: string): boolean {
		// Collapsed to icons, the sidebar hides the headings, so a closed group could not be opened again.
		if (sidebar.state === 'collapsed') return true;
		const choice = group.label === undefined ? undefined : chosen[group.label];
		return choice ?? (!group.defaultCollapsed || holdsActive(group.items, p));
	}

	function holdsActive(items: PageNavLeaf[], p: string): boolean {
		return items.some((i) => isActive(i, p));
	}

	/** Why rows are disabled, each reason once; they are printed under the group. */
	function refusals(items: PageNavLeaf[]): string[] {
		return [...new Set(items.flatMap((i) => (i.unavailable ? [i.unavailable] : [])))];
	}

	const uid = $props.id();
	const noteId = (group: number, reason: number) => `${uid}-refusal-${group}-${reason}`;

	function picked(): void {
		if (sidebar.isMobile) sidebar.setOpenMobile(false);
	}

	function isActive(leaf: PageNavLeaf, p: string): boolean {
		return leaf.match(p) || (leaf.children?.some((c) => c.match(p)) ?? false);
	}
</script>

{#snippet leafLink(
	leaf: PageNavLeaf,
	props: Record<string, unknown>,
	describedBy: string | undefined,
)}
	{#if leaf.unavailable}
		<!-- A link with `aria-disabled` could still be followed. -->
		<span
			{...props}
			aria-disabled="true"
			aria-describedby={describedBy}
			class="cursor-not-allowed opacity-50 {(props['class'] as string) ?? ''}"
		>
			{#if leaf.icon}
				<leaf.icon />
			{/if}
			<span>{leaf.title}</span>
		</span>
	{:else}
		<a href={leaf.href} {...mergeProps(props, { onclick: picked })}>
			{#if leaf.icon}
				<leaf.icon />
			{/if}
			<span>{leaf.title}</span>
		</a>
	{/if}
{/snippet}

{#snippet beneath(title: string, content: Snippet)}
	<Collapsible.Root open class="group/below">
		<Collapsible.Trigger>
			{#snippet child({ props })}
				<Sidebar.MenuAction {...props} aria-label={title}>
					<ChevronRight
						class="transition-transform duration-(--duration-fast) ease-(--ease-ui-out) group-data-[state=open]/below:rotate-90"
						aria-hidden="true"
					/>
				</Sidebar.MenuAction>
			{/snippet}
		</Collapsible.Trigger>
		<!-- Folded, the content is taken out and not only hidden, so that it starts anew when it is unfolded. -->
		<Collapsible.Content forceMount>
			{#snippet child({ props, open })}
				{#if open}
					<div {...props} class="py-0.5 ps-2 pe-1">{@render content()}</div>
				{/if}
			{/snippet}
		</Collapsible.Content>
	</Collapsible.Root>
{/snippet}

{#snippet rows(items: PageNavLeaf[], groupIndex: number)}
	{@const notes = refusals(items)}
	<Sidebar.Menu>
		{#each items as leaf (leaf.title)}
			{@const describedBy = leaf.unavailable
				? noteId(groupIndex, notes.indexOf(leaf.unavailable))
				: undefined}
			<Sidebar.MenuItem>
				<Sidebar.MenuButton
					tooltipContent={leaf.unavailable ? `${leaf.title}: ${leaf.unavailable}` : leaf.title}
					isActive={isActive(leaf, pathname)}
				>
					{#snippet child({ props })}
						{@render leafLink(leaf, props, describedBy)}
					{/snippet}
				</Sidebar.MenuButton>
				{#if leaf.below && sidebar.isMobile}
					{@render beneath(leaf.title, leaf.below)}
				{/if}
				{#if leaf.children?.length && !leaf.unavailable}
					<Collapsible.Root open={isActive(leaf, pathname)}>
						<Collapsible.Content>
							<Sidebar.MenuSub>
								{#each leaf.children as sub (sub.title)}
									<Sidebar.MenuSubItem>
										<Sidebar.MenuSubButton isActive={sub.match(pathname)}>
											{#snippet child({ props })}
												{@render leafLink(sub, props, undefined)}
											{/snippet}
										</Sidebar.MenuSubButton>
									</Sidebar.MenuSubItem>
								{/each}
							</Sidebar.MenuSub>
						</Collapsible.Content>
					</Collapsible.Root>
				{/if}
			</Sidebar.MenuItem>
		{/each}
	</Sidebar.Menu>
	{#each notes as note, index (note)}
		<!-- Collapsed to icons, the row's tooltip says this instead. -->
		<p
			id={noteId(groupIndex, index)}
			data-slot="sidebar-refusal"
			class="text-sidebar-foreground/70 px-2 pt-1 text-xs group-data-[collapsible=icon]:hidden"
		>
			{note}
		</p>
	{/each}
{/snippet}

{#if nav}
	{#each nav.groups as group, index (group.label ?? `rows-${index}`)}
		{#if group.label === undefined}
			<Sidebar.Group>
				<Sidebar.GroupContent>
					{@render rows(group.items, index)}
				</Sidebar.GroupContent>
			</Sidebar.Group>
		{:else}
			{@const label = group.label}
			{@const open = groupOpen(group, pathname)}
			<!-- Marks the heading of a closed group that holds the current page. -->
			{@const marked = !open && holdsActive(group.items, pathname)}
			<Collapsible.Root
				{open}
				onOpenChange={(next) => (chosen[label] = next)}
				class="group/collapsible"
			>
				<Sidebar.Group>
					<Sidebar.GroupLabel>
						{#snippet child({ props })}
							<Collapsible.Trigger
								{...mergeProps(props, {
									'data-active': marked,
									class:
										'data-[active=true]:text-sidebar-accent-foreground data-[active=true]:font-semibold',
								})}
							>
								{label}
								{#if marked}
									<span class="bg-sidebar-primary ms-1.5 size-1.5 rounded-full" aria-hidden="true"
									></span>
									<span class="sr-only">, holds the current page</span>
								{/if}
								<ChevronRight
									class="ms-auto transition-transform duration-(--duration-fast) ease-(--ease-ui-out) group-data-[state=open]/collapsible:rotate-90"
								/>
							</Collapsible.Trigger>
						{/snippet}
					</Sidebar.GroupLabel>
					<Collapsible.Content>
						<Sidebar.GroupContent>
							{@render rows(group.items, index)}
						</Sidebar.GroupContent>
					</Collapsible.Content>
				</Sidebar.Group>
			</Collapsible.Root>
		{/if}
	{/each}
{/if}
