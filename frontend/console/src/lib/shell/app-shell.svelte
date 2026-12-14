<script lang="ts">
	import type { Snippet } from 'svelte';
	import * as Sidebar from '@riksarkivet/ui/sidebar';
	import { Separator } from '@riksarkivet/ui/separator';
	import AppSidebar from './app-sidebar.svelte';
	import NavbarUser from './navbar-user.svelte';
	import ActivityCenter from './activity-center.svelte';
	import * as DropdownMenu from '@riksarkivet/ui/dropdown-menu';
	import { IsMobile, SHELL_COLLAPSE_BREAKPOINT } from '@riksarkivet/ui/sidebar';
	import * as Breadcrumb from '@riksarkivet/ui/breadcrumb';
	import { enter } from '@riksarkivet/ui/motion';
	import type { ActivityFeed, NavUser, PageNav } from './nav-config.ts';
	import { pathCrumbs, type ShellCrumb } from './breadcrumb.ts';

	// The content settles in once, when the shell MOUNTS: a fresh document load, so the page rises
	// and fades in instead of snapping after a hard navigation. Only the content area moves; soft
	// navigations do not remount the shell, so it does not replay on every click (those keep the
	// root layout's view transition). `keepVisible` fades opacity alone, so the content stays in the
	// accessibility tree from the first frame (a `visibility: hidden` fade would hide it until the
	// tween ends, and for good while a page's clock stands still); the tween starts on mount, before
	// the first paint, and clears its transform so nothing lingers as a containing block for portaled
	// children. Reduced motion: no tween.
	const contentEnter = enter({ y: 8, duration: 0.32, keepVisible: true });

	// The application shell: the console's one navigation, a sidebar of every page's routes,
	// beside a content inset headed by one slim row — the rail's toggle, the breadcrumb, the bell and
	// the account menu. `pathname` and `routeId` come from the app's `$app/state` and drive the
	// breadcrumb and the rail's active row.
	let {
		pathname = '',
		routeId = null,
		// No fabricated default: a page that passes no `user` renders the signed-out states, never an
		// account named after the product.
		user = null,
		authEnabled = false,
		pageNav = null,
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
		/** The route `pathname` matched (`$app/state`'s `page.route.id`): the breadcrumb prints the
		 *  segments it declares as parameters (catalog names) exactly as written. */
		routeId?: string | null;
		/** `null` = no resolved identity: signed out on an auth-on stack, or auth off entirely. */
		user?: NavUser | null;
		authEnabled?: boolean;
		/** What the account menu's Sign out does. The app owns the session, so the act is the app's. */
		onsignout?: (() => void) | undefined;
		/** The sidebar's routes; null renders an empty rail. */
		pageNav?: PageNav | null;
		/** The reader's activity for the bell (see `ActivityFeed`). The shell never stores it; `null`
		 *  renders no bell at all. */
		activity?: ActivityFeed | null;
		/** Every path that is a page of its own, with the name the sidebar gives it. A crumb on one of
		 *  them reads that name and links there; a crumb on a path that is no page (`/admin`, a group)
		 *  is plain text. Null: every crumb is a link with its route word. */
		pages?: ReadonlyMap<string, string> | null;
		/** The paths that name a group of pages (`/admin`), with the sidebar group's name: their
		 *  crumb is plain text in that name. */
		groups?: ReadonlyMap<string, string> | null;
		/** The page's own breadcrumb, when the app knows a truer one than the URL: a project's page or
		 *  a catalog object's path, each ancestor a link to its page. Null: the trail is the route's path. */
		trail?: ShellCrumb[] | null;
		/** Drawn at the top of the sidebar, above its rows: the app's switcher of what the rail shows. */
		sidebarHeader?: Snippet | undefined;
		/** Drawn in the top bar before the bell: the app's own actions there. */
		headerActions?: Snippet | undefined;
		children: Snippet;
	} = $props();

	// The breadcrumb is the route's own trail: every path segment is a crumb, a project's page reads
	// Projects then the project.
	// The root path has no segment, so its one crumb is its page's name when the app names it.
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
	// A deep path does not fit a narrow row, so the MIDDLE of the trail folds behind an ellipsis menu
	// rather than squeezing every crumb into illegibility — and the current page, the one crumb worth
	// keeping, is never the thing that disappears. Same breakpoint the rest of the shell folds on.
	const narrow = new IsMobile(SHELL_COLLAPSE_BREAKPOINT);
	const folded = $derived(Breadcrumb.foldTrail(crumbs, narrow.current ? 2 : 4));
	// Every crumb but the last is a link back up its own path; the last IS the current page, so it
	// renders as text and carries aria-current instead.
	const lastCrumbId = $derived(folded.tail.at(-1)?.id);
	// A separator goes BETWEEN crumbs, so the first one has none.
	const firstCrumbId = $derived(crumbs[0]?.id);

	// Bound, so the trigger and cmd/ctrl+b open and close the rail.
	let sidebarOpen = $state(true);
</script>

{#snippet ancestor(crumb: ShellCrumb)}
	{#if crumb.page === false}
		<!-- A path that is no page of its own (a group such as Estate): naming it places the reader,
		     linking it would send them somewhere else. -->
		<Breadcrumb.Text>{crumb.label}</Breadcrumb.Text>
	{:else}
		<Breadcrumb.Link href={crumb.href}>{crumb.label}</Breadcrumb.Link>
	{/if}
{/snippet}

<!-- The first stop on every page: past the sidebar's rows straight to the page's own content. -->
<a
	href="#main-content"
	class="bg-background text-foreground focus-visible:ring-ring/50 sr-only z-50 rounded-md border px-3 py-2 text-sm focus:not-sr-only focus:fixed focus:top-2 focus:left-2 focus-visible:ring-3"
	onclick={(e) => {
		e.preventDefault();
		document.getElementById('main-content')?.focus();
	}}>Skip to content</a
>
<Sidebar.Provider bind:open={sidebarOpen} class="h-svh overflow-hidden">
	<!-- The one navigation, on every page. -->
	<AppSidebar {pathname} {pageNav} header={sidebarHeader} />
	<Sidebar.Inset class="flex min-w-0 flex-col overflow-hidden">
		<!-- STATIC on purpose: a positioned header becomes the containing block of whatever chrome it
		     opens. A page whose content paints over chrome lowers itself (the workbench's dock isolates
		     its own stacking context); the shell is never raised. -->
		<header class="border-border/60 flex h-12 min-w-0 shrink-0 items-center gap-2 border-b px-4">
			<Sidebar.Trigger class="text-muted-foreground hover:text-foreground -ml-1 shrink-0" />
			<Separator orientation="vertical" class="data-[orientation=vertical]:h-4" />
			<!-- The breadcrumb takes the row's free width; a trail too long to fit folds its MIDDLE
			     behind the ellipsis menu (`foldTrail`) instead of shrinking the current page. -->
			<Breadcrumb.Root class="flex min-w-0 flex-1 items-center overflow-hidden">
				<Breadcrumb.List class="flex-nowrap">
					{#each folded.lead as crumb (crumb.id)}
						<Breadcrumb.Item class="shrink-0">{@render ancestor(crumb)}</Breadcrumb.Item>
					{/each}
					{#if folded.hidden.length > 0}
						<!-- The folded middle: an affordance, not a deletion — every skipped ancestor is one
						     click away, so the trail stays navigable at any width. -->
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
											<!-- The anchor IS the menu item, so one element takes focus and the Enter. -->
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
								<!-- An ancestor: `foldTrail` puts the whole trail in `tail` when it fits. -->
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
		<div
			id="main-content"
			tabindex="-1"
			class="flex min-h-0 w-full min-w-0 flex-1 flex-col overflow-hidden outline-none"
			{@attach contentEnter}
		>
			{@render children()}
		</div>
	</Sidebar.Inset>
</Sidebar.Provider>
