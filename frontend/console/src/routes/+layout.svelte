<script lang="ts">
	import '../app.css';
	import { afterNavigate, onNavigate } from '$app/navigation';
	import { page } from '$app/state';
	import { ActivityCenter } from '@ui-kit/core/activity-center';
	import { appearance } from '@ui-kit/core/appearance';
	import { APPEARANCE } from '#lib/appearance-options.ts';
	import { Toaster } from '@ui-kit/core/toast';
	import { AppShell } from '#lib/shell/index.ts';
	import OutOfDate from '#lib/OutOfDate.svelte';
	import SessionEndedNotice from '#lib/session/SessionEndedNotice.svelte';
	import { intoOpenModal } from '#lib/session/into-open-modal.ts';
	import type { Snippet } from 'svelte';
	import { auth, expired, login, logout, renew } from '#lib/auth.svelte.ts';
	import { activity, bellEntry } from '#lib/activity.svelte.ts';
	import { areaOf, consoleSidebar, GROUP_NAMES, PAGE_NAMES } from '#lib/nav.ts';
	import { catalogTrail, inCatalog, PROJECT_PAGE_NAMES } from '#lib/catalog-trail.ts';
	import { ancestorReads } from '#lib/pages/ancestors.ts';
	import { missingObject } from '#lib/pages/missing-object.svelte.ts';
	import { isEstateAdmin } from '#lib/estate-admin.ts';
	import {
		fetchEstateWarehouses,
		fetchWarehouseNamespaces,
	} from '#lib/data/remote/warehouses.api.ts';
	import { fetchProject } from '#lib/remote/warehouses.api.ts';
	import ProjectSwitcher from '#lib/sidebar/ProjectSwitcher.svelte';
	import { ancestorNodes, rowOf } from '#lib/sidebar/tree.ts';
	import WarehouseTree from '#lib/sidebar/WarehouseTree.svelte';
	import TablePalette from '#lib/search/TablePalette.svelte';
	import { Subject } from '#lib/access/identity/index.ts';
	import type { LayoutData } from './$types';

	let { children, data }: { children: Snippet; data: LayoutData } = $props();

	/** The open project. Only the address decides it (ADR 0236). */
	const project = $derived(page.params.project ?? null);
	const projectRead = $derived(project === null ? null : fetchProject(project));
	/** The open project for the menus, which offer nothing of one that the catalog does not show this reader. */
	const shownProject = $derived.by(() => {
		const answer = projectRead?.current;
		return answer?.ok === false && [403, 404].includes(answer.status) ? null : project;
	});

	// Only an estate admin sees the estate's own warehouses in the sidebar, and only those that hold something: the
	// catalog makes its own on every estate, whether or not it is used.
	const estateRead = $derived(isEstateAdmin(data.me) ? fetchEstateWarehouses() : null);
	// In two steps, because a derived does not follow a read that it starts itself.
	const estateListings = $derived(
		(estateRead?.current?.ok ? estateRead.current.data : []).map((id) => ({
			id,
			listing: fetchWarehouseNamespaces(id),
		})),
	);
	const estateWarehouses = $derived(
		estateListings
			.filter(({ listing: { current } }) => current?.ok && current.data.namespaces.length > 0)
			.map(({ id }) => id),
	);

	const pageNav = $derived(
		consoleSidebar(data.me, shownProject, { tree: warehouseTree, estateWarehouses }),
	);

	// Kept here, so that the tree is as the reader left it when they come back from a page without it.
	let treeChosen = $state<Record<string, boolean>>({});
	// Opening a page opens the levels above its row, and they stay open on the pages after it. One that the reader closes
	// stays closed until they open a page beneath it.
	afterNavigate(({ from, to }) => {
		const left = rowOf(from?.params);
		const row = rowOf(to?.params);
		if (row === left) return;
		const above = ancestorNodes(row);
		treeChosen = {
			...Object.fromEntries(ancestorNodes(left).map((node) => [node, true])),
			...Object.fromEntries(
				Object.entries(treeChosen).filter(([node, open]) => open || !above.includes(node)),
			),
		};
	});
	const pane = $derived(
		inCatalog(page.route.id) && shownProject === project
			? { title: PROJECT_PAGE_NAMES.warehouses, content: warehouseTree }
			: null,
	);

	// Takes over from the boot script in `app.html`, which uses the same options.
	$effect(() => appearance.start(APPEARANCE));

	// The workbench needs a parent with a height of its own: in the scrolling wrapper of the other pages the dock would
	// have no height.
	const canvasArea = $derived(areaOf(page.url.pathname) === 'workbench');

	// Every load passes these pages. The frame would show there for a moment with nobody signed in and every row closed.
	const signingIn = $derived(page.route.id?.startsWith('/auth/') === true);

	// Tries once more when the token expires without having been renewed. If that fails, `renew` marks the session as
	// ended and the notice below is shown. Do not redirect here: it would throw away what the person is typing.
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

	const signOut = () => {
		activity.forget();
		void logout();
	};

	// The page that leaves fades out over the new one, which is kept out of the transition: a page that takes part in one
	// gets no click until it ends.
	onNavigate((navigation) => {
		if (!document.startViewTransition) return;
		const { style } = document.documentElement;
		style.viewTransitionName = 'root';
		return new Promise((resolve) => {
			document.startViewTransition(async () => {
				resolve();
				await navigation.complete;
				style.viewTransitionName = 'none';
			});
		});
	});
	// On the page of an object that cannot be shown, the breadcrumb links only the ancestors that the catalog answered.
	// The reads and their answers are in separate deriveds, because a derived does not track the state of a read that it
	// created itself.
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
	<WarehouseTree scope={project} bind:chosen={treeChosen} />
{/snippet}

{#snippet headerActions()}
	<TablePalette scope={project} />
	<ActivityCenter
		entries={activity.entries.map(bellEntry)}
		unread={activity.unread}
		description="Your writes in this tab"
		onopen={() => activity.markRead()}
		onclear={() => activity.clear()}
	>
		{#snippet about({ principals })}
			{#if principals?.length}
				<p class="flex flex-wrap gap-1 text-xs">
					{#each principals as key (key)}<Subject value={key} />{/each}
				</p>
			{/if}
		{/snippet}
	</ActivityCenter>
{/snippet}

{#snippet switcher()}
	<ProjectSwitcher me={data.me} project={shownProject} />
{/snippet}

{#if signingIn}
	<main class="flex min-h-dvh flex-col">
		{@render children()}
	</main>
{:else}
	<AppShell
		pathname={page.url.pathname}
		routeId={page.route.id}
		user={data.user}
		authEnabled={data.authEnabled}
		{pageNav}
		{pane}
		pages={PAGE_NAMES}
		groups={GROUP_NAMES}
		{trail}
		sidebarHeader={switcher}
		{headerActions}
		onsignout={signOut}
	>
		{#if auth.ended}
			<!-- Above every layer, because a dialog may be open. `intoOpenModal` puts a copy inside the dialog for the
		     keyboard. -->
			<div class="contents" {@attach intoOpenModal(signInAgain)}>
				<SessionEndedNotice onsignin={signInAgain} floating />
			</div>
		{/if}
		<OutOfDate />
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
{/if}
