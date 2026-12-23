<script lang="ts">
	// Who a stored tuple grants something to: a person or an account by name, or everyone in a role.
	import { fetchStoredRole } from '#lib/remote/access.api.ts';
	import { roleIdOf } from '#lib/remote/people.api.ts';
	import { Subject } from './identity/index.ts';
	import { roleIdInShort } from './way-words.ts';

	let { user }: { user: string } = $props();

	const role = $derived(roleIdOf(user));
	const read = $derived(role === null ? null : fetchStoredRole(role));
</script>

{#if role === null}
	<Subject value={user} />
{:else}
	<span title={user}>everyone in role {read?.current?.name ?? roleIdInShort(role)}</span>
{/if}
