<script lang="ts" module>
	import type { ApiResult } from '#lib/api/client.ts';
	import type { AccessGrant, GrantKind } from '#lib/data/namespace.ts';

	/** A grant or a revoke of `relation` to `user`, bound by the page to its object. */
	export type GrantFormMutate = (user: string, relation: string) => Promise<ApiResult<AccessGrant>>;

	export type GrantFormProps = {
		/** The object's type. Names it in every message ("…on this table"), and decides which rungs are
		 *  offered: those the catalog's grant door takes on that type. */
		kind: GrantKind;
		/** The project whose members and roles the subject picker offers; `null` leaves paste alone. */
		project: string | null;
		/** The subject being granted to: the FGA user string the picker settled on. */
		subject?: string;
		/** The caller's own verdicts (`{ can_grant_reader: true, … }`). A control renders only on a verdict
		 *  that allows it: `null`/absent (the read is out, or failed) renders none. */
		permissions?: Record<string, boolean> | null;
		/** Why the caller's verdicts could not be read, said in place of the form; `null` while the read is
		 *  out or once it answered. */
		permissionsUnread?: string | null;
		/** Subject ids this object already grants to. Used only to suppress the unresolvable advisory for
		 *  a subject that demonstrably resolves here. */
		knownSubjects?: Iterable<string>;
		/** The rungs git declares on this object, each `<principal key> <rung>`: their revoke is the
		 *  declaring identity's, so the form offers none for them. */
		declared?: ReadonlySet<string>;
		grant: GrantFormMutate;
		revoke: GrantFormMutate;
		/** Called after a SUCCESSFUL mutation, so a caller can refresh whatever it renders. */
		onmutated?: () => void | Promise<void>;
	};
</script>

<script lang="ts">
	// THE grant/revoke form every object's Access tab renders, so the rungs offered, the gate each
	// button names and the subject advisory are decided once. `grant` and `revoke` arrive as props,
	// bound to the object.
	import { Button } from '@riksarkivet/ui/button';
	import { PrincipalPicker } from '../principal-picker/index.ts';
	import { Select } from '@riksarkivet/ui/select';
	import { TriangleAlert } from '@lucide/svelte';
	import { principalKey } from '../principal.ts';

	let {
		kind,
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

	// What the picker offers, in ONE place, so every surface that grants offers the same entries. An
	// entry names the rungs it grants: one for a rung, two for the steward's pair.
	type Entry = { value: string; name: string; label: string; rungs: readonly string[] };
	const rung = (value: string, label: string = value): Entry => ({
		value,
		name: value,
		label,
		rungs: [value],
	});
	// The access ladder, lowest first: each level holds what the ones before it hold.
	const LADDER: readonly Entry[] = [
		rung('describer', 'describer — may see it, reads no data'),
		rung('reader'),
		rung('writer'),
		rung('modifier', 'modifier — may change and retire it, grants nothing'),
		rung('owner'),
	];
	const MAINTAINER = rung('maintainer', 'maintainer — may run its maintenance');
	// `creator` sits beside the ladder: it adds tables and namespaces in a container and sees the
	// container, and reads, writes and sees no table it did not make. A writer holds it too.
	const CREATOR = rung('creator', 'creator — may add tables here, reads no other table');
	// `classifier` labels columns and does NOT see the object, so the picker offers it only together
	// with `describer`: a steward is granted both. `describer` is listed first because it is granted
	// first and revoked last, so no failure half-way leaves `classifier` held alone.
	const STEWARD: Entry = {
		value: 'classifier+describer',
		name: 'classifier + describer',
		label: 'classifier + describer — may label it and see it, reads no data',
		rungs: ['describer', 'classifier'],
	};
	// The model's `decider` is `[user]`: one account, never a role's assignees.
	const DECIDER = rung('decider', 'decider — a service account may ask what others may do here');
	const GRANT_AXIS: readonly Entry[] = [
		rung('pass_grants', 'pass_grants — may re-grant what they hold'),
		rung('manage_grants', 'manage_grants — may grant anything, reads nothing'),
	];
	// Per kind, the rungs the catalog's grant door takes: each rung `model.fga` gives a
	// `can_grant_<rung>` on the type, less a project's `admin` and `member`, which the members door
	// serves (`access.py`'s `_grantable_relations`, read 2026-12-06). A project's two data rungs
	// reach every warehouse of the project.
	const ENTRIES: Record<GrantKind, readonly Entry[]> = {
		table: [...LADDER, MAINTAINER, STEWARD, ...GRANT_AXIS],
		namespace: [...LADDER, CREATOR, MAINTAINER, STEWARD, ...GRANT_AXIS],
		warehouse: [...LADDER, CREATOR, MAINTAINER, STEWARD, DECIDER, ...GRANT_AXIS],
		project: [
			rung('describer', 'describer — may see every warehouse of the project, reads no data'),
			rung('modifier', 'modifier — may change and retire every warehouse of the project'),
			DECIDER,
		],
	};
	/** Whether the caller may grant every rung of an entry. */
	const grantable = (e: Entry): boolean =>
		permissions != null && e.rungs.every((r) => permissions[`can_grant_${r}`] === true);
	// Revoke is `can_revoke_grant` (= `manage_grants` alone, deliberately stricter than granting so a
	// delegate cannot strip the owner who delegated to them), and takes any rung.
	const mayRevoke = $derived(permissions?.can_revoke_grant === true);
	// The rungs offered are those the caller may do something with: every one when they may revoke,
	// else the ones they may grant. Nothing they may not use is rendered.
	const entries = $derived(ENTRIES[kind].filter((e) => mayRevoke || grantable(e)));
	const anyAllowed = $derived(entries.length > 0);

	let relation = $state('');
	let busy = $state(false);
	let result = $state<{ tone: 'ok' | 'fail'; text: string } | null>(null);
	const selected = $derived(entries.find((e) => e.value === relation));

	// Grant renders while no rung is picked if some entry is grantable, and once one is picked only if
	// that one is: a grant is `can_grant_<rung>` for EVERY rung the entry grants.
	const mayGrant = $derived(selected ? grantable(selected) : entries.some(grantable));
	// A rung of the pick that git declares here: no revoke is offered for it.
	const declaredPick = $derived(
		!!selected &&
			subject.trim() !== '' &&
			selected.rungs.some((r) => declared.has(`${principalKey(subject.trim())} ${r}`)),
	);

	// A project has no owner and no grant option: its admins grant its data rungs, its security admins
	// `decider`, and its security admins revoke (`model.fga`, type project).
	const projectGranter = (r: string): string =>
		r === 'decider' ? 'its security admins' : 'its admins';
	// The rungs no holder may pass on: the model gives their grant to `manage_grants` alone.
	const MANAGER_ONLY: ReadonlySet<string> = new Set(['decider', 'manage_grants', 'pass_grants']);
	const grantNeeds = (r: string): string =>
		kind === 'project'
			? `Granting ${r || 'a rung'} here needs can_grant_${r || '<rung>'} on this project — held by ${projectGranter(r)}.`
			: MANAGER_ONLY.has(r)
				? `Granting ${r} here needs can_grant_${r} on this ${kind} — held by a grant-manager only.`
				: `Granting ${r || 'a rung'} here needs can_grant_${r || '<rung>'} on this ${kind} — held by a grant-manager, or by someone holding ${r || 'that rung'} plus the grant option. Owning the ${kind} is not sufficient if access is centrally managed.`;
	const revokeReason = $derived(
		kind === 'project'
			? 'Revoking here needs can_revoke_grant on this project — held by its security admins.'
			: `Revoking here needs can_revoke_grant on this ${kind} — grant-manager only, deliberately stricter than granting so a delegate cannot strip the owner who delegated to them.`,
	);

	// A grant names a principal, `<idp-id>~<user id>` (LH-063), or a typed object or userset; the catalog refuses
	// a bare name, which no token could ever prove. ADVISORY, so the reason shows before the request, never
	// blocking: the catalog's refusal is the rule.
	const known = $derived(new Set(knownSubjects));
	const looksUnresolvable = $derived.by(() => {
		const u = subject.trim();
		if (!u || u.includes('~') || u.includes(':') || u.includes('#')) return false;
		return !(known.has(u) || known.has(`user:${u}`));
	});

	/** Why the catalog refused one rung's grant or revoke. */
	function refusal(granting: boolean, r: string, res: { status: number; detail: string }): string {
		// NAMES THE REAL GATE. Listing and probing access (`access/list`, `access/check`) ask
		// `can_review_access`, the owner's and the grant manager's; grant and revoke ask the grant
		// axis, which is separate from ownership. Under `managed_access` a refused caller may already
		// HOLD the owner rung, because
		// that flag withdraws precisely `manage_grants` and the grant option beneath it.
		if (res.status === 401 || res.status === 403) return granting ? grantNeeds(r) : revokeReason;
		// The catalog says which half it refused, the subject or the rung.
		if (res.status === 400) return res.detail;
		return `Failed (HTTP ${res.status}).`;
	}

	async function run(granting: boolean): Promise<void> {
		const user = subject.trim();
		const entry = selected;
		if (busy || !user || !entry) return;
		busy = true;
		result = null;
		const did = granting ? 'granted to' : 'revoked from';
		// One request per rung, in sequence, stopping at the first refusal. A revoke runs the entry's
		// rungs backwards, so the steward's `classifier` goes before the `describer` it relies on.
		const rungs = granting ? entry.rungs : [...entry.rungs].reverse();
		const done: string[] = [];
		let named = user;
		try {
			for (const r of rungs) {
				const res = granting ? await grant(user, r) : await revoke(user, r);
				if (!res.ok) {
					const why = refusal(granting, r, res);
					// An entry of several rungs names the rung that failed, and any that went through.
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

<div data-slot="grant-form" class="form">
	{#if permissions == null}
		{#if permissionsUnread}
			<p class="advice" data-testid="grant-form-unread">
				What you may change here could not be read ({permissionsUnread}), so no grant or revoke is
				offered.
			</p>
		{/if}
	{:else if !anyAllowed}
		<p class="advice" data-testid="grant-form-none">
			You cannot change access on this {kind}: granting and revoking here are for its grant
			managers.
		</p>
	{:else}
		<PrincipalPicker {project} label="Grant to" bind:value={subject} />
		<Select
			bind:value={relation}
			ariaLabel="Grant rung"
			placeholder="rung…"
			options={entries.map((e) => ({ value: e.value, label: e.label }))}
		/>
		<!-- Each control renders only on a verdict that allows it (FE-025); what the reader may not use
		     is not drawn. Form validity disables an allowed control until a subject and a rung are picked. -->
		{#if mayGrant}
			<Button size="sm" disabled={busy || !subject.trim() || !selected} onclick={() => run(true)}>
				{busy ? '…' : 'Grant'}
			</Button>
		{/if}
		{#if declaredPick}
			<p class="advice" data-testid="revoke-declared">
				Git declares this grant here, so its revoke is made in git, by its lakehouse resource.
			</p>
		{:else if mayRevoke}
			<Button
				variant="outline"
				size="sm"
				disabled={busy || !subject.trim() || !selected}
				onclick={() => run(false)}
			>
				Revoke
			</Button>
		{/if}
	{/if}
	{#if looksUnresolvable}
		<p class="advice">
			<TriangleAlert size={12} />
			<span>
				Not a principal. A signed-in person is <code class="mono"
					>&lt;idp-id&gt;~&lt;user id&gt;</code
				>
				— the identity provider that vouched for them and the id it reports, like
				<code class="mono">dex~08a8684b…</code>, not a display name — so the catalog refuses
				<code class="mono">{subject.trim()}</code>.
			</span>
		</p>
	{/if}
	{#if result}
		<p class={['verdict', { ok: result.tone === 'ok', fail: result.tone === 'fail' }]}>
			{result.text}
		</p>
	{/if}
</div>

<style>
	.form {
		display: flex;
		flex-wrap: wrap;
		align-items: center;
		gap: 6px;
	}
	.mono {
		font-family: var(--font-mono, ui-monospace, monospace);
	}
	.advice,
	.verdict {
		flex-basis: 100%;
		display: flex;
		align-items: flex-start;
		gap: 6px;
		margin: 0;
		font-size: 11px;
		line-height: 1.5;
		color: var(--color-muted-foreground);
	}
	.verdict.ok {
		color: var(--color-success, var(--color-muted-foreground));
	}
	.verdict.fail {
		color: var(--color-destructive);
	}
	code {
		font-size: 10px;
	}
</style>
