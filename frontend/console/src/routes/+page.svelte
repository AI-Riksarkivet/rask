<script lang="ts">
	import { goto } from '$app/navigation';
	import { resolve } from '$app/paths';
	import { page } from '$app/state';
	import { FolderX, TriangleAlert } from '@lucide/svelte';
	import { Button } from '@riksarkivet/ui/button';
	import { Card } from '@riksarkivet/ui/card';
	import { Skeleton } from '@riksarkivet/ui/skeleton';
	import { Subject } from '#lib/access/identity/index.ts';
	import DotPattern from '#lib/hero/DotPattern.svelte';
	import MediaBetweenText from '#lib/hero/MediaBetweenText.svelte';
	import Link from '#lib/Link.svelte';
	import { NO_PROJECT_PAGE } from '#lib/nav.ts';
	import { readReachable } from '#lib/projects.ts';
	import { projectHref } from '#lib/scope.ts';

	// `/` opens the project the reader is in (ADR 0236): the one project they can reach, the picker
	// when they can reach several, and the picker too for a reader who may create one. It decides only
	// once every listing it reads answered: while they are out it says so, and a listing that failed is
	// said with its reason and a retry, never read as "no project". Anyone the answered listings place
	// in no project is told so, with the principal key to hand to whoever administers one. Which
	// project is open is the URL alone, so nothing here is remembered between visits.
	const me = $derived(page.data.me ?? null);
	const hasSession = $derived(page.data.hasSession ?? false);
	const reach = $derived(me === null ? null : readReachable(me));
	const state = $derived(reach?.state ?? null);
	const failed = $derived(state?.kind === 'read' ? state.failed : []);
	const projects = $derived(state?.kind === 'read' ? state.projects : []);

	/** Where `/` sends the reader once every listing answered, or null to stay. */
	const destination = $derived.by((): string | null => {
		if (me === null || state?.kind !== 'read' || failed.length > 0) return null;
		const [only] = projects;
		if (projects.length === 1 && only !== undefined) return projectHref(only.project);
		if (projects.length > 1 || me.can_create_project) return resolve('/projects');
		return null;
	});

	$effect(() => {
		// eslint-disable-next-line svelte/no-navigation-without-resolve -- an href #lib/scope.ts or resolve() made
		if (destination !== null) void goto(destination, { replace: true });
	});
</script>

<svelte:head><title
	>{state?.kind === 'read' && failed.length === 0 && destination === null
			? `${NO_PROJECT_PAGE} · rask`
			: 'rask'}</title
></svelte:head>

<div class="mx-auto flex w-full max-w-3xl flex-col gap-6 p-6">
	<!-- `isolate` gives the dot field a stacking context of its own, so the decoration cannot paint over
	     anything outside this panel. -->
	<section class="border-border bg-card relative isolate overflow-hidden rounded-xl border">
		<DotPattern
			glow
			cr={0.9}
			width={22}
			height={22}
			class="text-foreground/[0.07] dark:text-foreground/[0.10] mask-[radial-gradient(420px_circle_at_center,white,transparent)]"
		/>
		<div class="relative flex flex-col items-center gap-4 px-6 py-10 text-center">
			<p class="text-5xl font-semibold tracking-tight sm:text-6xl" data-slot="home-wordmark">
				<!-- alt is EMPTY on purpose: the image is a flourish inside a wordmark, and any alt text
				     would land in the middle of the wordmark's text. -->
				<MediaBetweenText
					firstText="LA"
					secondText="GOM"
					mediaSrc="/peepo-justright.png"
					alt=""
					targetWidth={58}
				/>
			</p>
			<p class="text-muted-foreground max-w-2xl text-sm">
				The governed lakehouse: every table here is written and read through the catalog, on any
				compute, with lineage and grants across all of it.
			</p>
		</div>
	</section>

	{#if me !== null && (state?.kind === 'pending' || destination !== null)}
		<!-- The listings are out, or the answer is in and the page is on its way to the project. -->
		<Card class="flex flex-col gap-3 p-5" data-testid="landing-pending" aria-busy="true">
			<p class="text-sm">Finding the projects you can reach…</p>
			<Skeleton class="h-5 w-48" />
		</Card>
	{:else if me !== null && failed.length > 0}
		<Card class="flex flex-col gap-3 p-5" data-testid="landing-failed" role="alert">
			<div class="flex items-center gap-2">
				<TriangleAlert class="text-destructive size-5" aria-hidden="true" />
				<h1 class="text-lg font-semibold">Your projects could not be read</h1>
			</div>
			<ul class="flex flex-col gap-1 text-sm">
				{#each failed as f (f.listing)}
					<li>The {f.listing} listing did not answer: {f.reason}.</li>
				{/each}
			</ul>
			{#if projects.length > 0}
				<p class="text-sm">The listings that answered name these, which may not be all of them:</p>
				<ul class="flex flex-wrap gap-2 text-sm">
					{#each projects as p (p.project)}
						<li>
							<Link href={projectHref(p.project)} class="font-mono underline">{p.project}</Link>
						</li>
					{/each}
				</ul>
			{/if}
			<div><Button size="sm" onclick={() => reach?.retry()}>Retry</Button></div>
		</Card>
	{:else}
		<Card class="flex flex-col gap-3 p-5" data-testid="no-project">
			<div class="flex items-center gap-2">
				<FolderX class="text-muted-foreground size-5" aria-hidden="true" />
				<h1 class="text-lg font-semibold">{NO_PROJECT_PAGE}</h1>
			</div>
			{#if me}
				<p class="text-sm">
					You are signed in{me.name ? ` as ${me.name}` : ''}, and no project lists you as a member
					or holds a grant of yours yet. Send your principal key to whoever administers the project
					you work in, and they can add you.
				</p>
				<div class="flex flex-col gap-1">
					<span class="text-muted-foreground text-xs">Your principal key</span>
					<Subject value={me.sub} class="bg-muted w-fit rounded-md px-2 py-1" />
				</div>
			{:else if hasSession}
				<p class="text-sm">
					The catalog could not confirm who you are, so which projects you can reach is not known.
					Reload the page; if it persists, the catalog may be unreachable.
				</p>
			{:else}
				<p class="text-sm">
					This console cannot tell who you are, so it can open no project for you.
				</p>
			{/if}
		</Card>
	{/if}
</div>
