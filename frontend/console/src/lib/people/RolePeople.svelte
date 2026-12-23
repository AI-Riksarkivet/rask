<script lang="ts">
	// Who owns a role and who is in it, with the controls the reader may use on each.
	import { Trash2 } from '@lucide/svelte';
	import { Button } from '@ui-kit/core/button';
	import { Select } from '@ui-kit/core/select';
	import * as Alert from '@ui-kit/core/alert';
	import * as Empty from '@ui-kit/core/empty';
	import { Spinner } from '@ui-kit/core/spinner';
	import ConfirmWrite from '#lib/ConfirmWrite.svelte';
	import { Subject } from '#lib/access/identity/index.ts';
	import { page } from '$app/state';
	import { refusalReason } from '#lib/access/levels.ts';
	import { principalKey } from '#lib/access/principal.ts';
	import Since from '#lib/access/Since.svelte';
	import {
		assignRole,
		fetchProjectRole,
		managedByGit,
		roleIdOf,
		roleSubject,
		unassignRole,
		type ProjectRole,
		type RoleHolder,
	} from '#lib/remote/people.api.ts';
	import type { Gate } from '#lib/remote/my-permissions.svelte.ts';
	import PrincipalField from './PrincipalField.svelte';
	import { roleRefusedInWords } from './refused.ts';
	import RoleOwners from './RoleOwners.svelte';

	let {
		project,
		role,
		roles,
		manage,
	}: {
		project: string;
		role: ProjectRole;
		/** Every role of the project. */
		roles: readonly ProjectRole[];
		/** Whether the reader is a security admin of the project, who fills every role and says who owns it. */
		manage: Gate;
	} = $props();

	const read = $derived(fetchProjectRole({ project, role: role.id }));
	const answer = $derived(read.current);
	const byUser = (holders: readonly RoleHolder[] | null | undefined): RoleHolder[] =>
		(holders ?? []).toSorted((a, b) => (a.user < b.user ? -1 : 1));
	const assignees = $derived(answer?.ok ? byUser(answer.data.assignees) : []);
	const owners = $derived(answer?.ok ? byUser(answer.data.owners) : []);
	const git = $derived(managedByGit(role));
	const managed = $derived(!git && manage.state === 'allowed');
	/** The self-view answers nothing about a role, so an owner is known by the role's own list of them. */
	const owned = $derived.by(() => {
		const me = page.data.me?.sub;
		return me !== undefined && owners.some((o) => principalKey(o.user) === principalKey(me));
	});
	const writable = $derived(managed || (!git && owned && manage.state === 'refused'));
	const roleName = (id: string): string => roles.find((r) => r.id === id)?.name ?? id;

	const OTHER = '';
	let pick = $state(OTHER);
	let typed = $state('');
	let busy = $state(false);
	let message = $state<{ ok: boolean; text: string } | null>(null);
	const roleOptions = $derived([
		{ value: OTHER, label: 'a principal…' },
		...roles
			.filter((r) => r.id !== role.id && !assignees.some((a) => a.user === roleSubject(r)))
			.map((r) => ({ value: roleSubject(r), label: `role ${r.name}` })),
	]);
	const chosen = $derived(pick === OTHER ? typed.trim() : pick);

	function failed(status: number, detail: string, what: string): void {
		message = { ok: false, text: roleRefusedInWords(status, detail, what) };
	}

	async function add(): Promise<void> {
		const user = chosen;
		if (busy || !user) return;
		busy = true;
		message = null;
		try {
			const res = await assignRole({ project, role: role.id, name: role.name, user });
			if (res.ok) {
				typed = '';
				pick = OTHER;
				message = { ok: true, text: `Added to role ${role.name}.` };
			} else failed(res.status, res.detail, `Adding to role ${role.name}`);
		} finally {
			busy = false;
		}
	}

	/** Whose removal is asked about. */
	let leaving = $state<string | null>(null);

	async function remove(user: string): Promise<void> {
		if (busy) return;
		busy = true;
		message = null;
		try {
			const res = await unassignRole({ project, role: role.id, name: role.name, user });
			if (res.ok) message = { ok: true, text: `Removed from role ${role.name}.` };
			else failed(res.status, res.detail, `Removing from role ${role.name}`);
		} finally {
			busy = false;
		}
	}
</script>

{#if answer?.ok}
	<RoleOwners {project} {role} {owners} writable={managed} />
{/if}

<section
	class="flex flex-col gap-2"
	aria-label={`People in role ${role.name}`}
	data-testid="role-assignees"
>
	<h2 class="text-muted-foreground m-0 text-[0.6875rem] tracking-[0.05em] uppercase">
		In this role
	</h2>
	{#if answer === undefined}
		<Spinner label="Reading who owns it and who is in it…" showLabel />
	{:else if !answer.ok}
		<Alert.Root variant="warning" size="sm">
			<Alert.Title>
				Who owns role {role.name} and who is in it could not be read: {refusalReason(
					answer.status,
					answer.detail,
				)}.
			</Alert.Title>
		</Alert.Root>
	{:else if assignees.length === 0}
		<Empty.Root size="sm" align="start" class="py-1">
			<Empty.Description>No one is in this role.</Empty.Description>
		</Empty.Root>
	{:else}
		<ul class="m-0 flex list-none flex-col gap-1 p-0" aria-label={`Assignees of role ${role.name}`}>
			{#each assignees as { user, since } (user)}
				{@const nested = roleIdOf(user)}
				<li class="flex flex-wrap items-center gap-2 text-[0.8125rem]" data-testid="assignee">
					{#if nested !== null}<span>role {roleName(nested)}</span>{/if}
					<Subject value={user} />
					<span class="text-muted-foreground">since <Since at={since} /></span>
					{#if writable}
						<Button
							variant="ghost"
							size="xs"
							class="text-muted-foreground hover:text-destructive"
							disabled={busy}
							aria-label={`Remove ${principalKey(user)} from role ${role.name}`}
							onclick={() => (leaving = user)}
						>
							<Trash2 size={12} /> remove
						</Button>
					{/if}
				</li>
			{/each}
		</ul>
	{/if}

	{#if writable && answer?.ok}
		<form
			class="flex flex-wrap items-start gap-2"
			aria-label={`Add to role ${role.name}`}
			onsubmit={(e) => {
				e.preventDefault();
				void add();
			}}
		>
			{#if roleOptions.length > 1}
				<Select bind:value={pick} ariaLabel="Assignee kind" options={roleOptions} />
			{/if}
			{#if pick === OTHER}
				<PrincipalField
					bind:value={typed}
					label={`Principal to add to role ${role.name}`}
					searchable={managed}
				/>
			{/if}
			<Button size="sm" type="submit" disabled={busy || !chosen}>Add</Button>
		</form>
	{/if}

	{#if message}
		<Alert.Root
			live={message.ok ? 'polite' : 'assertive'}
			variant={message.ok ? 'success' : 'destructive'}
			size="sm"
		>
			<Alert.Title>{message.text}</Alert.Title>
		</Alert.Root>
	{/if}
</section>

<ConfirmWrite
	bind:about={leaving}
	title={() => `Remove from role ${role.name}?`}
	actionLabel={() => 'Remove'}
	{busy}
	onconfirm={remove}
>
	{#snippet children(user)}
		{@const nested = roleIdOf(user)}
		{#if nested === null}<Subject value={user} />{:else}Everyone in role {roleName(nested)}{/if} loses
		every grant made to the role. Access given to them another way stays.
	{/snippet}
</ConfirmWrite>
