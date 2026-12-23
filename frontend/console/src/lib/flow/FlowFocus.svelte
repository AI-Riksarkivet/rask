<script lang="ts">
	// Moves one node to the middle of the pane when `target` changes, at the zoom the reader has. Pass a new object to move
	// to the same node again. It must be rendered inside `<SvelteFlow>`.
	import { useSvelteFlow } from '@xyflow/svelte';
	import { tick, untrack } from 'svelte';

	let { target }: { target: { id: string } | null } = $props();
	const { getNodesBounds, getZoom, setViewport } = useSvelteFlow();

	let pane = $state<HTMLElement | null>(null);

	$effect(() => {
		if (target === null || pane === null) return;
		const { id } = target;
		const at = pane;
		// The pane's own size, because Svelte Flow's is a frame late when the pane was just resized.
		void tick().then(() => {
			const { x, y, width, height } = getNodesBounds([id]);
			const zoom = getZoom();
			void setViewport(
				{
					x: at.clientWidth / 2 - (x + width / 2) * zoom,
					y: at.clientHeight / 2 - (y + height / 2) * zoom,
					zoom,
				},
				{ duration: 350 },
			);
		});
	});

	function findPane(anchor: HTMLElement): void {
		const found = anchor.closest('.svelte-flow');
		untrack(() => (pane = found instanceof HTMLElement ? found : null));
	}
</script>

<!-- Only there to find the flow's pane from. -->
<span hidden {@attach findPane}></span>
