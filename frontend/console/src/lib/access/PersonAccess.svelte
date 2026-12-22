<script lang="ts">
	// Everything one person or account holds by a grant of its own, by object, and the one action that takes it all away.
	// The address names the person, as `?person=`. Only an estate admin may read this.
	import * as Alert from '@ui-kit/core/alert';
	import { Button } from '@ui-kit/core/button';
	import { ConfirmByName } from '@ui-kit/core/confirm-by-name';
	import { Spinner } from '@ui-kit/core/spinner';
	import * as Table from '@ui-kit/core/table';
	import { UserX } from '@lucide/svelte';
	import { goto } from '$app/navigation';
	import { page } from '$app/state';
	import type { Tuple } from '../access';
	import { catalogPath } from '#lib/catalog-trail.ts';
	import Link from '#lib/Link.svelte';
	import PrincipalField from '#lib/people/PrincipalField.svelte';
	import { plural } from '#lib/plural.ts';
	import { failedInWords } from '#lib/projects.ts';
	import { namespaceHref, projectHref, tableHref, warehouseHref } from '#lib/scope.ts';
	import {
		fetchAccessModel,
		fetchHop,
		fetchRoleName,
		offboardPrincipal,
	} from '../remote/access.api';
	import { principalLabel } from '#lib/remote/principal-names.svelte.ts';
	import { Subject } from './identity/index.ts';
	import { subjectForms } from './model-graph';
	import { isPrincipalKey } from './principal-names.ts';
	import { principalKey, storeSubject } from './principal.ts';
	import Since from './Since.svelte';
	import { timeBoxLabel } from './time-box.ts';

	const person = $derived(page.url.searchParams.get('person') ?? '');
	const named = $derived(isPrincipalKey(person));
	const label = $derived(named ? principalLabel(person).text : person);

	const modelRead = fetchAccessModel();
	const model = $derived(modelRead.current?.ok ? modelRead.current.data : null);
	const heldRead = $derived(
		named && model !== null
			? fetchHop({ node: storeSubject(person), forms: subjectForms(model.dsl, 'user') })
			: null,
	);
	const held = $derived(heldRead?.current);
	const failure = $derived(
		modelRead.current?.ok === false ? modelRead.current : held?.ok === false ? held : null,
	);

	/** From the widest object to the narrowest; any other type comes after these. */
	const KINDS = ['estate', 'project', 'role', 'warehouse', 'namespace', 'table'];
	function rankOf(kind: string): number {
		const at = KINDS.indexOf(kind);
		return at < 0 ? KINDS.length : at;
	}

	type Held = { object: string; kind: string; id: string; name: string | null; tuples: Tuple[] };
	const objects = $derived.by((): Held[] => {
		const own = (held?.ok ? held.data.tuples : []).filter((t) => t.user === storeSubject(person));
		return [...Map.groupBy(own, (t) => t.object)]
			.map(([object, tuples]): Held => {
				const colon = object.indexOf(':');
				return {
					object,
					kind: object.slice(0, colon),
					id: object.slice(colon + 1),
					name: tuples[0]?.name ?? null,
					tuples,
				};
			})
			.sort(
				(a, b) => rankOf(a.kind) - rankOf(b.kind) || (a.name ?? a.id).localeCompare(b.name ?? b.id),
			);
	});
	const roleReads = $derived(
		new Map(objects.filter((o) => o.kind === 'role').map((o) => [o.id, fetchRoleName(o.id)])),
	);

	type Place = { path: string; href: string | null; unnamed?: string };
	/** The object's path, its page where it has one, and why it is shown by its id where it is. */
	function placeOf({ kind, id, name }: Held): Place {
		if (kind === 'role') {
			const role = roleReads.get(id)?.current;
			if (role === undefined) return { path: id, href: null };
			return role.ok
				? { path: `${role.project} › ${role.name}`, href: projectHref(role.project, 'roles') }
				: { path: id, href: null, unnamed: `Its name could not be read: ${role.reason}.` };
		}
		if (kind === 'project') return { path: id, href: projectHref(id, 'access') };
		// An object's page moves itself under the project that holds it.
		if (kind === 'warehouse') return { path: catalogPath(id), href: warehouseHref(null, id) };
		if (name === null)
			return {
				path: id,
				href: null,
				...(kind === 'table' || kind === 'namespace'
					? { unnamed: 'The catalog gave no name for it: it may be dropped.' }
					: {}),
			};
		if (kind === 'table') return { path: catalogPath(name), href: tableHref(null, name) };
		if (kind === 'namespace') return { path: catalogPath(name), href: namespaceHref(null, name) };
		return { path: catalogPath(name), href: null };
	}

	const levelOf = (tuple: Tuple): string => {
		const box = timeBoxLabel(tuple.condition, model?.conditions ?? {});
		return box ? `${tuple.relation} ${box}` : tuple.relation;
	};

	const grants = $derived(objects.reduce((n, o) => n + o.tuples.length, 0));
	const partial = $derived(held?.ok === true && held.data.truncated);

	function choose(value: string): void {
		done = null;
		const url = new URL(page.url.href);
		url.searchParams.set('person', principalKey(value.trim()));
		// eslint-disable-next-line svelte/no-navigation-without-resolve -- the current page's own URL naming another person
		void goto(url, { reset: false });
	}

	let open = $state(false);
	let busy = $state(false);
	let refusal = $state<string | null>(null);
	/** What the last removal did, and to whom. */
	let done = $state.raw<{ person: string; revoked: number } | null>(null);

	async function takeAway(): Promise<void> {
		if (busy) return;
		const target = person;
		busy = true;
		refusal = null;
		try {
			const result = await offboardPrincipal(target);
			if (result.ok) {
				done = { person: target, revoked: result.data.revoked };
				open = false;
			} else
				refusal =
					result.status === 0
						? 'The catalog did not answer, so some grants may already be revoked. Try again to finish.'
						: result.detail;
		} finally {
			busy = false;
		}
	}
</script>

<section class="flex flex-col gap-4" aria-labelledby="person-heading">
	<h2 id="person-heading" class="text-base">What one person holds</h2>
	<div class="flex max-w-xl">
		<PrincipalField bind:value={() => person, choose} label="Person or account" searchable />
	</div>

	{#if done?.person === person}
		<Alert.Root variant="success" size="sm">
			<Alert.Title>{plural(done.revoked, 'grant')} revoked. The removal is on record.</Alert.Title>
		</Alert.Root>
	{/if}

	{#if person === ''}
		<p class="text-muted-foreground max-w-[78ch] text-sm">
			Find a person by name or email, or paste a principal key, to see every grant made to them.
		</p>
	{:else if !named}
		<Alert.Root variant="warning" size="sm">
			<Alert.Title
				>{person} is no principal key. One reads like dex~08a8684b, or kubernetes~system:serviceaccount:…</Alert.Title
			>
		</Alert.Root>
	{:else if failure}
		<Alert.Root variant="destructive" size="sm">
			<Alert.Title>What they hold could not be read: {failedInWords(failure)}.</Alert.Title>
		</Alert.Root>
	{:else if held === undefined}
		<Spinner label="Reading what they hold…" showLabel />
	{:else if objects.length === 0}
		<p class="text-sm"><Subject value={person} /> holds nothing directly.</p>
	{:else}
		<div class="flex flex-wrap items-center gap-x-4 gap-y-2">
			<p class="text-sm" data-testid="person-summary">
				<Subject value={person} /> holds {plural(grants, 'grant')} on {plural(
					objects.length,
					'object',
				)}{partial ? ', and more than this page reads' : ''}. A role also brings whatever the role
				is granted.
			</p>
			<Button
				variant="destructive"
				size="sm"
				onclick={() => {
					refusal = null;
					open = true;
				}}
			>
				<UserX aria-hidden="true" /> Take all access away
			</Button>
		</div>
		<Table.Root aria-labelledby="person-heading">
			<Table.Header>
				<Table.Row>
					<Table.Head>Kind</Table.Head>
					<Table.Head>Object</Table.Head>
					<Table.Head>Access level</Table.Head>
					<Table.Head class="max-sm:hidden">Since</Table.Head>
				</Table.Row>
			</Table.Header>
			<Table.Body>
				{#each objects as row (row.object)}
					{@const place = placeOf(row)}
					<!-- One line for each grant, under the object it is on. -->
					{#each row.tuples as tuple, i (tuple.relation)}
						<Table.Row class="hover:bg-transparent">
							{#if i === 0}
								<Table.Cell rowspan={row.tuples.length} class="text-muted-foreground align-baseline"
									>{row.kind.replaceAll('_', ' ')}</Table.Cell
								>
								<Table.Cell
									rowspan={row.tuples.length}
									class="min-w-40 align-baseline font-mono whitespace-normal [overflow-wrap:anywhere]"
								>
									{#if place.href}<Link href={place.href}>{place.path}</Link
										>{:else}{place.path}{/if}
									{#if place.unnamed}
										<span class="text-muted-foreground block font-sans">{place.unnamed}</span>
									{/if}
								</Table.Cell>
							{/if}
							<Table.Cell class="align-baseline font-mono whitespace-normal"
								>{levelOf(tuple)}<Since at={tuple.since} phone /></Table.Cell
							>
							<Table.Cell class="text-muted-foreground align-baseline max-sm:hidden"
								><Since at={tuple.since} /></Table.Cell
							>
						</Table.Row>
					{/each}
				{/each}
			</Table.Body>
		</Table.Root>
	{/if}
</section>

<ConfirmByName
	bind:open
	title="Take all access away from {label}"
	name={label}
	actionLabel="Take all access away"
	{busy}
	error={refusal}
	onconfirm={takeAway}
>
	This revokes {partial ? 'every grant' : plural(grants, 'grant')} on {partial
		? 'every object'
		: plural(objects.length, 'object')} made to <span class="font-mono">{person}</span>, roles
	included, and records the removal. It cannot be undone here: to give any of it back, someone must
	grant it again.
</ConfirmByName>
