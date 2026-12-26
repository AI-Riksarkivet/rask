<script lang="ts">
	// The grants on an object and above it as the catalog stores them, and who may do each action by the catalog's own name
	// for it.
	import { page } from '$app/state';
	import { Button } from '@ui-kit/core/button';
	import * as Table from '@ui-kit/core/table';
	import DeclaredInGit, { DECLARED_GRANT_REASON } from '#lib/data/DeclaredInGit.svelte';
	import type { GrantKind } from '#lib/data/namespace.ts';
	import Link from '#lib/Link.svelte';
	import { accessHref, scopeOf } from '#lib/scope.ts';
	import GrantHolder from './GrantHolder.svelte';
	import { endsInWords, levelName, type Place } from './levels.ts';
	import type { Reach } from './reach.api.ts';
	import { takenBackHere } from './rungs.ts';
	import Since from './Since.svelte';
	import type { StoredGrant } from './ways.ts';

	let {
		kind,
		reach,
		ontakeback,
	}: {
		kind: GrantKind;
		reach: Reach;
		/** Asks whether to take a grant on this object back; `null` when the reader may not. */
		ontakeback: ((grant: StoredGrant) => void) | null;
	} = $props();

	const HEADING = 'm-0 text-sm';

	const held = $derived(
		reach.holders.ok
			? [...reach.holders.data].filter(([, { people, cut }]) => people.size > 0 || cut)
			: [],
	);
	const roles = $derived(reach.facts.roles);
</script>

{#snippet place(level: Place | undefined, at: number)}
	{@const href = level && accessHref(scopeOf(page.params), level.kind, level.id)}
	{#if level === undefined || at === 0}
		this {kind}
	{:else if href}
		<Link class="underline underline-offset-2" {href}>{level.kind} {levelName(level)}</Link>
	{:else}
		{level.kind} {levelName(level)}
	{/if}
{/snippet}

<div class="flex flex-col gap-5 pt-3 pl-[1.125rem]">
	<section class="flex flex-col gap-1.5" data-testid="grants-held">
		<h3 class={HEADING}>Grants on this {kind} and above it</h3>
		{#if reach.facts.grants.length > 0}
			<Table.Root class="w-auto text-sm">
				<Table.Header>
					<Table.Row class="hover:bg-transparent">
						<Table.Head class="pl-0">Who</Table.Head>
						<Table.Head>Access level</Table.Head>
						<Table.Head class="min-w-52">Held on</Table.Head>
						<Table.Head>Since</Table.Head>
						<Table.Head><span class="sr-only">Take back</span></Table.Head>
					</Table.Row>
				</Table.Header>
				<Table.Body>
					{#each reach.facts.grants as grant (grant)}
						{@const ends = endsInWords(grant.expiresAt, Date.now())}
						<!-- The flex box goes inside the cell: a cell made a flex box itself is no table cell, and
									     the row's baselines no longer line up. -->
						<Table.Row class="hover:bg-transparent">
							<Table.Cell class="pl-0 align-baseline whitespace-normal">
								<div class="flex flex-wrap items-baseline gap-1">
									<GrantHolder subject={grant.subject} {roles} />
								</div>
							</Table.Cell>
							<Table.Cell class="text-muted-foreground align-baseline font-mono whitespace-normal">
								{grant.rung}
								{#if ends}<span class="block font-sans">{ends}</span>{/if}
							</Table.Cell>
							<Table.Cell class="align-baseline whitespace-normal [overflow-wrap:anywhere]">
								{@render place(reach.facts.levels[grant.at], grant.at)}
							</Table.Cell>
							<Table.Cell class="text-muted-foreground align-baseline">
								<Since at={grant.since} />
							</Table.Cell>
							<Table.Cell class="align-baseline">
								{#if grant.declared}
									<DeclaredInGit reason={DECLARED_GRANT_REASON} />
								{:else if ontakeback !== null && grant.at === 0 && takenBackHere(kind, grant.rung)}
									<Button
										variant="secondary"
										size="xs"
										aria-label="Take back {grant.rung} from {grant.subject}"
										onclick={() => ontakeback(grant)}
									>
										Take back
									</Button>
								{/if}
							</Table.Cell>
						</Table.Row>
					{/each}
				</Table.Body>
			</Table.Root>
		{:else}
			<p class="text-muted-foreground m-0">
				No grant you can see is held on this {kind} or above it.
			</p>
		{/if}
	</section>

	{#if held.length > 0}
		<section class="flex flex-col gap-1.5" data-testid="grants-effective">
			<h3 class={HEADING}>Who may do each action</h3>
			<Table.Root class="w-auto text-sm">
				<Table.Header>
					<Table.Row class="hover:bg-transparent">
						<Table.Head class="pl-0">Action</Table.Head>
						<Table.Head>Who</Table.Head>
					</Table.Row>
				</Table.Header>
				<Table.Body>
					{#each held as [action, { people, cut }] (action)}
						<Table.Row class="hover:bg-transparent">
							<Table.Cell class="text-muted-foreground pl-0 align-baseline font-mono">
								{action}
							</Table.Cell>
							<Table.Cell class="align-baseline whitespace-normal">
								<div class="flex flex-wrap items-baseline gap-1">
									{#each people as user (user)}<GrantHolder subject={user} {roles} />{/each}
									{#if cut}and more{/if}
								</div>
							</Table.Cell>
						</Table.Row>
					{/each}
				</Table.Body>
			</Table.Root>
		</section>
	{/if}
</div>
