<script lang="ts">
	import { page } from '$app/state';
	import NamespacePage from '#lib/pages/NamespacePage.svelte';
</script>

<NamespacePage scope={page.params.project ?? ''} ns={page.params.namespace ?? ''} />
