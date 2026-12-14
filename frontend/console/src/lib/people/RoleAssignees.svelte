<script lang="ts">
	// Who is in one role (`GET /management/v1/projects/{id}/roles/{role_id}`), each by name with its key
	// to copy, a nested role by its name; and, for a reader who may manage the role's assignees and on a
	// role git does not declare, a remove per assignee and an add of a principal or another role of the
	// project. Read when it is shown, one role at a time.
	import { Trash2 } from '@lucide/svelte';
	import { Button } from '@riksarkivet/ui/button';
	import { Select } from '@riksarkivet/ui/select';
	import * as Alert from '@riksarkivet/ui/alert';
	import * as Empty from '@riksarkivet/ui/empty';
	import { Spinner } from '@riksarkivet/ui/spinner';
	import { Subject } from '#lib/access/identity/index.ts';
	import { refusalReason } from '#lib/access/levels.ts';
	import { principalKey } from '#lib/access/principal.ts';
	import {
		assignRole,
		fetchProjectRole,
		roleIdOf,
		roleSubject,
		unassignRole,
		type ProjectRole,
	} from '#lib/remote/people.api.ts';
	import PrincipalField from './PrincipalField.svelte';

	let {
		project,
		role,
		roles,
		writable,
	}: {
		project: string;
		role: ProjectRole;
		/** The project's roles, to name a nested one and to offer as an assignee. */
		roles: readonly ProjectRole[];
		/** Whether this reader may change who is in the role, and git does not declare it. */
		writable: boolean;
	} = $props();

	const read = $derived(fetchProjectRole({ project, role: role.id }));
	const answer = $derived(read.current);
	const assignees = $derived(answer?.ok ? [...(answer.data.assignees ?? [])].sort() : []);
	const roleName = (id: string): string => roles.find((r) => r.id === id)?.name ?? id;

	const OTHER = '';
	let pick = $state(OTHER);
	let typed = $state('');
	let busy = $state(false);
	let message = $state<{ ok: boolean; text: string } | null>(null);
	// Another role of the project may be nested in this one; the role itself may not.
	const roleOptions = $derived([
		{ value: OTHER, label: 'a principal…' },
		...roles
			.filter((r) => r.id !== role.id && !assignees.includes(roleSubject(r)))
			.map((r) => ({ value: roleSubject(r), label: `role ${r.name}` })),
	]);
	const chosen = $derived(pick === OTHER ? typed.trim() : pick);

	function failed(status: number, detail: string, what: string): void {
		message = {
			ok: false,
			text:
				status === 0
					? `Not confirmed: the catalog did not answer, so ${what} may have happened.`
					: `${what} was refused: ${refusalReason(status, detail)}.`,
		};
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

<div class="flex flex-col gap-2" data-testid="role-assignees">
	{#if answer === undefined}
		<Spinner label="Reading who is in it…" showLabel />
	{:else if !answer.ok}
		<Alert.Root variant="warning" size="sm">
			<Alert.Title>
				Who is in role {role.name} could not be read: {refusalReason(answer.status, answer.detail)}.
			</Alert.Title>
		</Alert.Root>
	{:else if assignees.length === 0}
		<Empty.Root size="sm" align="start" class="py-1">
			<Empty.Description>No one is in this role.</Empty.Description>
		</Empty.Root>
	{:else}
		<ul class="m-0 flex list-none flex-col gap-1 p-0" aria-label={`Assignees of role ${role.name}`}>
			{#each assignees as user (user)}
				{@const nested = roleIdOf(user)}
				<li class="flex items-center gap-2 text-[0.8125rem]" data-testid="assignee">
					{#if nested !== null}<span>role {roleName(nested)}</span>{/if}
					<Subject value={user} />
					{#if writable}
						<Button
							variant="ghost"
							size="xs"
							class="text-muted-foreground hover:text-destructive"
							disabled={busy}
							aria-label={`Remove ${principalKey(user)} from role ${role.name}`}
							onclick={() => void remove(user)}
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
					searchable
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
</div>
