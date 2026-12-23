<script lang="ts">
	// The grants made on the namespaces and tables inside a warehouse or a namespace. A dropped object keeps its grants
	// while it can be restored, and has no page of its own, so its grants are revoked here. Mount it afresh for each
	// object, because it holds the pages read.
	import type { Snippet } from 'svelte';
	import { page } from '$app/state';
	import Link from '#lib/Link.svelte';
	import { catalogPath } from '#lib/catalog-trail.ts';
	import { objectHref, scopeOf } from '#lib/scope.ts';
	import type { ScopedGrant } from '#lib/data/namespace.ts';
	import { fetchScopedGrants, revokeAccess } from '#lib/data/remote/access-objects.api.ts';
	import * as Alert from '@ui-kit/core/alert';
	import { Badge } from '@ui-kit/core/badge';
	import { Button } from '@ui-kit/core/button';
	import * as Empty from '@ui-kit/core/empty';
	import { Spinner } from '@ui-kit/core/spinner';
	import * as Table from '@ui-kit/core/table';
	import { formatZoned } from '@ui-kit/core/utils';
	import ConfirmWrite from '#lib/ConfirmWrite.svelte';
	import { endsInWords, refusalReason } from '../levels.ts';
	import { principalKey } from '../principal.ts';
	import Since from '../Since.svelte';

	let {
		kind,
		id,
		mayRevoke,
		who,
	}: {
		kind: 'warehouse' | 'namespace';
		id: string;
		/** Whether the caller may revoke on this object, and so on what stands in it. The catalog asks again on a dropped one. */
		mayRevoke: boolean;
		who: Snippet<[string]>;
	} = $props();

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
			// The object's own grants are in the table of the grants held.
			.filter((g) => g.trashed || g.kind !== kind || g.name !== id),
	);
	const last = $derived(answers.at(-1));
	const nextToken = $derived(last?.ok ? (last.data.page_token ?? null) : null);

	const rowKey = (g: ScopedGrant): string => `${g.object} ${g.relation} ${g.user}`;

	/** The row whose revoke is out; one at a time. */
	let revoking = $state<string | null>(null);
	let problem = $state<string | null>(null);

	/** The grant whose revoke is asked about. */
	let leaving = $state.raw<ScopedGrant | null>(null);

	/** The door asks for the right to revoke, and answers the same for an object that is gone. */
	const notRevoked = (status: number, detail: string): string =>
		status === 403 || status === 404
			? 'you may not revoke access on it, or it is no longer there'
			: refusalReason(status, detail);

	async function revoke(g: ScopedGrant): Promise<void> {
		if (revoking !== null || !g.trashed || (g.kind !== 'table' && g.kind !== 'namespace')) return;
		revoking = rowKey(g);
		problem = null;
		try {
			const res = await revokeAccess({
				kind: g.kind,
				id: g.name,
				user: principalKey(g.user),
				relation: g.relation,
				uuid: g.trashed.uuid,
			});
			if (res.ok) await Promise.all(reads.map((read) => read.refresh()));
			else
				problem = `${g.relation} on ${catalogPath(g.name)} was not revoked: ${notRevoked(res.status, res.detail)}.`;
		} finally {
			revoking = null;
		}
	}
</script>

<p class="text-muted-foreground">
	Each grant made on a namespace or table in this {kind}. A dropped one keeps its grants while it
	can be restored, and restoring it brings back all but the ones you revoke here.
	{#if kind === 'namespace'}
		One on a dropped object whose access you may not review is left out.
	{/if}
</p>
{#if grants.length > 0}
	<Table.Root class="w-auto text-[0.8125rem]">
		<Table.Header>
			<Table.Row>
				<Table.Head class="pl-0">who</Table.Head>
				<Table.Head>access level</Table.Head>
				<Table.Head>held on</Table.Head>
				<Table.Head class="max-sm:hidden">since</Table.Head>
				<Table.Head><span class="sr-only">revoke</span></Table.Head>
			</Table.Row>
		</Table.Header>
		<Table.Body>
			{#each grants as g (rowKey(g))}
				{@const ends = endsInWords(g.expires_at, Date.now())}
				<Table.Row class="hover:bg-transparent">
					<Table.Cell class="min-w-24 pl-0 align-baseline whitespace-normal">
						<div class="flex flex-wrap items-baseline gap-1">
							{@render who(principalKey(g.user))}
						</div>
					</Table.Cell>
					<Table.Cell class="text-muted-foreground align-baseline font-mono whitespace-normal">
						{g.relation}
						{#if ends}<span class="block font-sans">{ends}</span>{/if}
					</Table.Cell>
					<Table.Cell class="align-baseline whitespace-normal [overflow-wrap:anywhere]">
						{#if g.trashed}
							{@const deadline = Date.parse(g.trashed.expires_at)}
							{g.kind}
							{catalogPath(g.name)}
							<Badge variant="secondary">dropped</Badge>
							<span class="text-muted-foreground block">
								{deadline <= Date.now() ? 'could' : 'can'} be restored until {formatZoned(deadline)}
							</span>
						{:else if g.kind === 'table' || g.kind === 'namespace'}
							<Link href={objectHref(scopeOf(page.params), g.kind, g.name)}>
								{g.kind}
								{catalogPath(g.name)}
							</Link>
						{:else}
							{g.kind} {g.name}
						{/if}
						<Since at={g.since} phone />
					</Table.Cell>
					<Table.Cell class="text-muted-foreground align-baseline max-sm:hidden"
						><Since at={g.since} /></Table.Cell
					>
					<Table.Cell class="align-baseline">
						{#if g.trashed && mayRevoke}
							<Button
								variant="outline"
								size="xs"
								disabled={revoking !== null}
								aria-label="Revoke {g.relation} on dropped {g.kind} {catalogPath(
									g.name,
								)} from {principalKey(g.user)}"
								onclick={() => (leaving = g)}
							>
								{revoking === rowKey(g) ? 'Revoking…' : 'Revoke'}
							</Button>
						{/if}
					</Table.Cell>
				</Table.Row>
			{/each}
		</Table.Body>
	</Table.Root>
{:else if !loading && !refused && nextToken === null}
	<Empty.Root size="sm" align="start" class="py-1">
		<Empty.Description>No grant to show on anything in this {kind}.</Empty.Description>
	</Empty.Root>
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
		<Button variant="outline" size="sm" onclick={() => (tokens = [...tokens, nextToken])}>
			Show more grants
		</Button>
	</div>
{/if}

<ConfirmWrite
	bind:about={leaving}
	title={(g) => `Revoke ${g.relation} on dropped ${g.kind} ${catalogPath(g.name)}?`}
	actionLabel={() => 'Revoke'}
	busy={revoking !== null}
	onconfirm={revoke}
>
	{#snippet children(g)}
		{@render who(principalKey(g.user))} loses this grant for good: restoring the {g.kind} does not bring
		it back.
	{/snippet}
</ConfirmWrite>
