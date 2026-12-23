<script lang="ts">
	// Moves the pane just so far that a node reached with the keyboard stands in it. Svelte Flow does this only for nodes
	// that take the focus themselves, and in these graphs the link or button inside a node takes it. It must be rendered
	// inside `<SvelteFlow>`.
	import { useSvelteFlow } from '@xyflow/svelte';
	import { tick } from 'svelte';
	import { on } from 'svelte/events';

	const { getNodesBounds, getViewport, setViewport } = useSvelteFlow();

	/** Screen pixels kept free beside the node. */
	const MARGIN = 16;

	/** How far one axis moves for the node to stand in the pane. A node larger than the pane shows its start. */
	function shift(from: number, length: number, size: number): number {
		if (from < MARGIN || length > size - 2 * MARGIN) return MARGIN - from;
		return Math.min(0, size - MARGIN - (from + length));
	}

	function follow(anchor: HTMLElement) {
		const pane = anchor.closest('.svelte-flow');
		if (!(pane instanceof HTMLElement)) return;
		return on(pane, 'focusin', async ({ target }) => {
			// A node that was clicked is in sight, and must not move away under the pointer.
			if (!(target instanceof HTMLElement) || !target.matches(':focus-visible')) return;
			const id = target.closest('.svelte-flow__node')?.getAttribute('data-id');
			if (!id) return;
			const { x, y, zoom } = getViewport();
			const node = getNodesBounds([id]);
			await setViewport({
				x: x + shift(node.x * zoom + x, node.width * zoom, pane.clientWidth),
				y: y + shift(node.y * zoom + y, node.height * zoom, pane.clientHeight),
				zoom,
			});
			await tick();
			// The pane itself may stand partly outside the window.
			target.scrollIntoView({ block: 'nearest', inline: 'nearest' });
		});
	}
</script>

<!-- Only there to find the flow's pane from. -->
<span hidden {@attach follow}></span>
