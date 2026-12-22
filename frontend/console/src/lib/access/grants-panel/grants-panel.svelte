<script lang="ts">
	import Link from '#lib/Link.svelte';
	// An object's Access page: the grants held on it and on each container, who can do each action, why, and
	// grant or revoke. The grants held come from each level's `access/graph`. `access/list` will not do there:
	// it includes inherited access, so every level would name the same people.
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
	import { endsInWords, levelName, levelsOf, refusalReason, type Level } from '../levels.ts';
	import GrantsWithin from './grants-within.svelte';
	import { fetchProjectRoles, roleIdOf } from '#lib/remote/people.api.ts';
	import WhyAccess from './why-access.svelte';
	import Since from '../Since.svelte';
	import * as Collapsible from '@ui-kit/core/collapsible';
	import { ChevronRight } from '@lucide/svelte';
	import DeclaredInGit, { DECLARED_GRANT_REASON } from '#lib/data/DeclaredInGit.svelte';
	import * as Alert from '@ui-kit/core/alert';
	import { Badge } from '@ui-kit/core/badge';
	import * as Empty from '@ui-kit/core/empty';
	import { Spinner } from '@ui-kit/core/spinner';
	import * as Table from '@ui-kit/core/table';

	const SECTION = 'border-border/55 flex flex-col gap-1.5 border-t pt-2';
	const HEADING = 'text-muted-foreground m-0 text-[0.6875rem] tracking-[0.05em] uppercase';

	let { kind, id }: { kind: GrantKind; id: string } = $props();

	const chain = $derived(levelsOf(kind, id));
	// Only the warehouse's record names the project.
	const warehouse = $derived(chain.find((l) => l.kind === 'warehouse')?.id ?? null);
	const warehouseRead = $derived(warehouse === null ? null : fetchWarehouse(warehouse));
	const warehouseAnswer = $derived(warehouseRead?.current);
	const project = $derived(
		kind === 'project' ? id : warehouseAnswer?.ok ? warehouseAnswer.data.project : null,
	);
	const levels = $derived<Level[]>(
		kind === 'project' || project === null ? chain : [...chain, { kind: 'project', id: project }],
	);

	const graphs = $derived(levels.map((level) => ({ level, read: fetchAccessGraph(level) })));
	// Read while its section is closed too: Why takes its actions from it.
	const effectiveRead = $derived(fetchAccess({ kind, id }));
	const effective = $derived(effectiveRead.current);
	const rolesRead = $derived(project === null ? null : fetchProjectRoles(project));
	const roleNames = $derived.by(() => {
		const answer = rolesRead?.current;
		return new Map(answer?.ok ? answer.data.map((r) => [r.id, r.name]) : []);
	});
	const permsRead = $derived(fetchMyPermissions({ kind, id }));
	const permissions = $derived(permsRead.current?.ok ? permsRead.current.data.permissions : null);
	const permissionsUnread = $derived(
		permsRead.current && !permsRead.current.ok
			? refusalReason(permsRead.current.status, permsRead.current.detail)
			: null,
	);

	/** The edges a graph answers for the object's own container. */
	const CONTAINER: readonly string[] = ['parent', 'project'];
	/** Whether an edge's source holds a grant: a person or machine, or a userset (`role:<id>#assignee`). The
	 *  graph also answers structural tuples (`child`, `admin_revision`), whose source is an object. */
	function isGrantee(source: string): boolean {
		return source.startsWith('user:') || source.includes('#');
	}
	// The grants git declares. A level whose declaration the reader may not read marks nothing.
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
	/** Those on this object itself, each `<principal key> <rung>`. */
	const declaredHere = $derived(
		new Set(
			[...declared]
				.filter((k) => k.startsWith(`${kind}:${id} `))
				.map((k) => k.slice(`${kind}:${id} `.length)),
		),
	);

	type Row = {
		level: Level;
		own: boolean;
		subject: string;
		rung: string;
		/** When the grant ends, in words. */
		ends: string | null;
		since: string | null;
	};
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
				.map((e) => ({
					level,
					own: i === 0,
					subject: principalKey(e.source),
					rung: e.relation,
					ends: endsInWords(e.expires_at, Date.now()),
					since: e.since ?? null,
				}));
		}),
	);
	/** One line for each level whose grants could not be read. */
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
	const effectiveSummary = $derived.by(() => {
		const what = 'Who can do each action, inherited access included';
		if (effective === undefined) return `${what} (reading…)`;
		if (!effective.ok) return `${what}: ${refusalReason(effective.status, effective.detail)}`;
		return `${what} (${held.length} ${held.length === 1 ? 'action' : 'actions'})`;
	});
	// Every action the model defines on this object, held or not.
	const relations = $derived(effective?.ok ? effective.data.grants.map((g) => g.relation) : []);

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
	{#if user === '*'}
		<Badge variant="warning">everyone (*)</Badge>
	{:else}
		{@const name = subjectName(user)}
		{#if name}<span class="mr-1">{name}</span>{/if}
		<Subject value={user} class="bg-muted border-border mr-1 mb-[3px] rounded-sm border px-1.5" />
	{/if}
{/snippet}

{#snippet heading(text: string)}
	<h3 class={HEADING}>{text}</h3>
{/snippet}

<div class="flex flex-col gap-3 text-[0.8125rem]" data-testid="access-grants">
	<section class="flex flex-col gap-1.5" data-testid="grants-held">
		{@render heading('Grants held')}
		<p class="text-muted-foreground">
			Each grant on this {kind} and on what contains it, at the level it is made.
		</p>
		{#if rows.length > 0}
			<Table.Root class="w-auto text-[0.8125rem]">
				<Table.Header>
					<Table.Row>
						<Table.Head class="pl-0">who</Table.Head>
						<Table.Head>access level</Table.Head>
						<Table.Head>held on</Table.Head>
						<Table.Head class="max-sm:hidden">since</Table.Head>
					</Table.Row>
				</Table.Header>
				<Table.Body>
					{#each rows as row (`${row.level.kind}:${row.level.id}:${row.subject}:${row.rung}`)}
						<!-- The flex box goes inside the cell: a cell made a flex box itself is no table cell, and the
						     row's baselines no longer line up. -->
						<Table.Row class="hover:bg-transparent">
							<Table.Cell class="pl-0 align-baseline whitespace-normal">
								<div class="flex flex-wrap items-baseline gap-1">{@render who(row.subject)}</div>
							</Table.Cell>
							<Table.Cell class="text-muted-foreground align-baseline font-mono whitespace-normal">
								{row.rung}
								{#if row.ends}<span class="block font-sans">{row.ends}</span>{/if}
								{#if declared.has(declaredKey(row.level, row.subject, row.rung))}
									<DeclaredInGit reason={DECLARED_GRANT_REASON} />
								{/if}
							</Table.Cell>
							<Table.Cell class="align-baseline whitespace-normal [overflow-wrap:anywhere]">
								{#if row.own}
									this {kind}
								{:else}
									{@render levelLink(row.level)}
								{/if}
								<Since at={row.since} phone />
							</Table.Cell>
							<Table.Cell class="text-muted-foreground align-baseline max-sm:hidden">
								<Since at={row.since} />
							</Table.Cell>
						</Table.Row>
					{/each}
				</Table.Body>
			</Table.Root>
		{:else if !loading}
			<Empty.Root size="sm" align="start" class="py-1">
				<Empty.Description>
					No grant you can see is held on this {kind} or on what contains it.
				</Empty.Description>
			</Empty.Root>
		{/if}
		{#each notes as note (note.key)}
			<Alert.Root variant="info" size="sm"><Alert.Title>{note.text}</Alert.Title></Alert.Root>
		{/each}
		{#if loading}
			<Spinner label="Reading the grants held…" showLabel />
		{/if}
	</section>

	{#if kind === 'warehouse' || kind === 'namespace'}
		<section class={SECTION} data-testid="grants-within">
			{@render heading(`Grants inside this ${kind}`)}
			{#key `${kind}:${id}`}
				<GrantsWithin {kind} {id} mayRevoke={permissions?.can_revoke_grant === true} {who} />
			{/key}
		</section>
	{/if}

	<section class={SECTION} data-testid="grants-effective">
		<Collapsible.Root>
			<h3 class={HEADING}>
				<Collapsible.Trigger
					class="group hover:text-foreground focus-visible:outline-ring inline-flex cursor-pointer items-center gap-1 text-left uppercase focus-visible:outline-2 focus-visible:outline-offset-2"
				>
					<ChevronRight
						size={12}
						class="transition-transform group-data-[state=open]:rotate-90"
						aria-hidden="true"
					/>
					{effectiveSummary}
				</Collapsible.Trigger>
			</h3>
			<Collapsible.Content class="flex flex-col gap-1.5">
				<p class="text-muted-foreground">
					On this {kind}, including access inherited from what contains it and through roles.
				</p>
				<!-- The summary line says it when the listing is still out or was refused. -->
				{#if effective?.ok}
					{#if held.length > 0}
						<Table.Root class="w-auto text-[0.8125rem]">
							<Table.Header>
								<Table.Row>
									<Table.Head class="pl-0">action</Table.Head>
									<Table.Head>who</Table.Head>
								</Table.Row>
							</Table.Header>
							<Table.Body>
								{#each held as grant (grant.relation)}
									<Table.Row class="hover:bg-transparent">
										<Table.Cell class="text-muted-foreground pl-0 align-baseline font-mono">
											{grant.relation}
										</Table.Cell>
										<Table.Cell class="align-baseline whitespace-normal">
											<div class="flex flex-wrap items-baseline gap-1">
												{#each grant.users as user (user)}{@render who(user)}{/each}
											</div>
										</Table.Cell>
									</Table.Row>
								{/each}
							</Table.Body>
						</Table.Root>
					{:else}
						<Empty.Root size="sm" align="start" class="py-1">
							<Empty.Description>No one you can see can act on this {kind}.</Empty.Description>
						</Empty.Root>
					{/if}
					{#if effective.data.truncated}
						<Alert.Root variant="info" size="sm">
							<Alert.Title>
								These lists may be incomplete, so there may be more who can act than are shown.
							</Alert.Title>
						</Alert.Root>
					{/if}
				{/if}
			</Collapsible.Content>
		</Collapsible.Root>
	</section>

	<section class={SECTION}>
		{@render heading('Why')}
		{#if effective?.ok}
			<WhyAccess {levels} {project} {relations} />
		{:else if effective !== undefined}
			<p class="text-muted-foreground">
				Asking why someone holds an action here needs the same grant as seeing who holds it here.
			</p>
		{/if}
	</section>

	<section class={SECTION}>
		{@render heading('Grant or revoke')}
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
