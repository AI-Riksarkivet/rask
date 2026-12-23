<script lang="ts">
	// A page's tab strip; the page draws the active panel. A page that keeps the tab in its URL passes `onselect` and
	// does not bind `active`: binding it and writing the URL from an effect can lose a `?tab=` link on entry.
	import * as Tabs from '@ui-kit/core/tabs';
	import { capitalised } from '#lib/capitalised.ts';

	let {
		tabs,
		active = $bindable(),
		onselect,
	}: { tabs: string[]; active: string; onselect?: (tab: string) => void } = $props();
</script>

<Tabs.Root
	class="mb-4"
	value={active}
	onValueChange={(tab) => (onselect ? onselect(tab) : (active = tab))}
>
	<Tabs.List>
		{#each tabs as t (t)}
			<Tabs.Trigger value={t}>{capitalised(t)}</Tabs.Trigger>
		{/each}
	</Tabs.List>
</Tabs.Root>
