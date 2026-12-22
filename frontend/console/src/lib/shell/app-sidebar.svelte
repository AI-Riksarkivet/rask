<script lang="ts">
	import * as Sidebar from '@ui-kit/core/sidebar';
	import PageNav from './page-nav.svelte';
	import type { Snippet } from 'svelte';
	import type { PageNav as PageNavConfig } from './nav-config.ts';

	// The sidebar: an optional header, the pages, and a footer that does not scroll.
	let {
		pathname = '',
		pageNav = null,
		header,
	}: { pathname?: string; pageNav?: PageNavConfig | null; header?: Snippet | undefined } = $props();
</script>

<Sidebar.Root
	collapsible="icon"
	mobileTitle="Pages"
	mobileDescription="The console's pages."
	mobileCloseLabel="Close pages"
>
	<!-- `contents` keeps the rows and the footer as items of the sidebar's flex column. -->
	{#if header}
		<Sidebar.Header>{@render header()}</Sidebar.Header>
	{/if}
	<nav aria-label="Pages" class="contents">
		<Sidebar.Content class="pt-2">
			<PageNav {pathname} nav={pageNav} />
		</Sidebar.Content>
		{#if pageNav?.footer}
			<!-- No padding here: the group inside has its own. -->
			<Sidebar.Footer class="p-0">
				<PageNav {pathname} nav={{ groups: [pageNav.footer] }} />
			</Sidebar.Footer>
		{/if}
	</nav>
	<Sidebar.Rail />
</Sidebar.Root>
