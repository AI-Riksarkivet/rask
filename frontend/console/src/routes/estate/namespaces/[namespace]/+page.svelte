<script lang="ts">
	import { page } from '$app/state';
	import NamespacePage from '#lib/pages/NamespacePage.svelte';
</script>

<NamespacePage scope={null} ns={page.params.namespace ?? ''} />
