<script lang="ts">
	import type { Snippet } from 'svelte';
	import { MediaQuery } from 'svelte/reactivity';
	import * as Sidebar from '@ui-kit/core/sidebar';
	import { Separator } from '@ui-kit/core/separator';
	import AppSidebar from './app-sidebar.svelte';
	import NavbarUser from './navbar-user.svelte';
	import ActivityCenter from './activity-center.svelte';
	import SidePane from './side-pane.svelte';
	import { SidePaneState } from './side-pane-state.svelte.ts';
	import * as DropdownMenu from '@ui-kit/core/dropdown-menu';
	import { IsMobile, SHELL_COLLAPSE_BREAKPOINT } from '@ui-kit/core/sidebar';
	import * as Breadcrumb from '@ui-kit/core/breadcrumb';
	import { enter } from '@ui-kit/core/motion';
	import type { ActivityFeed, NavUser, PageNav, PagePane } from './nav-config.ts';
	import { pathCrumbs, type ShellCrumb } from './breadcrumb.ts';

	// The content fades in when a document loads. `keepVisible` fades the opacity only; with `visibility: hidden` screen
	// readers would miss the content until the animation ends.
	const contentEnter = enter({ y: 8, duration: 0.32, keepVisible: true });

	// The frame of every page: the sidebar, the top bar, an optional column beside the page, and the page.
	let {
		pathname = '',
		routeId = null,
		user = null,
		authEnabled = false,
		pageNav = null,
		pane = null,
		activity = null,
		pages = null,
		groups = null,
		trail = null,
		sidebarHeader,
		headerActions,
		onsignout,
		children,
	}: {
		pathname?: string;
		/** The route that matched, `page.route.id`; it tells the breadcrumb which segments are names. */
		routeId?: string | null;
		/** `null` when signed out, or when sign-in is off. */
		user?: NavUser | null;
		authEnabled?: boolean;
		onsignout?: (() => void) | undefined;
		pageNav?: PageNav | null;
		/** Not drawn where the sidebar is a sheet. */
		pane?: PagePane | null;
		/** `null` shows no bell. */
		activity?: ActivityFeed | null;
		/** The name of each path that has a page. A crumb without one is plain text; `null` links every crumb. */
		pages?: ReadonlyMap<string, string> | null;
		/** The names of paths without a page, such as `/admin`. */
		groups?: ReadonlyMap<string, string> | null;
		/** Replaces the breadcrumb made from the path. */
		trail?: ShellCrumb[] | null;
		sidebarHeader?: Snippet | undefined;
		/** Shown in the top bar, before the bell. */
		headerActions?: Snippet | undefined;
		children: Snippet;
	} = $props();

	// `/` has no segments, so its crumb is made here.
	const rootCrumb = $derived(
		pathname === '/' && pages?.has('/') ? [{ id: '', label: pages.get('/') ?? '', href: '/' }] : [],
	);
	const crumbs = $derived(
		trail ??
			[...rootCrumb, ...pathCrumbs(pathname, routeId)].map((crumb): ShellCrumb =>
				pages === null
					? { ...crumb, page: true }
					: {
							...crumb,
							label: pages.get(crumb.href) ?? groups?.get(crumb.href) ?? crumb.label,
							page: pages.has(crumb.href),
						},
			),
	);
	// The middle of a long trail folds into a menu.
	const narrow = new IsMobile(SHELL_COLLAPSE_BREAKPOINT);
	const folded = $derived(Breadcrumb.foldTrail(crumbs, narrow.current ? 2 : 4));
	const lastCrumbId = $derived(folded.tail.at(-1)?.id);
	const firstCrumbId = $derived(crumbs[0]?.id);

	const column = new SidePaneState();
	/** The width in pixels that the column and the page share. */
	let room = $state(0);

	// Below this width a page has too little room beside both the full menu and the column.
	const roomy = new MediaQuery('min-width: 1440px');
	/** Whether the reader opened or closed the menu; `null` until they do either. */
	let menuChosen = $state<boolean | null>(null);
	const menuOpen = $derived(menuChosen ?? (roomy.current || pane === null || !column.open));
	// The menu slides only when the reader moves it. Sliding by itself, as the column comes or goes, it would drag the
	// page along.
	const STILL = [
		'**:data-[slot=sidebar-gap]:transition-none',
		'**:data-[slot=sidebar-container]:transition-none',
		'**:data-[sidebar=group-label]:transition-none',
		'**:data-[sidebar=menu-button]:transition-[background-color]',
	];
</script>

{#snippet ancestor(crumb: ShellCrumb)}
	{#if crumb.page === false}
		<Breadcrumb.Text>{crumb.label}</Breadcrumb.Text>
	{:else}
		<Breadcrumb.Link href={crumb.href}>{crumb.label}</Breadcrumb.Link>
	{/if}
{/snippet}

<a
	href="#main-content"
	class="bg-background text-foreground focus-visible:ring-ring/50 sr-only z-50 rounded-md border px-3 py-2 text-sm focus:not-sr-only focus:fixed focus:top-2 focus:left-2 focus-visible:ring-3"
	onclick={(e) => {
		e.preventDefault();
		document.getElementById('main-content')?.focus();
	}}>Skip to content</a
>
<Sidebar.Provider
	bind:open={() => menuOpen, (next) => (menuChosen = next)}
	class={['h-svh overflow-hidden', menuChosen === null && STILL]}
>
	<AppSidebar {pathname} {pageNav} header={sidebarHeader} />
	<Sidebar.Inset class="flex min-w-0 flex-col overflow-hidden">
		<!-- Leave the header unpositioned: what it opens would otherwise be placed relative to it. -->
		<header class="border-border/60 flex h-12 min-w-0 shrink-0 items-center gap-2 border-b px-4">
			<Sidebar.Trigger class="text-muted-foreground hover:text-foreground -ml-1 shrink-0" />
			<Separator orientation="vertical" class="data-[orientation=vertical]:h-4" />
			<Breadcrumb.Root class="flex min-w-0 flex-1 items-center overflow-hidden">
				<Breadcrumb.List class="flex-nowrap">
					{#each folded.lead as crumb (crumb.id)}
						<Breadcrumb.Item class="shrink-0">{@render ancestor(crumb)}</Breadcrumb.Item>
					{/each}
					{#if folded.hidden.length > 0}
						<Breadcrumb.Separator />
						<Breadcrumb.Item class="shrink-0">
							<DropdownMenu.Root>
								<DropdownMenu.Trigger>
									{#snippet child({ props })}
										<Breadcrumb.Ellipsis {...props} />
									{/snippet}
								</DropdownMenu.Trigger>
								<DropdownMenu.Content class="min-w-40" side="bottom" align="start">
									{#each folded.hidden as crumb (crumb.id)}
										{#if crumb.page === false}
											<DropdownMenu.Item disabled>{crumb.label}</DropdownMenu.Item>
										{:else}
											<!-- The link is the menu item itself, so that Enter follows it. -->
											<DropdownMenu.Item>
												{#snippet child({ props })}
													<a {...props} href={crumb.href} class="{props['class']} truncate"
														>{crumb.label}</a
													>
												{/snippet}
											</DropdownMenu.Item>
										{/if}
									{/each}
								</DropdownMenu.Content>
							</DropdownMenu.Root>
						</Breadcrumb.Item>
					{/if}
					{#each folded.tail as crumb (crumb.id)}
						{#if crumb.id !== firstCrumbId}
							<Breadcrumb.Separator />
						{/if}
						<Breadcrumb.Item>
							{#if crumb.id === lastCrumbId}
								<Breadcrumb.Page>{crumb.label}</Breadcrumb.Page>
							{:else}
								<!-- `tail` holds the whole trail when it fits. -->
								{@render ancestor(crumb)}
							{/if}
						</Breadcrumb.Item>
					{/each}
				</Breadcrumb.List>
			</Breadcrumb.Root>
			<div class="ml-auto flex shrink-0 items-center">
				{@render headerActions?.()}
				{#if activity}
					<ActivityCenter
						entries={activity.entries}
						unread={activity.unread}
						onopen={activity.onopen}
						onclear={activity.onclear}
						principal={activity.principal}
					/>
				{/if}
				<NavbarUser {user} {authEnabled} {pathname} {onsignout} />
			</div>
		</header>
		<div class="flex min-h-0 min-w-0 flex-1" bind:clientWidth={room}>
			{#if pane && !narrow.current}
				<SidePane title={pane.title} {column} {room}>{@render pane.content()}</SidePane>
			{/if}
			<div
				id="main-content"
				tabindex="-1"
				class="flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden outline-none"
				{@attach contentEnter}
			>
				{@render children()}
			</div>
		</div>
	</Sidebar.Inset>
</Sidebar.Provider>
