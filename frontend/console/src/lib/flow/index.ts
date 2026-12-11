/**
 * The estate's Svelte Flow layer: one canvas, one binding.
 *
 * - `GraphCanvas` — the interactive read-only VIEWER (Background, Controls, optional MiniMap,
 *   signature-based auto-refit, framed again when its box changes size). Every graph in the console
 *   mounts it: the access graphs, a table's lineage and the project hierarchy.
 * - `layout` — the SYNCHRONOUS layered barycentre placer, generic coordinates math the access graphs
 *   and a table's lineage share. It implements the first three phases of Sugiyama and stops before coordinate assignment.
 * - `FlowAutoFit` — the one surviving copy (`maxZoom: 1`).
 *
 * `./styles.css` is the vendor sheet's `--xy-*` theme mapped onto the OKLCH tokens — imported per page
 * in `app.css` under `layer(base)`, immediately after `@xyflow/svelte/dist/style.css`. It lives here
 * and not in `@riksarkivet/ui` because the design system carries no vendor-canvas bindings.
 *
 * Everything this module exports is domain-free: it knows nodes, edges and boxes, never a catalog object.
 * The FGA graph builders stay with the access pages (`#lib/access`). The one domain view kept in this
 * folder, `./hierarchy` (project › warehouse › namespace › table), is its own module: it draws on
 * `GraphCanvas`, the project page renders it, and nothing here imports it.
 */
export { default as GraphCanvas } from './GraphCanvas.svelte';
export { default as FlowAutoFit } from './FlowAutoFit.svelte';
export { layout } from './layout';
export type { LayoutEdge, Placed } from './layout';
