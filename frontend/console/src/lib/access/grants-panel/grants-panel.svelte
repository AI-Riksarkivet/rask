<script lang="ts">
	// An object's Access, read as it renders. First the grants HELD at each level: the direct tuples on
	// the object and on each container (its namespaces, its warehouse, its project), read from each
	// level's `access/graph`, which answers the object's own tuples and no inherited holder. Then who can
	// do each action here, inheritance included, from the object's own `access/list` (OpenFGA's ListUsers
	// over every `can_*`): the effective view, which names the same people at every level it is read on,
	// so it is read on the object alone. Then why a picked person or role may act, and grant and revoke.
	// A level whose read the catalog refuses, or that fails, is one line naming that level and why.
	import { resolve } from '$app/paths';
	import { Subject } from '../identity/index.ts';
	import { GrantForm } from '../grant-form/index.ts';
	import {
		fetchAccess,
		fetchAccessGraph,
		fetchMyPermissions,
		grantAccess,
		revokeAccess,
	} from '#lib/data/remote/access-objects.api.ts';
	import { fetchWarehouse } from '#lib/data/remote/warehouses.api.ts';
	import type { GrantKind } from '#lib/data/namespace.ts';
	import { levelName, levelsOf, refusalReason, type Level } from '../levels.ts';
	import { fetchProjectRoles, roleIdOf } from '#lib/remote/people.api.ts';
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

	// Each level's direct tuples; the why-graph reads the same instances, so nothing is read twice.
	const graphs = $derived(levels.map((level) => ({ level, read: fetchAccessGraph(level) })));
	// Who can do each action here, inheritance included: the object's own listing only.
	const effectiveRead = $derived(fetchAccess({ kind, id }));
	const effective = $derived(effectiveRead.current);
	const rolesRead = $derived(project === null ? null : fetchProjectRoles(project));
	const roleNames = $derived.by(() => {
		const answer = rolesRead?.current;
		return new Map(answer?.ok ? answer.data.map((r) => [r.id, r.name]) : []);
	});
	// The caller's own verdicts gate Grant and Revoke; an unanswered read leaves them live.
	const permsRead = $derived(fetchMyPermissions({ kind, id }));
	const permissions = $derived(permsRead.current?.ok ? permsRead.current.data.permissions : null);

	/** The container edges a graph answers beside its grants: the object's own `parent` or `project`. */
	const CONTAINER: readonly string[] = ['parent', 'project'];
	/** Whether an edge's source can hold a grant: a person (`user:…`) or a userset (`role:<id>#assignee`,
	 *  `project:<p>#member`). The graph also answers the model's structural tuples into the object (its
	 *  `child` tables and namespaces, a project's `admin_revision`), whose source is an object, not a grantee. */
	function isGrantee(source: string): boolean {
		return source.startsWith('user:') || source.includes('#');
	}
	/** The principal key a stored `user:` id names (the catalog's `subject_of`: the id percent-decoded), the
	 *  form the listing shows and every access door takes back; a userset passes as written. */
	function grantee(source: string): string {
		if (!source.startsWith('user:')) return source;
		const id = source.slice('user:'.length);
		try {
			return decodeURIComponent(id);
		} catch {
			return id;
		}
	}

	type Row = { level: Level; own: boolean; subject: string; rung: string };
	const rows = $derived(
		graphs.flatMap(({ level, read }, i): Row[] => {
			const answer = read.current;
			if (!answer?.ok) return [];
			const g = answer.data;
			return g.edges
				.filter(
					(e) =>
						e.target === g.object &&
						e.source !== g.object &&
						!CONTAINER.includes(e.relation) &&
						isGrantee(e.source),
				)
				.map((e) => ({ level, own: i === 0, subject: grantee(e.source), rung: e.relation }));
		}),
	);
	/** One line per level that did not answer its grants, naming the level and why. */
	const notes = $derived.by(() => {
		const lines: { key: string; text: string }[] = [];
		graphs.forEach(({ level, read }, i) => {
			const answer = read.current;
			const where = i === 0 ? `this ${kind}` : `${level.kind} ${levelName(level)}`;
			if (answer !== undefined && !answer.ok) {
				lines.push({
					key: `${level.kind}:${level.id}`,
					text: `Grants held on ${where}: ${refusalReason(answer.status, answer.detail)}.`,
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
		graphs.some(({ read }) => read.current === undefined) ||
			(warehouseRead !== null && warehouseAnswer === undefined),
	);

	const held = $derived(
		effective?.ok ? effective.data.grants.filter((g) => g.users.length > 0) : [],
	);
	// Every can_* action the model defines on this object, held or not: what may be checked.
	const relations = $derived(effective?.ok ? effective.data.grants.map((g) => g.relation) : []);

	/** A role subject by its name, as the project's roles read answers it. */
	const subjectName = (subject: string): string | null => {
		const role = roleIdOf(subject);
		return role === null ? null : `role ${roleNames.get(role) ?? role}`;
	};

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

{#snippet who(user: string)}
	<!-- The full subject with a copy control: no directory resolves an id to a name, and the raw value
	     is what a grant or a support ticket needs. A role is named too, beside its id. -->
	{#if user === '*'}
		<span class="who mono wild">everyone (*)</span>
	{:else}
		{@const name = subjectName(user)}
		{#if name}<span class="role">{name}</span>{/if}
		<Subject value={user} class="bg-muted border-border mr-1 mb-[3px] rounded-sm border px-1.5" />
	{/if}
{/snippet}

<div class="flex flex-col gap-3" data-testid="access-grants">
	<section class="sub first" data-testid="grants-held">
		<h3>Grants held</h3>
		<p class="mut">Each grant on this {kind} and on what contains it, at the level it is made.</p>
		{#if rows.length > 0}
			<table class="acl">
				<thead><tr><th>who</th><th>rung</th><th>held on</th></tr></thead>
				<tbody>
					{#each rows as row (`${row.level.kind}:${row.level.id}:${row.subject}:${row.rung}`)}
						<tr>
							<td class="whos">{@render who(row.subject)}</td>
							<td class="mono rel">{row.rung}</td>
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
			<p class="mut">No grant you can see is held on this {kind} or on what contains it.</p>
		{/if}
		{#each notes as note (note.key)}
			<p class="mut">{note.text}</p>
		{/each}
		{#if loading}
			<p class="mut">Reading the grants held…</p>
		{/if}
	</section>

	<section class="sub" data-testid="grants-effective">
		<h3>Who can do each action</h3>
		<p class="mut">
			On this {kind}, including access inherited from what contains it and through roles.
		</p>
		{#if effective === undefined}
			<p class="mut">Reading who can act here…</p>
		{:else if !effective.ok}
			<p class="mut">
				Who can act on this {kind}: {refusalReason(effective.status, effective.detail)}.
			</p>
		{:else}
			{#if held.length > 0}
				<table class="acl">
					<thead><tr><th>action</th><th>who</th></tr></thead>
					<tbody>
						{#each held as grant (grant.relation)}
							<tr>
								<td class="mono rel">{grant.relation}</td>
								<td class="whos">
									{#each grant.users as user (user)}{@render who(user)}{/each}
								</td>
							</tr>
						{/each}
					</tbody>
				</table>
			{:else}
				<p class="mut">No one you can see can act on this {kind}.</p>
			{/if}
			{#if effective.data.truncated}
				<p class="mut">
					The catalog cut these lists at its ceiling, so more can act than are shown.
				</p>
			{/if}
		{/if}
	</section>

	<section class="sub">
		<h3>Why</h3>
		{#if effective?.ok}
			<WhyAccess {levels} {project} {relations} />
		{:else if effective !== undefined}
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
			knownSubjects={rows.map((r) => r.subject)}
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
	.sub.first {
		border-top: none;
		padding-top: 0;
	}
	.role {
		font-size: 12px;
		margin-right: 4px;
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
