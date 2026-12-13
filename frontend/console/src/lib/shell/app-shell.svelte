<script lang="ts">
	import type { Snippet } from 'svelte';
	import * as Sidebar from '@riksarkivet/ui/sidebar';
	import { Separator } from '@riksarkivet/ui/separator';
	import AppSidebar from './app-sidebar.svelte';
	import NavbarUser from './navbar-user.svelte';
	import ActivityCenter from './activity-center.svelte';
	import { Button } from '@riksarkivet/ui/button';
	import * as DropdownMenu from '@riksarkivet/ui/dropdown-menu';
	import { IsMobile, SHELL_COLLAPSE_BREAKPOINT } from '@riksarkivet/ui/sidebar';
	import { ChevronRight, MoreHorizontal } from '@lucide/svelte';
	import { gsap } from 'gsap';
	import type { ActivityFeed, NavUser, PageNav } from './nav-config.ts';
	import { collapseCrumbs, pathCrumbs, type ShellCrumb } from './breadcrumb.ts';

	// Subtle content settle-in. Runs once when the shell MOUNTS — i.e. on a fresh
	// document load, which is every full-page landing — so the page gently
	// rises + fades in instead of snapping after the hard nav. Only the content area
	// animates; the sidebar/shell stay put. In-app soft navs don't remount the shell, so
	// this does NOT replay on every click (kept subtle, not annoying); those keep each
	// app's onNavigate view transition. browser-only: the wrapper starts at opacity:0 (CSS
	// below) so the first paint never shows content pre-animation (no flash); GSAP fades
	// it in and clears the transform so nothing lingers (no containing block for fixed/
	// portaled children). Reduced-motion: no animation, just reveal.
	function contentEnter(el: HTMLElement) {
		if (window.matchMedia('(prefers-reduced-motion: reduce)').matches) {
			el.style.opacity = '1';
			return;
		}
		const tween = gsap.fromTo(
			el,
			{ y: 8 },
			{ opacity: 1, y: 0, duration: 0.32, ease: 'power2.out', clearProps: 'transform' },
		);
		return () => tween.kill();
	}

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
	const folded = $derived(collapseCrumbs(crumbs, narrow.current ? 2 : 4));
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
		<!-- A path that is no page of its own (a group such as Catalog): naming it places the reader,
		     linking it would send them somewhere else. -->
		<span class="text-muted-foreground truncate" data-slot="breadcrumb-group">{crumb.label}</span>
	{:else}
		<a
			href={crumb.href}
			class="text-muted-foreground hover:text-foreground focus-visible:ring-ring/50 truncate rounded-sm transition-colors outline-none focus-visible:ring-3"
			>{crumb.label}</a
		>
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
			     behind the ellipsis menu (`collapseCrumbs`) instead of shrinking the current page. -->
			<nav aria-label="Breadcrumb" class="flex min-w-0 flex-1 items-center overflow-hidden text-sm">
				<ol class="flex min-w-0 items-center gap-1.5">
					{#each folded.lead as crumb (crumb.id)}
						<li class="flex min-w-0 shrink-0 items-center gap-1.5">
							{@render ancestor(crumb)}
						</li>
					{/each}
					{#if folded.hidden.length > 0}
						<!-- The folded middle: an affordance, not a deletion — every skipped ancestor is one
					     click away, so the trail stays navigable at any width. -->
						<li class="flex shrink-0 items-center gap-1.5">
							<ChevronRight class="text-muted-foreground/40 size-3.5 shrink-0" />
							<DropdownMenu.Root>
								<DropdownMenu.Trigger>
									{#snippet child({ props })}
										<Button
											{...props}
											variant="ghost"
											size="icon-xs"
											data-slot="breadcrumb-ellipsis"
											aria-label="Show hidden breadcrumbs"
											class="text-muted-foreground size-5"
										>
											<MoreHorizontal class="size-3.5" />
										</Button>
									{/snippet}
								</DropdownMenu.Trigger>
								<DropdownMenu.Content class="min-w-40 rounded-lg" side="bottom" align="start">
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
						</li>
					{/if}
					{#each folded.tail as crumb (crumb.id)}
						<li class="flex min-w-0 items-center gap-1.5">
							{#if crumb.id !== firstCrumbId}
								<ChevronRight class="text-muted-foreground/40 size-3.5 shrink-0" />
							{/if}
							{#if crumb.id === lastCrumbId}
								<span
									aria-current="page"
									class="text-foreground truncate font-medium"
									data-slot="breadcrumb-page">{crumb.label}</span
								>
							{:else}
								<!-- An ancestor: `collapseCrumbs` puts the whole trail in `tail` when it fits. -->
								{@render ancestor(crumb)}
							{/if}
						</li>
					{/each}
				</ol>
			</nav>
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
			class="content-enter flex min-h-0 w-full min-w-0 flex-1 flex-col overflow-hidden outline-none"
			{@attach contentEnter}
		>
			{@render children()}
		</div>
	</Sidebar.Inset>
</Sidebar.Provider>

<style>
	/* Start hidden so a fresh-document first paint never shows content before the GSAP
	   contentEnter fades it in (no flash). The app renders in the browser only, so an
	   initial opacity:0 is safe; GSAP sets inline opacity:1 once it runs, which
	   overrides this. Reduced-motion users get it visible immediately. */
	.content-enter {
		opacity: 0;
	}
	@media (prefers-reduced-motion: reduce) {
		.content-enter {
			opacity: 1;
		}
	}
</style>
