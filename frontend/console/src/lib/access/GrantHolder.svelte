<script lang="ts">
	// Who holds a grant: the key to copy, after the name of the role where it is one.
	import { roleIdOf } from '#lib/remote/people.api.ts';
	import { Subject } from './identity/index.ts';
	import { roleWords } from './way-words.ts';
	import type { RoleFacts } from './ways.ts';

	let { subject, roles }: { subject: string; roles: ReadonlyMap<string, RoleFacts> } = $props();

	const role = $derived(roleIdOf(subject));
</script>

{#if role !== null}<span class="mr-1">role {roleWords(role, roles)}</span>{/if}
<Subject value={subject} class="bg-muted border-border mr-1 mb-[3px] rounded-sm border px-1.5" />
