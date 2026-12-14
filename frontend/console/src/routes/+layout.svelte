<script lang="ts">
	import '../app.css';
	import { onNavigate } from '$app/navigation';
	import { page } from '$app/state';
	import { appearance } from '@riksarkivet/ui/appearance';
	import { APPEARANCE } from '#lib/appearance-options.ts';
	import { Toaster } from '@riksarkivet/ui/toast';
	import { AppShell } from '#lib/shell/index.ts';
	import SessionEndedNotice from '#lib/session/SessionEndedNotice.svelte';
	import { intoOpenModal } from '#lib/session/into-open-modal.ts';
	import type { Snippet } from 'svelte';
	import { auth, expired, login, logout, renew } from '#lib/auth.svelte.ts';
	import { activity } from '#lib/activity.svelte.ts';
	import { areaOf, consoleSidebar, GROUP_NAMES, PAGE_NAMES } from '#lib/nav.ts';
	import { catalogTrail } from '#lib/catalog-trail.ts';
	import { ancestorReads } from '#lib/pages/ancestors.ts';
	import { missingObject } from '#lib/pages/missing-object.svelte.ts';
	import { isEstateAdmin } from '#lib/estate-admin.ts';
	import { fetchServedWarehouses, fetchWarehouses } from '#lib/data/remote/warehouses.api.ts';
	import { estateWarehouseIds } from '#lib/data/project-of.ts';
	import ProjectSwitcher from '#lib/sidebar/ProjectSwitcher.svelte';
	import ProjectTree from '#lib/sidebar/ProjectTree.svelte';
	import TablePalette from '#lib/search/TablePalette.svelte';
	import { Subject } from '#lib/access/identity/index.ts';
	import type { LayoutData } from './$types';

	let { children, data }: { children: Snippet; data: LayoutData } = $props();

	/** The open project: the URL's, and nothing else (ADR 0236). */
	const project = $derived(page.params.project ?? null);

	// The warehouses no project owns (the estate's own): those the root listing answers and the
	// registry holds no record of. Read for an estate admin alone, the only reader the Estate group
	// offers them to.
	const estateReads = $derived(
		isEstateAdmin(data.me)
			? { served: fetchServedWarehouses(), registered: fetchWarehouses() }
			: null,
	);
	const estateWarehouses = $derived(
		estateWarehouseIds(estateReads?.served.current, estateReads?.registered.current) ?? [],
	);

	// The one navigation: the open project's pages, the estate's rows (disabled for anyone but an
	// estate admin) and the workbench (`#lib/nav.ts`).
	const pageNav = $derived(
		consoleSidebar(data.me, project, { warehouses: warehouseTree, estateWarehouses }),
	);

	// The theme and mode: the store takes over from the boot script `app.html` loads, with the same
	// options (`#lib/appearance-options.ts`), and the returned cleanup stops it.
	$effect(() => appearance.start(APPEARANCE));

	// The WORKBENCH must fill a SIZED flex item rather than scroll inside an auto-height one: a dock
	// lays its grid out in PIXELS, so inside the plain `overflow-y-auto` wrapper it would size to
	// nothing and hand its scrolling to the page. Panels own their own overflow.
	const canvasArea = $derived(areaOf(page.url.pathname) === 'workbench');

	// A token that reaches its expiry unrenewed (the renewal a minute earlier did not land) is renewed
	// here once more; where it cannot be, `renew` marks the session ended and the notice below offers to
	// sign in again. Nothing redirects on a timer: a page the person is typing into stays theirs.
	$effect(() => {
		const session = auth.session;
		if (!session || session.expiresAt === 0) return;
		const wait = Math.max(session.expiresAt * 1000 - Date.now(), 0);
		const timer = setTimeout(() => {
			if (auth.session && expired(auth.session)) void renew();
		}, wait);
		return () => clearTimeout(timer);
	});

	const signInAgain = () => void login(page.url.pathname + page.url.search);

	// Signing out: forget the reader's activity log, drop the in-memory session, end the issuer's.
	const signOut = () => {
		activity.forget();
		void logout();
	};

	// The navbar's bell (the shell's ActivityCenter, mounted by AppShell): the outcome of every write
	// this console sent for the reader, kept in their browser (`#lib/activity.svelte.ts`). The shell
	// renders it and calls back when the panel opens and when the reader clears the log.
	const activityFeed = $derived({
		entries: activity.entries,
		unread: activity.unread,
		onopen: () => activity.markRead(),
		onclear: () => activity.clear(),
		principal: activityPrincipal,
	});

	// Animate soft navs via the View Transitions API.
	onNavigate((navigation) => {
		if (!document.startViewTransition) return;
		return new Promise((resolve) => {
			document.startViewTransition(async () => {
				resolve();
				await navigation.complete;
			});
		});
	});
	// On a missing or hidden object's page, the breadcrumb links only the ancestors the catalog answered: one it
	// did not (or has not yet) is plain text, so the trail never sends the reader to a second "no such object".
	// The reads and their answers are separate deriveds: a derived does not track the state of a read it created.
	const ancestorChecks = $derived(
		missingObject.current === null
			? null
			: ancestorReads(
					missingObject.current.scope,
					missingObject.current.kind,
					missingObject.current.id,
				),
	);
	const trail = $derived.by(() => {
		const crumbs = catalogTrail(page.route.id, page.params);
		if (crumbs === null || ancestorChecks === null) return crumbs;
		const exists = new Map(ancestorChecks.map((a) => [a.href, a.read.current?.ok === true]));
		return crumbs.map((crumb) =>
			exists.has(crumb.href)
				? { ...crumb, page: crumb.page && exists.get(crumb.href) === true }
				: crumb,
		);
	});
</script>

<Toaster />

{#snippet warehouseTree()}
	{#if project !== null}
		<ProjectTree
			{project}
			active={/^\/projects\/\[project\]\/(warehouses|namespaces|tables)\//.test(
				page.route.id ?? '',
			)}
		/>
	{/if}
{/snippet}

{#snippet activityPrincipal(key: string)}
	<Subject value={key} />
{/snippet}

{#snippet palette()}
	<TablePalette scope={project} />
{/snippet}

{#snippet switcher()}
	<ProjectSwitcher me={data.me} {project} />
{/snippet}

<AppShell
	pathname={page.url.pathname}
	routeId={page.route.id}
	user={data.user}
	authEnabled={data.authEnabled}
	{pageNav}
	pages={PAGE_NAMES}
	groups={GROUP_NAMES}
	{trail}
	sidebarHeader={switcher}
	headerActions={palette}
	activity={activityFeed}
	onsignout={signOut}
>
	{#if auth.ended}
		<!-- Floats above every layer, a modal's scrim included: a session can end while a dialog holds a draft, and
		     the way to sign in again must stay within reach without closing it. An open modal also gets its own copy
		     (`intoOpenModal`), since its focus scope keeps the keyboard away from the page. -->
		<div class="contents" {@attach intoOpenModal(signInAgain)}>
			<SessionEndedNotice onsignin={signInAgain} floating />
		</div>
	{/if}
	{#if canvasArea}
		<div class="flex min-h-0 flex-[1_1_0] flex-col overflow-y-auto">
			{@render children()}
		</div>
	{:else}
		<div class="min-h-0 flex-1 overflow-y-auto">
			{@render children()}
		</div>
	{/if}
</AppShell>
