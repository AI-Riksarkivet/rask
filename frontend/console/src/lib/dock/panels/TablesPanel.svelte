<script lang="ts">
	/**
	 * The catalog's table registry — the component a project's Tables tab renders, here over every table
	 * the reader is answered, each with its project.
	 *
	 * `TableRegistry` reads through the shared read instances (`fetchTables`), so the panel is a sizing
	 * wrapper: the SAME component as the project's tab, in a different frame, showing the last rows it
	 * read again at once when the dock remounts it.
	 */
	import TableRegistry from '#lib/data/TableRegistry.svelte';

	/** The panel's own label filter: kept out of the URL, so choosing a label keeps the reader on the
	 *  workbench. It resets when the dock remounts the panel, as the registry's search does. */
	let label = $state('');
</script>

<div class="bg-background h-full min-h-0 overflow-auto">
	<TableRegistry project={null} {label} onlabelchange={(next) => (label = next)} frame="panel" />
</div>
