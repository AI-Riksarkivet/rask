<script lang="ts">
	// A project's members (`GET /management/v1/projects/{id}/members`): each principal or role holding a
	// tenancy rung directly on the project, by name with its key to copy, and the writes the members
	// door takes: add (a rung to a principal), change rung (grant the other, then revoke this one), and
	// remove. Each write control renders only where the reader's own verdict allows it, read once for the
	// page from the batch self-view; a rung git declares offers none.
	import { Trash2 } from '@lucide/svelte';
	import { Button } from '@riksarkivet/ui/button';
	import { Select } from '@riksarkivet/ui/select';
	import * as Table from '@riksarkivet/ui/table';
	import * as Alert from '@riksarkivet/ui/alert';
	import * as Empty from '@riksarkivet/ui/empty';
	import { Spinner } from '@riksarkivet/ui/spinner';
	import { Subject } from '#lib/access/identity/index.ts';
	import { refusalReason } from '#lib/access/levels.ts';
	import { principalKey } from '#lib/access/principal.ts';
	import DeclaredInGit, { DECLARED_GRANT_REASON } from '#lib/data/DeclaredInGit.svelte';
	import { gateOf, judge } from '#lib/remote/my-permissions.svelte.ts';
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
	import WriteGateNote from './WriteGateNote.svelte';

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
	// A role holding a rung is named by the project's roles read, beside its userset.
	const rolesRead = $derived(fetchProjectRoles(project));
	const roleNames = $derived.by(() => {
		const roles = rolesRead.current;
		return new Map(roles?.ok ? roles.data.map((r) => [r.id, r.name]) : []);
	});

	/** The verdicts every write here needs: one item, the project, asked once for the page. */
	const GRANT_RELATION: Record<Rung, string> = {
		admin: 'can_grant_admin',
		member: 'can_grant_member',
	};
	$effect(() => {
		judge([{ kind: 'project', id: project, relations: Object.values(GRANT_RELATION) }]);
	});
	const gates = $derived(
		Object.fromEntries(
			RUNGS.map((rung) => [rung, gateOf('project', project, [GRANT_RELATION[rung]])]),
		) as Record<Rung, ReturnType<typeof gateOf>>,
	);
	const may = (rung: Rung): boolean => gates[rung].state === 'allowed';
	const grantable = $derived(RUNGS.filter(may));

	/** Whether `user` holds `rung` directly. */
	const holds = (user: string, rung: Rung): boolean =>
		members.some((m) => m.user === user && m.relation === rung);
	const other = (rung: Rung): Rung => (rung === 'admin' ? 'member' : 'admin');

	let busy = $state(false);
	let message = $state<{ ok: boolean; text: string } | null>(null);
	let adding = $state('');
	let addRung = $state<string>('member');

	function failed(status: number, detail: string, what: string): void {
		message = {
			ok: false,
			text:
				status === 0
					? `Not confirmed: the catalog did not answer, so ${what} may have happened.`
					: `${what[0]?.toUpperCase()}${what.slice(1)} was refused: ${refusalReason(status, detail)}.`,
		};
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
				message = { ok: true, text: `Added ${user} as ${rung}.` };
				adding = '';
			} else failed(res.status, res.detail, `adding ${user}`);
		} finally {
			busy = false;
		}
	}

	async function change(m: ProjectMember): Promise<void> {
		if (busy) return;
		const to = other(m.relation);
		busy = true;
		message = null;
		try {
			const granted = await grantMember({ project, user: m.user, relation: to });
			if (!granted.ok) return failed(granted.status, granted.detail, `making it ${to}`);
			const revoked = await revokeMember({ project, user: m.user, relation: m.relation });
			if (!revoked.ok)
				return failed(revoked.status, revoked.detail, `removing the ${m.relation} access`);
			message = { ok: true, text: `Changed to ${to}.` };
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
			if (res.ok) message = { ok: true, text: `Removed the ${m.relation} access.` };
			else failed(res.status, res.detail, `removing the ${m.relation} access`);
		} finally {
			busy = false;
		}
	}
</script>

{#snippet who(user: string)}
	{@const role = roleIdOf(user)}
	{#if role !== null}<span class="mr-1">role {roleNames.get(role) ?? role}</span>{/if}
	<Subject value={user} />
{/snippet}

<section class="flex flex-col gap-3 text-[0.8125rem]" data-testid="project-members">
	{#if answer === undefined}
		<Spinner label="Reading the members…" showLabel />
	{:else if !answer.ok}
		<Alert.Root variant="warning" size="sm" data-testid="members-unread">
			<Alert.Title>
				The members of project <span class="font-mono">{project}</span> could not be listed: {refusalReason(
					answer.status,
					answer.detail,
				)}. Listing them is a security admin's.
			</Alert.Title>
		</Alert.Root>
	{:else if members.length === 0}
		<Empty.Root size="sm" align="start">
			<Empty.Description>No one holds access directly on this project.</Empty.Description>
		</Empty.Root>
	{:else}
		<Table.Root class="text-[0.8125rem]">
			<Table.Header>
				<Table.Row>
					<Table.Head>who</Table.Head>
					<Table.Head>access level</Table.Head>
					<Table.Head><span class="sr-only">managed by</span></Table.Head>
					<Table.Head><span class="sr-only">actions</span></Table.Head>
				</Table.Row>
			</Table.Header>
			<Table.Body>
				{#each members as m (`${m.user} ${m.relation}`)}
					{@const git = managedByGit(m)}
					{@const to = other(m.relation)}
					<Table.Row data-testid="member-row">
						<Table.Cell>{@render who(m.user)}</Table.Cell>
						<Table.Cell class="font-mono">{m.relation}</Table.Cell>
						<Table.Cell>
							{#if git}<DeclaredInGit reason={DECLARED_GRANT_REASON} />{/if}
						</Table.Cell>
						<Table.Cell class="text-right">
							{#if !git}
								{#if may(m.relation) && may(to) && !holds(m.user, to)}
									<Button
										variant="ghost"
										size="xs"
										disabled={busy}
										aria-label={`Make ${principalKey(m.user)} ${to}`}
										onclick={() => void change(m)}>Make {to}</Button
									>
								{/if}
								{#if may(m.relation)}
									<Button
										variant="ghost"
										size="xs"
										class="text-muted-foreground hover:text-destructive"
										disabled={busy}
										aria-label={`Remove ${principalKey(m.user)} as ${m.relation}`}
										onclick={() => void remove(m)}
									>
										<Trash2 size={12} /> remove
									</Button>
								{/if}
							{/if}
						</Table.Cell>
					</Table.Row>
				{/each}
			</Table.Body>
		</Table.Root>
	{/if}

	<WriteGateNote gates={Object.values(gates)} />

	{#if grantable.length > 0}
		<form
			class="flex flex-wrap items-start gap-2"
			aria-label="Add a member"
			onsubmit={(e) => {
				e.preventDefault();
				void add();
			}}
		>
			<PrincipalField bind:value={adding} label="Member to add" searchable />
			<Select
				bind:value={addRung}
				ariaLabel="Access level"
				options={grantable.map((r) => ({ value: r, label: r }))}
			/>
			<Button size="sm" type="submit" disabled={busy || !adding.trim()}>Add member</Button>
		</form>
	{/if}

	{#if message}
		<Alert.Root
			live={message.ok ? 'polite' : 'assertive'}
			variant={message.ok ? 'success' : 'destructive'}
			size="sm"
			data-testid="members-message"
		>
			<Alert.Title>{message.text}</Alert.Title>
		</Alert.Root>
	{/if}
</section>
