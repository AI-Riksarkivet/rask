<script lang="ts" module>
	import type { ApiResult } from '#lib/api/client.ts';
	import type { AccessGrant, GrantKind } from '#lib/data/namespace.ts';

	/** Grants or revokes `relation` on the object the caller bound it to. */
	export type GrantFormMutate = (user: string, relation: string) => Promise<ApiResult<AccessGrant>>;

	export type GrantFormProps = {
		kind: GrantKind;
		/** The object as a reader names it. */
		name: string;
		/** The project whose members and roles the subject picker offers; with `null` a key is typed. */
		project: string | null;
		subject?: string;
		/** The caller's own verdicts (`{ can_grant_reader: true, … }`). With `null` no control is shown. */
		permissions?: Record<string, boolean> | null;
		/** Why the verdicts could not be read, shown in place of the form. */
		permissionsUnread?: string | null;
		/** Subjects this object already grants to, which are never warned about as unknown. */
		knownSubjects?: Iterable<string>;
		/** The grants git declares on this object, each `<principal key> <rung>`. No revoke is offered for them:
		 *  it is made in git. */
		declared?: ReadonlySet<string>;
		grant: GrantFormMutate;
		revoke: GrantFormMutate;
		/** Called when at least one rung was granted or revoked. */
		onmutated?: () => void | Promise<void>;
	};
</script>

<script lang="ts">
	// The grant and revoke form on every object's Access page. It offers only what `permissions` allows.
	import { Button } from '@ui-kit/core/button';
	import PrincipalField from '#lib/people/PrincipalField.svelte';
	import { Select } from '@ui-kit/core/select';
	import { TriangleAlert } from '@lucide/svelte';
	import * as Alert from '@ui-kit/core/alert';
	import ConfirmWrite from '#lib/ConfirmWrite.svelte';
	import { Subject } from '../identity/index.ts';
	import { principalKey } from '../principal.ts';

	const ADVICE = 'text-muted-foreground m-0 basis-full text-[0.8125rem]';

	let {
		kind,
		name,
		project,
		subject = $bindable(''),
		permissions = null,
		permissionsUnread = null,
		knownSubjects = [],
		declared = new Set<string>(),
		grant,
		revoke,
		onmutated,
	}: GrantFormProps = $props();

	/** One choice of the picker, with every rung it grants. */
	type Entry = { value: string; name: string; label: string; rungs: readonly string[] };
	const rung = (value: string, label: string = value): Entry => ({
		value,
		name: value,
		label,
		rungs: [value],
	});
	// Lowest first: each level holds what the ones before it hold.
	const ladder = (within: string): readonly Entry[] => [
		rung('describer', 'describer: may see it, reads no data'),
		rung('reader'),
		rung('writer'),
		rung('modifier', `modifier: may read, write, change and drop ${within}, grants nothing`),
		rung('owner'),
	];
	const LADDER = ladder('it');
	const NAMESPACE_LADDER = ladder('it and everything in it');
	// Deleting a warehouse takes the admin of its project.
	const WAREHOUSE_LADDER = ladder('everything in it but not the warehouse');
	const MAINTAINER = rung(
		'maintainer',
		'maintainer: may compact and update indexes, not remove old versions; needs describer to see the table',
	);
	const CREATOR = rung(
		'creator',
		'creator: may add namespaces and tables here, reads no other table',
	);
	const REGISTRAR = rung(
		'registrar',
		'registrar: may register files already in the bucket as tables, in a namespace they may modify',
	);
	// `classifier` alone does not see the object, so it is offered only with `describer`. `describer` comes
	// first: rungs are granted in this order and revoked in reverse, so a failure half-way never leaves
	// `classifier` held alone.
	const STEWARD: Entry = {
		value: 'classifier+describer',
		name: 'classifier + describer',
		label: 'classifier + describer: may classify columns and see it, reads no data',
		rungs: ['describer', 'classifier'],
	};
	// Paired for the same reason: `tagger` alone does not see the object.
	const TAGGER: Entry = {
		value: 'tagger+describer',
		name: 'tagger + describer',
		label: 'tagger + describer: may create and move version tags and see it, reads no data',
		rungs: ['describer', 'tagger'],
	};
	// The model takes one account for `decider`, never a role's assignees.
	const DECIDER = rung('decider', 'decider: a service account may ask what others may do here');
	const GRANT_AXIS: readonly Entry[] = [
		rung('pass_grants', 'pass_grants: may grant the levels they hold, except owner'),
		rung('manage_grants', 'manage_grants: may grant and revoke any level, reads nothing'),
	];
	// The rungs the catalog's grant door takes on each kind (`_grantable_relations` in `access.py`): each one
	// `model.fga` gives a `can_grant_<rung>`, less a project's `admin` and `member`, which the members door
	// serves.
	const ENTRIES: Record<GrantKind, readonly Entry[]> = {
		table: [...LADDER, MAINTAINER, STEWARD, TAGGER, ...GRANT_AXIS],
		namespace: [...NAMESPACE_LADDER, CREATOR, MAINTAINER, STEWARD, TAGGER, ...GRANT_AXIS],
		warehouse: [
			...WAREHOUSE_LADDER,
			CREATOR,
			REGISTRAR,
			MAINTAINER,
			STEWARD,
			TAGGER,
			DECIDER,
			...GRANT_AXIS,
		],
		project: [
			rung('describer', 'describer: may see every warehouse of the project, reads no data'),
			rung(
				'modifier',
				'modifier: may read, write, change and drop everything in the project’s warehouses, not the warehouses',
			),
			rung(
				'security_admin',
				'security_admin: may manage the project’s roles, grant decider and revoke grants on it, reads no data',
			),
			rung('role_creator', 'role_creator: may make roles, does not choose who is in them'),
			DECIDER,
		],
	};
	/** Whether the caller may grant every rung of an entry. */
	const grantable = (e: Entry): boolean =>
		permissions != null && e.rungs.every((r) => permissions[`can_grant_${r}`] === true);
	const mayRevoke = $derived(permissions?.can_revoke_grant === true);
	// Whoever may revoke may revoke any rung.
	const entries = $derived(ENTRIES[kind].filter((e) => mayRevoke || grantable(e)));
	const anyAllowed = $derived(entries.length > 0);

	let relation = $state('');
	let busy = $state(false);
	let result = $state<{ tone: 'ok' | 'fail'; text: string } | null>(null);
	const selected = $derived(entries.find((e) => e.value === relation));

	type Choice = { user: string; entry: Entry };
	/** What the form names, once it names both. */
	const chosen = $derived.by((): Choice | null => {
		const user = subject.trim();
		return user && selected ? { user, entry: selected } : null;
	});
	/** The revoke that is asked about. */
	let revoking = $state.raw<Choice | null>(null);

	const mayGrant = $derived(selected ? grantable(selected) : entries.some(grantable));
	const declaredPick = $derived(
		!!selected &&
			subject.trim() !== '' &&
			selected.rungs.some((r) => declared.has(`${principalKey(subject.trim())} ${r}`)),
	);

	// A project has no owner and no grant option (`model.fga`, type project).
	const projectGranter = (r: string): string =>
		r === 'decider' ? 'its security admins' : 'its admins';
	// The rungs no holder may pass on.
	const MANAGER_ONLY: ReadonlySet<string> = new Set(['decider', 'manage_grants', 'pass_grants']);
	const grantNeeds = (r: string): string =>
		kind === 'project'
			? `Granting ${r || 'an access level'} here needs can_grant_${r || '<access level>'} on this project — held by ${projectGranter(r)}.`
			: MANAGER_ONLY.has(r)
				? `Granting ${r} here needs can_grant_${r} on this ${kind} — held by a grant-manager only.`
				: `Granting ${r || 'an access level'} here needs can_grant_${r || '<access level>'} on this ${kind} — held by a grant-manager, or by someone holding ${r || 'that access level'} plus the grant option. Owning the ${kind} is not sufficient if access is centrally managed.`;
	const revokeReason = $derived(
		kind === 'project'
			? 'Revoking here needs can_revoke_grant on this project — held by its security admins.'
			: `Revoking here needs can_revoke_grant on this ${kind} — grant-manager only, deliberately stricter than granting so a delegate cannot strip the owner who delegated to them.`,
	);

	// The catalog refuses a bare name: a grant names a principal key, a typed object or a userset. This only
	// warns, before the request.
	const known = $derived(new Set(knownSubjects));
	const looksUnresolvable = $derived.by(() => {
		const u = subject.trim();
		if (!u || u.includes('~') || u.includes(':') || u.includes('#')) return false;
		return !(known.has(u) || known.has(`user:${u}`));
	});

	/** Why the catalog refused one rung's grant or revoke. */
	function refusal(granting: boolean, r: string, res: { status: number; detail: string }): string {
		// An owner can be refused too: `managed_access` takes the right to grant away from owners.
		if (res.status === 401 || res.status === 403) return granting ? grantNeeds(r) : revokeReason;
		if (res.status === 400) return res.detail;
		return `Failed (HTTP ${res.status}).`;
	}

	async function run(granting: boolean, { user, entry }: Choice): Promise<void> {
		if (busy) return;
		busy = true;
		result = null;
		const did = granting ? 'granted to' : 'revoked from';
		// One request per rung, stopping at the first refusal.
		const rungs = granting ? entry.rungs : [...entry.rungs].reverse();
		const done: string[] = [];
		let named = user;
		try {
			for (const r of rungs) {
				const res = granting ? await grant(user, r) : await revoke(user, r);
				if (!res.ok) {
					const why = refusal(granting, r, res);
					const before = done.length ? `${done.join(', ')} ${did} ${named}; ` : '';
					const text =
						rungs.length === 1
							? why
							: `${before}${r} was not ${granting ? 'granted' : 'revoked'}: ${why}`;
					result = { tone: 'fail', text };
					break;
				}
				done.push(r);
				named = res.data.user;
			}
			if (done.length === rungs.length) {
				result = { tone: 'ok', text: `${entry.name} ${did} ${named}.` };
			}
			if (done.length) await onmutated?.();
		} finally {
			busy = false;
		}
	}
</script>

<div data-slot="grant-form" class="flex flex-wrap items-center gap-1.5">
	{#if permissions == null}
		{#if permissionsUnread}
			<p class={ADVICE} data-testid="grant-form-unread">
				What you may change here could not be read ({permissionsUnread}), so no grant or revoke is
				offered.
			</p>
		{/if}
	{:else if !anyAllowed}
		<p class={ADVICE} data-testid="grant-form-none">
			You cannot change access on this {kind}: granting and revoking here are for its grant
			managers.
		</p>
	{:else}
		<PrincipalField {project} label="Grant to" bind:value={subject} />
		<Select
			bind:value={relation}
			ariaLabel="Access level to grant"
			placeholder="access level…"
			options={entries.map((e) => ({ value: e.value, label: e.label }))}
		/>
		{#if mayGrant}
			<Button
				size="sm"
				disabled={busy || chosen === null}
				onclick={() => {
					if (chosen) void run(true, chosen);
				}}
			>
				{busy ? '…' : 'Grant'}
			</Button>
		{/if}
		{#if declaredPick}
			<p class={ADVICE} data-testid="revoke-declared">
				Git declares this grant here, so its revoke is made in git, by its lakehouse resource.
			</p>
		{:else if mayRevoke}
			<Button
				variant="outline"
				size="sm"
				disabled={busy || chosen === null}
				onclick={() => (revoking = chosen)}
			>
				Revoke
			</Button>
		{/if}
	{/if}
	{#if looksUnresolvable}
		<Alert.Root variant="warning" size="sm" class="basis-full">
			<TriangleAlert aria-hidden="true" />
			<Alert.Title>
				Not a principal. A signed-in person is <code class="font-mono"
					>&lt;idp-id&gt;~&lt;user id&gt;</code
				>
				— the identity provider that vouched for them and the id it reports, like
				<code class="font-mono">dex~08a8684b…</code>, not a display name — so the catalog refuses
				<code class="font-mono">{subject.trim()}</code>.
			</Alert.Title>
		</Alert.Root>
	{/if}
	{#if result}
		<Alert.Root
			live={result.tone === 'ok' ? 'polite' : 'assertive'}
			variant={result.tone === 'ok' ? 'success' : 'destructive'}
			size="sm"
			class="basis-full"
			data-testid="grant-result"
		>
			<Alert.Title>{result.text}</Alert.Title>
		</Alert.Root>
	{/if}
</div>

<ConfirmWrite
	bind:about={revoking}
	title={({ entry }) => `Revoke ${entry.name} on ${kind} ${name}?`}
	actionLabel={() => 'Revoke'}
	{busy}
	onconfirm={(choice) => run(false, choice)}
>
	{#snippet children({ user })}
		<Subject value={user} /> loses what this grant gives. What another grant, a role or a level above
		gives them stays.
	{/snippet}
</ConfirmWrite>
