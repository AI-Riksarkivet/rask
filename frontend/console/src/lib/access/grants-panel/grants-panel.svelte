<script lang="ts">
	// An object's Access, read as it renders: every grant that reaches it, each at the level it is held
	// (the object's own `access/list` and each container's: its namespaces, its warehouse, its project),
	// then why a picked person or role may or may not act here, then grant and revoke. A level whose
	// listing the catalog refuses, or that fails, is one line naming that level and why, never an empty
	// list. Each listing is gated by the catalog on that level's own bar, so a reader sees exactly the
	// levels they may review.
	import { resolve } from '$app/paths';
	import { Subject } from '../identity/index.ts';
	import { GrantForm } from '../grant-form/index.ts';
	import {
		fetchAccess,
		fetchMyPermissions,
		grantAccess,
		revokeAccess,
	} from '#lib/data/remote/access-objects.api.ts';
	import { fetchWarehouse } from '#lib/data/remote/warehouses.api.ts';
	import type { GrantKind } from '#lib/data/namespace.ts';
	import { levelName, levelsOf, refusalReason, type Level } from '../levels.ts';
	import WhyAccess from './why-access.svelte';

	let { kind, id }: { kind: GrantKind; id: string } = $props();

	const chain = $derived(levelsOf(kind, id));
	// The warehouse the object lies in, whose record names its project.
	const warehouse = $derived(chain.find((l) => l.kind === 'warehouse')?.id ?? null);
	const warehouseRead = $derived(warehouse === null ? null : fetchWarehouse(warehouse));
	const warehouseAnswer = $derived(warehouseRead?.current);
	const project = $derived(
		kind === 'project' ? id : warehouseAnswer?.ok ? warehouseAnswer.data.project : null,
	);
	const levels = $derived<Level[]>(
		kind === 'project' || project === null ? chain : [...chain, { kind: 'project', id: project }],
	);

	const listings = $derived(levels.map((level) => ({ level, read: fetchAccess(level) })));
	// The caller's own verdicts gate Grant and Revoke; an unanswered read leaves them live.
	const permsRead = $derived(fetchMyPermissions({ kind, id }));
	const permissions = $derived(permsRead.current?.ok ? permsRead.current.data.permissions : null);

	type Row = { level: Level; own: boolean; relation: string; users: string[] };
	const rows = $derived(
		listings.flatMap(({ level, read }, i): Row[] => {
			const answer = read.current;
			if (!answer?.ok) return [];
			return answer.data.grants
				.filter((g) => g.users.length > 0)
				.map((g) => ({ level, own: i === 0, relation: g.relation, users: g.users }));
		}),
	);
	/** One line per level that did not answer its grants, naming the level and why. */
	const notes = $derived.by(() => {
		const lines: { key: string; text: string }[] = [];
		listings.forEach(({ level, read }, i) => {
			const answer = read.current;
			const where = i === 0 ? `this ${kind}` : `${level.kind} ${levelName(level)}`;
			if (answer === undefined) return;
			if (!answer.ok) {
				lines.push({
					key: `${level.kind}:${level.id}`,
					text: `Grants held on ${where}: ${refusalReason(answer.status, answer.detail)}.`,
				});
			} else if (answer.data.truncated) {
				lines.push({
					key: `${level.kind}:${level.id}`,
					text: `Grants held on ${where}: the catalog cut the list at its ceiling, so more hold some of these actions than are shown.`,
				});
			}
		});
		if (kind !== 'project' && warehouseAnswer !== undefined && !warehouseAnswer.ok) {
			lines.push({
				key: 'project',
				text: `Grants held on its project: which project it belongs to is ${refusalReason(warehouseAnswer.status, warehouseAnswer.detail)}.`,
			});
		}
		return lines;
	});
	const loading = $derived(
		listings.some(({ read }) => read.current === undefined) ||
			(warehouseRead !== null && warehouseAnswer === undefined),
	);

	const own = $derived(listings[0]?.read.current);
	// Every can_* action the model defines on this object, held or not: what may be checked.
	const relations = $derived(own?.ok ? own.data.grants.map((g) => g.relation) : []);

	let subject = $state('');
</script>

{#snippet levelLink(level: Level)}
	{@const name = `${level.kind} ${levelName(level)}`}
	{@const at = encodeURIComponent(level.id)}
	{#if level.kind === 'project'}
		<a href={resolve('/projects/[project]', { project: at })}>{name}</a>
	{:else if level.kind === 'warehouse'}
		<a href={resolve('/catalog/warehouses/[id]', { id: at })}>{name}</a>
	{:else if level.kind === 'namespace'}
		<a href={resolve('/catalog/namespaces/[id]', { id: at })}>{name}</a>
	{:else}
		<a href={resolve('/catalog/tables/[table]', { table: at })}>{name}</a>
	{/if}
{/snippet}

<div class="flex flex-col gap-3" data-testid="access-grants">
	{#if rows.length > 0}
		<table class="acl">
			<thead><tr><th>action</th><th>who</th><th>held on</th></tr></thead>
			<tbody>
				{#each rows as row (`${row.level.kind}:${row.level.id}:${row.relation}`)}
					<tr>
						<td class="mono rel">{row.relation}</td>
						<!-- One chip per holder, the full subject with a copy control: no directory resolves
						     an id to a name, and the raw value is what a grant or a support ticket needs. -->
						<td class="whos">
							{#each row.users as user (user)}
								{#if user === '*'}
									<span class="who mono wild">everyone (*)</span>
								{:else}
									<Subject
										value={user}
										class="bg-muted border-border mr-1 mb-[3px] rounded-sm border px-1.5"
									/>
								{/if}
							{/each}
						</td>
						<td class="held">
							{#if row.own}
								this {kind}
							{:else}
								{@render levelLink(row.level)}
							{/if}
						</td>
					</tr>
				{/each}
			</tbody>
		</table>
	{:else if !loading}
		<p class="mut">No one you can see holds an action on this {kind} at any level shown.</p>
	{/if}
	{#each notes as note (note.key)}
		<p class="mut">{note.text}</p>
	{/each}
	{#if loading}
		<p class="mut">Reading who holds access…</p>
	{/if}

	<section class="sub">
		<h3>Why</h3>
		{#if own?.ok}
			<WhyAccess {levels} {project} {relations} />
		{:else if own !== undefined}
			<p class="mut">
				Asking why someone holds an action here needs the same grant as seeing who holds it here.
			</p>
		{/if}
	</section>

	<section class="sub">
		<h3>Grant or revoke</h3>
		<GrantForm
			{kind}
			{project}
			bind:subject
			{permissions}
			knownSubjects={rows.flatMap((r) => r.users)}
			grant={(user, relation) => grantAccess({ kind, id, user, relation })}
			revoke={(user, relation) => revokeAccess({ kind, id, user, relation })}
		/>
	</section>
</div>

<style>
	.mut {
		color: var(--muted-foreground);
		font-size: 12px;
		margin: 0;
	}
	.sub {
		border-top: 1px solid color-mix(in srgb, var(--border) 55%, transparent);
		padding-top: 8px;
	}
	h3 {
		color: var(--muted-foreground);
		font-size: 11px;
		font-weight: 500;
		letter-spacing: 0.05em;
		text-transform: uppercase;
		margin: 0 0 6px;
	}
	.acl {
		border-collapse: collapse;
		font-size: 12px;
	}
	.acl th {
		text-align: left;
		color: var(--muted-foreground);
		font-weight: 500;
		padding: 2px 14px 2px 0;
	}
	.acl td {
		padding: 2px 14px 2px 0;
		vertical-align: top;
	}
	.rel {
		color: var(--muted-foreground);
		white-space: nowrap;
	}
	.held {
		white-space: nowrap;
	}
	.held a {
		color: var(--foreground);
	}
	.whos {
		display: flex;
		flex-wrap: wrap;
		gap: 4px;
		align-items: center;
	}
	.who {
		display: inline-block;
		background: var(--muted);
		border: 1px solid var(--border);
		border-radius: var(--radius-sm);
		padding: 0 6px;
		margin: 0 4px 3px 0;
	}
	.who.wild {
		border-color: color-mix(in srgb, var(--warning) 55%, var(--border));
	}
</style>
