<script lang="ts">
	// Where to go from an object the reader cannot see: its ancestors that DO exist for them, each a
	// link, and none that does not. An ancestor is linked only once the catalog answered it: the project
	// in the URL by its record, the warehouse by its record (the estate's own, which has none, by its
	// describe), each namespace above by its describe. One refused or missing is left out, so the page
	// never sends the reader on to a second "no such object". While an answer is out, nothing is said.
	import Link from '#lib/Link.svelte';
	import type { ObjectKind, Scope } from '#lib/scope.ts';
	import { ancestorReads } from './ancestors';

	let { scope, kind, id }: { scope: Scope; kind: ObjectKind; id: string } = $props();

	const ancestors = $derived(ancestorReads(scope, kind, id));
	const existing = $derived(ancestors.filter((a) => a.read.current?.ok === true));
</script>

{#if existing.length > 0}
	<nav aria-label="Where to go next" data-testid="existing-ancestors">
		<p class="text-muted-foreground m-0 mb-1 text-sm">You can open:</p>
		<ul class="m-0 flex list-none flex-wrap gap-x-4 gap-y-1 p-0 text-sm">
			{#each existing as a (a.href)}
				<li>
					<span class="text-muted-foreground">{a.label}</span>
					<Link class="font-mono" href={a.href}>{a.name}</Link>
				</li>
			{/each}
		</ul>
	</nav>
{/if}
