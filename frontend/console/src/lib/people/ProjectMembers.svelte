<script lang="ts">
	// A project's admins and members, each with the controls the reader may use: add, change the rung, remove. A rung
	// that git declares has none.
	import { Trash2 } from '@lucide/svelte';
	import { page } from '$app/state';
	import { Button } from '@ui-kit/core/button';
	import { Select } from '@ui-kit/core/select';
	import * as Table from '@ui-kit/core/table';
	import * as Alert from '@ui-kit/core/alert';
	import { Spinner } from '@ui-kit/core/spinner';
	import type { ApiFailure } from '#lib/api/client.ts';
	import { Subject } from '#lib/access/identity/index.ts';
	import { refusalReason } from '#lib/access/levels.ts';
	import { principalKey } from '#lib/access/principal.ts';
	import Since from '#lib/access/Since.svelte';
	import ConfirmWrite from '#lib/ConfirmWrite.svelte';
	import DeclaredInGit, { DECLARED_GRANT_REASON } from '#lib/data/DeclaredInGit.svelte';
	import { gatesFor } from '#lib/remote/my-permissions.svelte.ts';
	import { principalLabel } from '#lib/remote/principal-names.svelte.ts';
	import {
		fetchProjectMembers,
		fetchProjectRoles,
		grantMember,
		managedByGit,
		revokeMember,
		roleIdOf,
		RUNGS,
		type ProjectMember,
		type Rung,
	} from '#lib/remote/people.api.ts';
	import PrincipalField from './PrincipalField.svelte';
	import { refusedInWords } from './refused.ts';
	import WriteGateNote from './WriteGateNote.svelte';
	import NothingHere from '#lib/NothingHere.svelte';
	import { capitalised } from '#lib/capitalised.ts';
	import { CopyButton } from '@ui-kit/core/copy-button';
	import Link from '#lib/Link.svelte';
	import { projectHref } from '#lib/scope.ts';

	let { project }: { project: string } = $props();

	const read = $derived(fetchProjectMembers(project));
	const answer = $derived(read.current);
	const members = $derived(
		answer?.ok
			? [...answer.data].sort(
					(a, b) => a.user.localeCompare(b.user) || a.relation.localeCompare(b.relation),
				)
			: [],
	);
	const rolesRead = $derived(fetchProjectRoles(project));
	const roleNames = $derived.by(() => {
		const roles = rolesRead.current;
		return new Map(roles?.ok ? roles.data.map((r) => [r.id, r.name]) : []);
	});

	/** The permission that both giving and removing a rung need. */
	const GRANT_RELATION = {
		admin: 'can_grant_admin',
		member: 'can_grant_member',
	} as const satisfies Record<Rung, string>;
	const gates = gatesFor(
		() => ({ kind: 'project', id: project }),
		RUNGS.map((rung) => GRANT_RELATION[rung]),
	);
	const may = (rung: Rung): boolean => gates.may(GRANT_RELATION[rung]);
	const grantable = $derived(RUNGS.filter(may));

	const holds = (user: string, rung: Rung): boolean =>
		members.some((m) => m.user === user && m.relation === rung);
	const other = (rung: Rung): Rung => (rung === 'admin' ? 'member' : 'admin');

	let busy = $state(false);
	/** Its words are read as it is drawn, because a name can come after it. */
	let message = $state.raw<{ ok: boolean; words: () => string } | null>(null);
	let adding = $state('');
	let addRung = $state<string>('member');

	function named(user: string): string {
		const role = roleIdOf(user);
		return role === null
			? principalLabel(principalKey(user)).text
			: `role ${roleNames.get(role) ?? role}`;
	}
	const say = (words: () => string): void => void (message = { ok: true, words });
	function failed(failure: ApiFailure, what: () => string): void {
		message = { ok: false, words: () => refusedInWords(failure, what()) };
	}

	async function add(): Promise<void> {
		const user = adding.trim();
		const rung = RUNGS.find((r) => r === addRung);
		if (busy || !user || rung === undefined || !grantable.includes(rung)) return;
		busy = true;
		message = null;
		try {
			const res = await grantMember({ project, user, relation: rung });
			if (res.ok) {
				say(() => `Added ${named(user)} as ${rung}.`);
				adding = '';
			} else failed(res, () => `Adding ${named(user)}`);
		} finally {
			busy = false;
		}
	}

	/** A removal has no `to`. */
	type Change = { member: ProjectMember; to: Rung | null };
	let asked = $state.raw<Change | null>(null);
	function ask(member: ProjectMember, to: Rung | null): void {
		asked = { member, to };
		message = null;
	}
	const makeAsked = ({ member, to }: Change): Promise<void> =>
		to === null ? remove(member) : change(member, to);
	const isMe = (user: string): boolean => principalKey(user) === page.data.me?.sub;

	async function change(m: ProjectMember, to: Rung): Promise<void> {
		if (busy) return;
		busy = true;
		message = null;
		// The page may show another project by the time the first write is answered.
		const of = { project, user: m.user };
		try {
			const granted = await grantMember({ ...of, relation: to });
			if (!granted.ok) return failed(granted, () => `Making ${named(m.user)} ${to}`);
			const revoked = await revokeMember({ ...of, relation: m.relation });
			if (!revoked.ok) return failed(revoked, () => `Removing ${named(m.user)} as ${m.relation}`);
			say(() => `${capitalised(named(m.user))} is ${to} now.`);
		} finally {
			busy = false;
		}
	}

	async function remove(m: ProjectMember): Promise<void> {
		if (busy) return;
		busy = true;
		message = null;
		try {
			const res = await revokeMember({ project, user: m.user, relation: m.relation });
			if (res.ok) say(() => `Removed ${named(m.user)} as ${m.relation}.`);
			else failed(res, () => `Removing ${named(m.user)} as ${m.relation}`);
		} finally {
			busy = false;
		}
	}
</script>

{#snippet who(user: string)}
	{@const role = roleIdOf(user)}
	{#if role === null}
		<Subject value={user} />
	{:else}
		<span class="inline-flex items-center gap-1">
			Role
			<Link class="underline underline-offset-2" href={projectHref(project, 'roles')}
				>{roleNames.get(role) ?? role}</Link
			>
			<CopyButton value={principalKey(user)} label="role key" />
		</span>
	{/if}
{/snippet}

<section class="flex flex-col gap-3 text-sm" data-testid="project-members">
	{#if answer === undefined}
		<Spinner label="Reading the members…" showLabel />
	{:else if !answer.ok}
		<Alert.Root variant="warning" size="sm" data-testid="members-unread">
			<Alert.Title>
				The members of project <strong>{project}</strong> could not be listed: {refusalReason(
					answer.status,
					answer.detail,
				)}. Listing them is a security admin's.
			</Alert.Title>
		</Alert.Root>
	{:else if members.length === 0}
		<NothingHere>No one holds access directly on this project.</NothingHere>
	{:else}
		<Table.Root class="text-sm">
			<Table.Header>
				<Table.Row>
					<Table.Head>Who</Table.Head>
					<Table.Head>Access level</Table.Head>
					<Table.Head>Since</Table.Head>
					<Table.Head><span class="sr-only">Managed by</span></Table.Head>
					<Table.Head><span class="sr-only">Actions</span></Table.Head>
				</Table.Row>
			</Table.Header>
			<Table.Body>
				{#each members as m (`${m.user} ${m.relation}`)}
					{@const git = managedByGit(m)}
					{@const to = other(m.relation)}
					<Table.Row data-testid="member-row">
						<Table.Cell>{@render who(m.user)}</Table.Cell>
						<Table.Cell>{capitalised(m.relation)}</Table.Cell>
						<Table.Cell class="text-muted-foreground"><Since at={m.since} /></Table.Cell>
						<Table.Cell>
							{#if git}<DeclaredInGit reason={DECLARED_GRANT_REASON} />{/if}
						</Table.Cell>
						<Table.Cell>
							{#if !git}
								<span class="flex items-center justify-end gap-1">
									{#if may(m.relation) && may(to) && !holds(m.user, to)}
										<Button
											variant="ghost"
											size="xs"
											disabled={busy}
											aria-label={`Make ${principalKey(m.user)} ${to}`}
											onclick={() => ask(m, to)}>Make {to}</Button
										>
									{/if}
									{#if may(m.relation)}
										<Button
											variant="ghost"
											size="xs"
											class="text-muted-foreground hover:text-destructive"
											disabled={busy}
											aria-label={`Remove ${principalKey(m.user)} as ${m.relation}`}
											onclick={() => ask(m, null)}
										>
											<Trash2 size={12} /> Remove
										</Button>
									{/if}
								</span>
							{/if}
						</Table.Cell>
					</Table.Row>
				{/each}
			</Table.Body>
		</Table.Root>
	{/if}

	<WriteGateNote gates={gates.all} />

	{#if grantable.length > 0}
		<form
			class="flex flex-wrap items-start gap-2"
			aria-label="Add a member"
			onsubmit={(e) => {
				e.preventDefault();
				void add();
			}}
		>
			<PrincipalField
				class="flex-[1_1_260px]"
				bind:value={adding}
				label="Member to add"
				searchable
			/>
			<Select
				bind:value={addRung}
				ariaLabel="Access level"
				options={grantable.map((r) => ({ value: r, label: capitalised(r) }))}
			/>
			<Button type="submit" disabled={busy || !adding.trim()}>Add member</Button>
		</form>
	{/if}

	{#if message}
		<Alert.Root
			live={message.ok ? 'polite' : 'assertive'}
			variant={message.ok ? 'success' : 'destructive'}
			size="sm"
			data-testid="members-message"
		>
			<Alert.Title>{message.words()}</Alert.Title>
		</Alert.Root>
	{/if}
</section>

<ConfirmWrite
	bind:about={asked}
	title={({ member, to }) =>
		to === null
			? `Remove the ${member.relation} access to project ${project}?`
			: `Change from ${member.relation} to ${to} of project ${project}?`}
	actionLabel={({ to }) => (to === null ? 'Remove' : `Make ${to}`)}
	{busy}
	onconfirm={makeAsked}
>
	{#snippet children({ member, to })}
		{@const role = roleIdOf(member.user)}
		{#if role === null}<Subject value={member.user} />{:else}Everyone in role {roleNames.get(role) ?? role}{/if}
		{#if to === 'admin'}
			can then manage its people, roles and warehouses, and read, change and drop every table in it.
		{:else if member.relation === 'admin'}
			can no longer manage its people, roles and warehouses, or open its tables as its admin. Access
			given another way stays.
		{:else if holds(member.user, 'admin')}
			stays an admin, so nothing changes for them.
		{:else}
			no longer sees the project and its roles as a member. Access given on its warehouses,
			namespaces and tables stays.
		{/if}
		{#if isMe(member.user)}
			<strong class="text-foreground block font-medium">This is your own access.</strong>
		{/if}
	{/snippet}
</ConfirmWrite>
