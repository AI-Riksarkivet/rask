<script lang="ts" module>
	export type SettingsItem<Key extends string> = {
		key: Key;
		title: string;
		description: string;
		/** It takes something away, so it stands last and apart. */
		danger?: boolean;
	};
</script>

<script lang="ts" generics="Key extends string">
	// The Settings button at the right of a page's head. Each item of its menu opens a side panel, which asks before
	// something typed is lost.
	import { beforeNavigate, goto } from '$app/navigation';
	import type { Snippet } from 'svelte';
	import { Settings } from '@lucide/svelte';
	import { Button } from '@ui-kit/core/button';
	import * as DropdownMenu from '@ui-kit/core/dropdown-menu';
	import * as Sheet from '@ui-kit/core/sheet';
	import ConfirmWrite from '#lib/ConfirmWrite.svelte';
	import { openForms } from './open-forms.ts';

	let {
		of,
		items,
		children,
	}: {
		/** What the page is about: `table`. */
		of: string;
		/** Those the reader may use; without one there is no button. */
		items: readonly SettingsItem<Key>[];
		/** The panel of an item. */
		children: Snippet<[Key]>;
	} = $props();

	let section = $state<Key | null>(null);
	const shown = $derived(items.find(({ key }) => key === section));
	let panel = $state<HTMLElement | null>(null);

	const forms = openForms();
	/** Goes where the reader was going when they were asked. */
	let leaving = $state<(() => void) | null>(null);

	function setOpen(open: boolean): void {
		if (open || forms.busy()) return;
		if (forms.typed()) leaving = () => {};
		else section = null;
	}

	beforeNavigate((going) => {
		// A `goto` is a form's own, after its write.
		if (section === null || going.type === 'goto' || forms.busy() || !forms.typed()) return;
		going.cancel();
		// The browser asks before it closes the page or loads it again.
		if (going.type === 'leave' || going.to === null) return;
		const { url } = going.to;
		leaving = () => {
			if (going.type === 'popstate') history.go(going.delta);
			// eslint-disable-next-line svelte/no-navigation-without-resolve -- the address of the link that was pressed
			else void goto(url);
		};
	});
</script>

{#if items.length > 0}
	<DropdownMenu.Root>
		<DropdownMenu.Trigger>
			{#snippet child({ props })}
				<Button {...props} variant="secondary" size="sm" data-testid="{of}-settings">
					<Settings aria-hidden="true" /> Settings
				</Button>
			{/snippet}
		</DropdownMenu.Trigger>
		<DropdownMenu.Content align="end" class="min-w-56">
			<DropdownMenu.Label class="first-letter:uppercase">{of} settings</DropdownMenu.Label>
			{#each items as { key, title, danger } (key)}
				{#if danger && items.length > 1}<DropdownMenu.Separator />{/if}
				<DropdownMenu.Item
					onSelect={() => (section = key)}
					class={danger ? 'text-destructive-ink' : undefined}>{title}…</DropdownMenu.Item
				>
			{/each}
		</DropdownMenu.Content>
	</DropdownMenu.Root>
{/if}

<Sheet.Root bind:open={() => shown !== undefined, setOpen}>
	<Sheet.Content
		bind:ref={panel}
		side="right"
		class="w-full overflow-y-auto outline-none data-[side=right]:sm:max-w-2xl"
		onOpenAutoFocus={(event) => {
			// What a panel offers can come once the catalog has answered, so its first control at opening can be the one that
			// takes something away.
			if (!shown?.danger) return;
			event.preventDefault();
			panel?.focus();
		}}
	>
		{#if shown}
			<Sheet.Header>
				<Sheet.Title>{shown.title}</Sheet.Title>
				<Sheet.Description>{shown.description}</Sheet.Description>
			</Sheet.Header>
			<div class="px-4 pb-6" data-testid="settings-panel">{@render children(shown.key)}</div>
		{/if}
	</Sheet.Content>
</Sheet.Root>

<ConfirmWrite
	bind:about={leaving}
	title={() => 'Leave without saving?'}
	actionLabel={() => 'Leave'}
	busy={false}
	onconfirm={async (leave) => {
		section = null;
		leave();
	}}
>
	What you typed here is not saved.
</ConfirmWrite>
