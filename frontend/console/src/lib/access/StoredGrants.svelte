<script lang="ts">
	// The grants on an object as the catalog stores them, those made on what is in it, and who may do each action by the
	// catalog's own name for it. It reads on mounting, so mount it when it is asked for.
	import { page } from '$app/state';
	import { Button } from '@ui-kit/core/button';
	import * as Table from '@ui-kit/core/table';
	import DeclaredInGit, { DECLARED_GRANT_REASON } from '#lib/data/DeclaredInGit.svelte';
	import type { GrantKind } from '#lib/data/namespace.ts';
	import Link from '#lib/Link.svelte';
	import { fetchProjectRoles, roleIdOf } from '#lib/remote/people.api.ts';
	import { accessHref, scopeOf } from '#lib/scope.ts';
	import GrantsInside from './GrantsInside.svelte';
	import { Subject } from './identity/index.ts';
	import { endsInWords, levelName, type Place } from './levels.ts';
	import type { Reach } from './reach.api.ts';
	import { takenBackHere } from './rungs.ts';
	import Since from './Since.svelte';
	import { roleWords } from './way-words.ts';
	import type { StoredGrant } from './ways.ts';

	let {
		kind,
		id,
		reach,
		ontakeback,
	}: {
		kind: GrantKind;
		id: string;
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
	// A role that only a grant inside names is not among those read for this object.
	const rolesRead = $derived(reach.project === null ? null : fetchProjectRoles(reach.project));
	const roles = $derived.by(() => {
		const answer = rolesRead?.current;
		const named = (answer?.ok ? answer.data : []).map(
			(role) => [role.id, { name: role.name, members: null }] as const,
		);
		return new Map([...named, ...reach.facts.roles]);
	});
</script>

{#snippet who(subject: string)}
	{@const role = roleIdOf(subject)}
	{#if role !== null}<span class="mr-1">role {roleWords(role, roles)}</span>{/if}
	<Subject value={subject} class="bg-muted border-border mr-1 mb-[3px] rounded-sm border px-1.5" />
{/snippet}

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
									{@render who(grant.subject)}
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

	{#if kind === 'warehouse' || kind === 'namespace'}
		<section class="flex flex-col gap-1.5" data-testid="grants-within">
			<h3 class={HEADING}>Grants inside this {kind}</h3>
			<GrantsInside {kind} {id} mayTakeBack={ontakeback !== null} {who} />
		</section>
	{/if}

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
									{#each people as user (user)}{@render who(user)}{/each}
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
