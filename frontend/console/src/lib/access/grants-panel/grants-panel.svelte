<script lang="ts">
	import Link from '#lib/Link.svelte';
	// An object's Access, read as it renders. First the grants HELD at each level: the direct tuples on
	// the object and on each container (its namespaces, its warehouse, its project), read from each
	// level's `access/graph`, which answers the object's own tuples and no inherited holder. Then who can
	// do each action here, inheritance included, from the object's own `access/list` (OpenFGA's ListUsers
	// over every `can_*`): the effective view, which names the same people at every level it is read on,
	// so it is read on the object alone, and drawn closed under a one-line summary. Then why a picked person or role may act, and grant and revoke.
	// A level whose read the catalog refuses, or that fails, is one line naming that level and why.
	import { page } from '$app/state';
	import { objectHref, projectHref, scopeOf } from '#lib/scope.ts';
	import { Subject } from '../identity/index.ts';
	import { principalKey } from '../principal.ts';
	import { GrantForm } from '../grant-form/index.ts';
	import {
		fetchAccess,
		fetchAccessGraph,
		fetchDeclaredGrants,
		fetchMyPermissions,
		hasDeclaredGrants,
		grantAccess,
		revokeAccess,
	} from '#lib/data/remote/access-objects.api.ts';
	import { fetchWarehouse } from '#lib/data/remote/warehouses.api.ts';
	import type { GrantKind } from '#lib/data/namespace.ts';
	import { levelName, levelsOf, refusalReason, type Level } from '../levels.ts';
	import { fetchProjectRoles, roleIdOf } from '#lib/remote/people.api.ts';
	import WhyAccess from './why-access.svelte';
	import * as Collapsible from '@riksarkivet/ui/collapsible';
	import { ChevronRight } from '@lucide/svelte';
	import DeclaredInGit, { DECLARED_GRANT_REASON } from '#lib/data/DeclaredInGit.svelte';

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
	// The caller's own verdicts decide which of Grant and Revoke render; a read still out or refused
	// renders neither, and a refused one says why.
	const permsRead = $derived(fetchMyPermissions({ kind, id }));
	const permissions = $derived(permsRead.current?.ok ? permsRead.current.data.permissions : null);
	const permissionsUnread = $derived(
		permsRead.current && !permsRead.current.ok
			? refusalReason(permsRead.current.status, permsRead.current.detail)
			: null,
	);

	/** The container edges a graph answers beside its grants: the object's own `parent` or `project`. */
	const CONTAINER: readonly string[] = ['parent', 'project'];
	/** Whether an edge's source can hold a grant: a person (`user:…`) or a userset (`role:<id>#assignee`,
	 *  `project:<p>#member`). The graph also answers the model's structural tuples into the object (its
	 *  `child` tables and namespaces, a project's `admin_revision`), whose source is an object, not a grantee. */
	function isGrantee(source: string): boolean {
		return source.startsWith('user:') || source.includes('#');
	}
	// What git declares at each level that has `access/declared`: such a grant is shown as git's, and the
	// form offers no revoke of it. A level whose declaration is not the reader's to read marks nothing.
	const declaredReads = $derived(
		levels.flatMap((level) =>
			hasDeclaredGrants(level.kind)
				? [{ level, read: fetchDeclaredGrants({ kind: level.kind, id: level.id }) }]
				: [],
		),
	);
	const declaredKey = (level: Level, subject: string, rung: string): string =>
		`${level.kind}:${level.id} ${principalKey(subject)} ${rung}`;
	const declared = $derived(
		new Set(
			declaredReads.flatMap(({ level, read }) => {
				const answer = read.current;
				return answer?.ok ? answer.data.map((g) => declaredKey(level, g.grantee, g.relation)) : [];
			}),
		),
	);
	/** The rungs git declares on this object itself, by subject key and rung, for the form. */
	const declaredHere = $derived(
		new Set(
			[...declared]
				.filter((k) => k.startsWith(`${kind}:${id} `))
				.map((k) => k.slice(`${kind}:${id} `.length)),
		),
	);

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
				.map((e) => ({ level, own: i === 0, subject: principalKey(e.source), rung: e.relation }));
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
	/** The closed section's one line: what it is and, once answered, how many actions it lists. */
	const effectiveSummary = $derived.by(() => {
		const what = 'Who can do each action, inherited access included';
		if (effective === undefined) return `${what} (reading…)`;
		if (!effective.ok) return `${what}: ${refusalReason(effective.status, effective.detail)}`;
		return `${what} (${held.length} ${held.length === 1 ? 'action' : 'actions'})`;
	});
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
	{#if level.kind === 'project'}
		<Link href={projectHref(level.id)}>{name}</Link>
	{:else}
		<Link href={objectHref(scopeOf(page.params), level.kind, level.id)}>{name}</Link>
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
							<td><div class="whos">{@render who(row.subject)}</div></td>
							<td class="mono rel">
								{row.rung}
								{#if declared.has(declaredKey(row.level, row.subject, row.rung))}
									<DeclaredInGit reason={DECLARED_GRANT_REASON} />
								{/if}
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
			<p class="mut">No grant you can see is held on this {kind} or on what contains it.</p>
		{/if}
		{#each notes as note (note.key)}
			<p class="mut">{note.text}</p>
		{/each}
		{#if loading}
			<p class="mut">Reading the grants held…</p>
		{/if}
	</section>

	<!-- Closed by default: it repeats the principals the grants above already name across every action,
	     and would push Why and Grant or revoke far down. Its read is made as the panel renders all the
	     same, since Why offers these actions and is gated on the same listing. -->
	<section class="sub" data-testid="grants-effective">
		<Collapsible.Root>
			<h3>
				<Collapsible.Trigger class="summary">
					<ChevronRight size={12} class="chev" aria-hidden="true" />
					{effectiveSummary}
				</Collapsible.Trigger>
			</h3>
			<Collapsible.Content>
				<p class="mut">
					On this {kind}, including access inherited from what contains it and through roles.
				</p>
				<!-- A listing still out or refused is said in the summary line, so the closed section never
				     hides it. -->
				{#if effective?.ok}
					{#if held.length > 0}
						<table class="acl">
							<thead><tr><th>action</th><th>who</th></tr></thead>
							<tbody>
								{#each held as grant (grant.relation)}
									<tr>
										<td class="mono rel">{grant.relation}</td>
										<td
											><div class="whos">
												{#each grant.users as user (user)}{@render who(user)}{/each}
											</div></td
										>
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
			</Collapsible.Content>
		</Collapsible.Root>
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
			{permissionsUnread}
			knownSubjects={rows.map((r) => r.subject)}
			declared={declaredHere}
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
	h3 :global(.summary) {
		display: inline-flex;
		align-items: center;
		gap: 4px;
		font: inherit;
		letter-spacing: inherit;
		text-transform: inherit;
		color: inherit;
		background: none;
		border: none;
		padding: 0;
		cursor: pointer;
		text-align: left;
	}
	h3 :global(.summary:hover) {
		color: var(--foreground);
	}
	h3 :global(.summary:focus-visible) {
		outline: 2px solid var(--ring);
		outline-offset: 2px;
	}
	h3 :global(.summary[data-state='open'] .chev) {
		transform: rotate(90deg);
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
		max-width: 100%;
	}
	.acl th {
		text-align: left;
		color: var(--muted-foreground);
		font-weight: 500;
		padding: 2px 14px 2px 0;
	}
	/* Every cell of a row starts on its first line's baseline, so a grant reads across as one line
	   however far its who wraps. Each cell stays a table cell, never a flex box: a flex box is no
	   cell, and its row's other cells then line up against an anonymous one. */
	.acl td {
		padding: 2px 14px 2px 0;
		vertical-align: baseline;
	}
	.rel {
		color: var(--muted-foreground);
		white-space: nowrap;
	}
	.held {
		overflow-wrap: anywhere;
	}
	.held :global(a) {
		color: var(--foreground);
	}
	.whos {
		display: flex;
		flex-wrap: wrap;
		gap: 4px;
		align-items: baseline;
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
