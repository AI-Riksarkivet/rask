<script lang="ts">
	// The grants made on the namespaces and tables inside a warehouse or a namespace. A dropped object keeps its grants
	// while it can be restored, and it has no page of its own, nor has one in a deactivated warehouse, so all of them can
	// be taken back here. Mount it afresh for each object, because it holds the pages read, and when it is asked for,
	// because it reads on mounting.
	import { page } from '$app/state';
	import { mayHaveLanded } from '#lib/api/client.ts';
	import Link, { TEXT_LINK } from '#lib/Link.svelte';
	import { catalogPath } from '#lib/catalog-trail.ts';
	import { objectHref, scopeOf } from '#lib/scope.ts';
	import type { ScopedGrant } from '#lib/data/namespace.ts';
	import { fetchScopedGrants, revokeAccess } from '#lib/data/remote/access-objects.api.ts';
	import * as Alert from '@ui-kit/core/alert';
	import { Badge } from '@ui-kit/core/badge';
	import { Button } from '@ui-kit/core/button';
	import { Spinner } from '@ui-kit/core/spinner';
	import * as Table from '@ui-kit/core/table';
	import Moment from '#lib/Moment.svelte';
	import ConfirmWrite from '#lib/ConfirmWrite.svelte';
	import { gatesFor } from '#lib/remote/my-permissions.svelte.ts';
	import { fetchProjectRoles } from '#lib/remote/people.api.ts';
	import GrantHolder from './GrantHolder.svelte';
	import { endsInWords, notDone, refusalReason } from './levels.ts';
	import { principalKey } from './principal.ts';
	import { fetchReach } from './reach.api.ts';
	import { rungNoun } from './rungs.ts';
	import Since from './Since.svelte';
	import NothingHere from '#lib/NothingHere.svelte';
	import type { RoleFacts } from './ways.ts';

	let {
		kind,
		id,
		mayTakeBack,
		project,
		known,
	}: {
		kind: 'warehouse' | 'namespace';
		id: string;
		/** Whether the reader may take back a grant on this object, and so on what stands in it. The catalog asks again on
		 *  a dropped one. */
		mayTakeBack: boolean;
		project: string | null;
		/** The roles that hold a grant on this object or above it. */
		known: ReadonlyMap<string, RoleFacts>;
	} = $props();

	// A role that only a grant in here names is not among those known.
	const gates = gatesFor(
		() => (project === null ? null : { kind: 'project', id: project }),
		['can_list_roles'],
	);
	const rolesRead = gates.read('can_list_roles', () =>
		project === null ? null : fetchProjectRoles(project),
	);
	const roles = $derived.by(() => {
		const answer = rolesRead.current;
		const named = (answer?.ok ? answer.data : []).map(
			(role) => [role.id, { name: role.name, members: null }] as const,
		);
		return new Map([...named, ...known]);
	});

	// The reads and their answers are separate deriveds, because a derived does not track the state of a read that it
	// created itself.
	let tokens = $state<string[]>([]);
	const reads = $derived([
		fetchScopedGrants({ kind, id }),
		...tokens.map((pageToken) => fetchScopedGrants({ kind, id, pageToken })),
	]);
	const answers = $derived(reads.map((read) => read.current));
	const loading = $derived(answers.some((a) => a === undefined));
	const refused = $derived(answers.find((a) => a !== undefined && !a.ok));
	const grants = $derived(
		answers
			.flatMap((a) => (a?.ok ? a.data.grants : []))
			// The door answers the object's own grants too.
			.filter((g) => g.trashed || g.kind !== kind || g.name !== id),
	);
	const last = $derived(answers.at(-1));
	const nextToken = $derived(last?.ok ? (last.data.page_token ?? null) : null);

	const rowKey = (g: ScopedGrant): string => `${g.object} ${g.relation} ${g.user}`;

	/** The row whose write is out; one at a time. */
	let taking = $state<string | null>(null);
	let problem = $state<string | null>(null);

	/** The grant asked about. */
	let leaving = $state.raw<ScopedGrant | null>(null);

	const offered = (g: ScopedGrant): boolean =>
		mayTakeBack && (g.kind === 'table' || g.kind === 'namespace');
	const named = (g: ScopedGrant): string =>
		`${g.trashed ? 'dropped ' : ''}${g.kind} ${catalogPath(g.name)}`;

	async function takeBack(g: ScopedGrant): Promise<void> {
		if (taking !== null || (g.kind !== 'table' && g.kind !== 'namespace')) return;
		taking = rowKey(g);
		problem = null;
		try {
			const res = await revokeAccess({
				kind: g.kind,
				id: g.name,
				user: principalKey(g.user),
				relation: g.relation,
				...(g.trashed ? { uuid: g.trashed.uuid } : {}),
			});
			// Who sees the object through what is in it can change with it.
			if (mayHaveLanded(res)) {
				fetchReach.refreshIfRead({ kind, id });
				await Promise.all([...reads.map((read) => read.refresh()), fetchReach({ kind, id })]);
			}
			if (!res.ok)
				problem = notDone(
					`${rungNoun(g.relation)} on ${named(g)}`,
					'taken back',
					res,
					// The catalog answers the same for an object that is gone.
					'you may not take back access on it, or it is no longer there',
				);
		} finally {
			taking = null;
		}
	}
</script>

<div class="flex flex-col gap-1.5 pt-3 pl-[1.125rem]" data-testid="grants-within">
	<p class="text-muted-foreground m-0">
		Each grant made on a namespace or table in this {kind}. A dropped one keeps its grants while it
		can be restored, and restoring it brings back all but the ones you take back here.
		{#if kind === 'namespace'}
			One on a dropped object whose access you may not review is left out.
		{/if}
	</p>
	{#if grants.length > 0}
		<Table.Root class="w-auto text-sm">
			<Table.Header>
				<Table.Row>
					<Table.Head class="pl-0">Who</Table.Head>
					<Table.Head>Access level</Table.Head>
					<Table.Head class="min-w-52">Held on</Table.Head>
					<Table.Head>Since</Table.Head>
					<Table.Head><span class="sr-only">Take back</span></Table.Head>
				</Table.Row>
			</Table.Header>
			<Table.Body>
				{#each grants as g (rowKey(g))}
					{@const ends = endsInWords(g.expires_at, Date.now())}
					<Table.Row class="hover:bg-transparent">
						<Table.Cell class="min-w-24 pl-0 align-baseline whitespace-normal">
							<div class="flex flex-wrap items-baseline gap-1">
								<GrantHolder subject={principalKey(g.user)} {roles} />
							</div>
						</Table.Cell>
						<Table.Cell class="text-muted-foreground align-baseline font-mono whitespace-normal">
							{g.relation}
							{#if ends}<span class="block font-sans">{ends}</span>{/if}
						</Table.Cell>
						<Table.Cell class="align-baseline whitespace-normal [overflow-wrap:anywhere]">
							{#if g.trashed}
								{@const { expires_at: deadline } = g.trashed}
								{g.kind}
								{catalogPath(g.name)}
								<Badge variant="secondary">Dropped</Badge>
								<span class="text-muted-foreground block">
									{Date.parse(deadline) <= Date.now() ? 'could' : 'can'} be restored until
									<Moment at={deadline} />
								</span>
							{:else if g.kind === 'table' || g.kind === 'namespace'}
								<Link class={TEXT_LINK} href={objectHref(scopeOf(page.params), g.kind, g.name)}>
									{g.kind}
									{catalogPath(g.name)}
								</Link>
							{:else}
								{g.kind} {g.name}
							{/if}
						</Table.Cell>
						<Table.Cell class="text-muted-foreground align-baseline"
							><Since at={g.since} /></Table.Cell
						>
						<Table.Cell class="align-baseline">
							{#if offered(g)}
								<Button
									variant="secondary"
									size="xs"
									disabled={taking !== null}
									aria-label="Take back {rungNoun(g.relation)} on {named(g)} from {principalKey(
										g.user,
									)}"
									onclick={() => (leaving = g)}
								>
									{taking === rowKey(g) ? 'Taking back…' : 'Take back'}
								</Button>
							{/if}
						</Table.Cell>
					</Table.Row>
				{/each}
			</Table.Body>
		</Table.Root>
	{:else if !loading && !refused && nextToken === null}
		<NothingHere>No grant to show on anything in this {kind}.</NothingHere>
	{/if}
	{#if problem}
		<Alert.Root live="assertive" variant="destructive" size="sm">
			<Alert.Title>{problem}</Alert.Title>
		</Alert.Root>
	{/if}
	{#if refused && !refused.ok}
		<Alert.Root variant="info" size="sm">
			<Alert.Title>
				Grants inside this {kind}: {refusalReason(refused.status, refused.detail)}.
			</Alert.Title>
		</Alert.Root>
	{/if}
	{#if loading}
		<Spinner label="Reading the grants…" showLabel />
	{:else if nextToken !== null}
		<div>
			<Button variant="secondary" size="sm" onclick={() => (tokens = [...tokens, nextToken])}>
				Show more grants
			</Button>
		</div>
	{/if}
</div>

<ConfirmWrite
	bind:about={leaving}
	title={(g) => `Take back ${rungNoun(g.relation)} on ${named(g)}?`}
	actionLabel={() => 'Take back'}
	busy={taking !== null}
	onconfirm={takeBack}
>
	{#snippet children(g)}
		<GrantHolder subject={principalKey(g.user)} {roles} /> loses this grant{g.trashed
			? ` for good: restoring the ${g.kind} does not bring it back.`
			: '. What another grant, a role or a level above gives them stays.'}
	{/snippet}
</ConfirmWrite>
