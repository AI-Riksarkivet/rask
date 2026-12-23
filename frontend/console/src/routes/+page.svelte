<script lang="ts">
	import { resolve } from '$app/paths';
	import { refreshAll } from '$app/navigation';
	import { page } from '$app/state';
	import { FolderX } from '@lucide/svelte';
	import * as Alert from '@ui-kit/core/alert';
	import { Button } from '@ui-kit/core/button';
	import { Card } from '@ui-kit/core/card';
	import { Spinner } from '@ui-kit/core/spinner';
	import { Subject } from '#lib/access/identity/index.ts';
	import DotPattern from '#lib/hero/DotPattern.svelte';
	import MediaBetweenText from '#lib/hero/MediaBetweenText.svelte';
	import NeedsAttention from '#lib/home/NeedsAttention.svelte';
	import HomeProjects from '#lib/home/HomeProjects.svelte';
	import RecentTables from '#lib/home/RecentTables.svelte';
	import Link from '#lib/Link.svelte';
	import { clockTime } from '#lib/moment.ts';
	import { NO_PROJECT_PAGE } from '#lib/nav.ts';
	import { readReachable } from '#lib/projects.ts';
	import { projectHref } from '#lib/scope.ts';

	// Home: what needs the reader's attention, the projects they can open, and the tables that changed last. A project
	// list that failed or is still loading is shown as such and must not read as "no project".
	const me = $derived(page.data.me ?? null);
	const hasSession = $derived(page.data.hasSession ?? false);
	const reach = $derived(me === null ? null : readReachable(me));
	const reachable = $derived(reach?.state ?? null);
	const failed = $derived(reachable?.kind === 'read' ? reachable.failed : []);
	const projects = $derived(reachable?.kind === 'read' ? reachable.projects : []);
	const noProject = $derived(
		reachable?.kind === 'read' && failed.length === 0 && projects.length === 0,
	);

	let checking = $state(false);
	/** When the reader last asked again. */
	let checked = $state<string | null>(null);

	async function checkAgain(): Promise<void> {
		checking = true;
		try {
			await Promise.allSettled([reach?.retry(), refreshAll()]);
			checked = clockTime(Date.now());
		} finally {
			checking = false;
		}
	}
</script>

<svelte:head><title>{noProject ? `${NO_PROJECT_PAGE} · rask` : 'rask'}</title></svelte:head>

<div class="flex w-full min-w-0 flex-col gap-6 px-6 py-6">
	{#if !noProject}<h1 class="sr-only">Home</h1>{/if}
	<!-- `isolate` keeps the dots from painting over anything outside the panel. -->
	<section class="border-border bg-card relative isolate overflow-hidden rounded-xl border">
		<DotPattern
			glow
			cr={0.9}
			width={22}
			height={22}
			class="text-foreground/[0.07] dark:text-foreground/[0.10] mask-[radial-gradient(420px_circle_at_center,white,transparent)]"
		/>
		<div class="relative flex flex-col items-center px-6 py-5 text-center">
			<p class="text-5xl tracking-tight" data-slot="home-wordmark">
				<!-- The `alt` is empty because a screen reader would say it in the middle of the word. -->
				<MediaBetweenText
					firstText="LA"
					secondText="GOM"
					mediaSrc="/peepo-justright.png"
					alt=""
					targetWidth={48}
				/>
			</p>
		</div>
	</section>

	{#if me !== null && reachable?.kind === 'pending'}
		<Card class="flex flex-col gap-3 p-5" data-testid="landing-pending" aria-busy="true">
			<Spinner label="Finding the projects you can reach…" showLabel />
		</Card>
	{:else if me !== null && failed.length > 0}
		<Alert.Root variant="destructive" data-testid="landing-failed">
			<Alert.Title>Your projects could not be read</Alert.Title>
			<Alert.Description>
				<ul class="m-0 flex flex-col gap-1 p-0">
					{#each failed as f (f.listing)}
						<li class="list-none">The {f.listing} listing did not answer: {f.reason}.</li>
					{/each}
				</ul>
				{#if projects.length > 0}
					<p class="mt-2">The listings that answered name these, which may not be all of them:</p>
					<ul class="m-0 flex flex-wrap gap-2 p-0">
						{#each projects as p (p.project)}
							<li class="list-none">
								<Link href={projectHref(p.project)} class="underline underline-offset-2"
									>{p.project}</Link
								>
							</li>
						{/each}
					</ul>
				{/if}
				<div class="mt-2"><Button size="sm" onclick={() => reach?.retry()}>Try again</Button></div>
			</Alert.Description>
		</Alert.Root>
	{:else if me === null || (noProject && !me.can_create_project)}
		<Card class="flex flex-col gap-3 p-5" data-testid="no-project">
			<div class="flex items-center gap-2">
				<FolderX class="text-muted-foreground size-5" aria-hidden="true" />
				<h1 class="text-lg">{NO_PROJECT_PAGE}</h1>
			</div>
			{#if me}
				<p class="max-w-[78ch] text-sm">
					You are signed in{me.name ? ` as ${me.name}` : ''}, and no project lists you as a member
					or holds a grant of yours yet. Send your principal key to whoever administers the project
					you work in, and they can add you.
				</p>
				<div class="flex flex-col gap-1">
					<span class="text-muted-foreground text-sm">Your principal key</span>
					<Subject value={me.sub} class="bg-muted w-fit rounded-md px-2 py-1" />
				</div>
			{:else if hasSession}
				<p class="max-w-[78ch] text-sm">
					The catalog could not confirm who you are, so which projects you can reach is not known.
					The catalog may be unreachable.
				</p>
			{:else}
				<p class="max-w-[78ch] text-sm">
					This console cannot tell who you are, so it can open no project for you.
				</p>
			{/if}
			{#if hasSession}
				<div class="flex items-center gap-3 text-sm">
					<Button variant="secondary" size="sm" disabled={checking} onclick={checkAgain}
						>Check again</Button
					>
					<span class="text-muted-foreground" aria-live="polite">
						{#if checking}Asking the catalog…{:else if checked !== null}Asked again at {checked}:
							nothing new.{/if}
					</span>
				</div>
			{/if}
		</Card>
	{:else if noProject}
		<p class="text-sm">
			You are in no project yet. <Link href={resolve('/projects')}>Create one</Link>.
		</p>
	{/if}

	{#if me !== null && (!noProject || me.can_create_project)}
		<!-- In the order they are read where they stand in one column. -->
		<div class="grid items-start gap-x-12 gap-y-8 min-[1440px]:grid-cols-2">
			<div class="flex min-w-0 flex-col gap-8">
				<NeedsAttention />
				{#if failed.length === 0 && projects.length > 0}<HomeProjects {projects} />{/if}
			</div>
			<RecentTables />
		</div>
	{/if}
</div>
