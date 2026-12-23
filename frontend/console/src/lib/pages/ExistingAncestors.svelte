<script lang="ts">
	// Links from an object the reader cannot see to those of its ancestors that the reader can.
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
					<Link class="underline underline-offset-2" href={a.href}>{a.name}</Link>
				</li>
			{/each}
		</ul>
	</nav>
{/if}
