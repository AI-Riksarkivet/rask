<script lang="ts">
	import { page } from '$app/state';
	import WarehousePage from '#lib/pages/WarehousePage.svelte';
</script>

<WarehousePage scope={null} id={page.params.warehouse ?? ''} />
