<script lang="ts">
	import { page } from '$app/state';
	import WarehousePage from '#lib/pages/WarehousePage.svelte';
</script>

<WarehousePage scope={page.params.project ?? ''} id={page.params.warehouse ?? ''} />
