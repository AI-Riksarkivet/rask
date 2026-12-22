<script lang="ts">
	// Moves the viewport to one node when `target` changes. Pass a new object to move to the same node again. It must be
	// rendered inside `<SvelteFlow>`.
	import { useSvelteFlow, type FitViewOptions } from '@xyflow/svelte';
	import { tick } from 'svelte';

	let {
		target,
		padding = 0.22,
	}: { target: { id: string } | null; padding?: FitViewOptions['padding'] } = $props();
	const { fitView } = useSvelteFlow();

	$effect(() => {
		const t = target;
		if (!t) return;
		tick().then(() => fitView({ nodes: [{ id: t.id }], padding, duration: 350, maxZoom: 1.1 }));
	});
</script>
