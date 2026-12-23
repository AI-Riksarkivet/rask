<script lang="ts">
	// What the authorization model asks for one action or level, whoever is granted what.
	import * as Alert from '@ui-kit/core/alert';
	import * as CodeBlock from '@ui-kit/core/code-block';
	import { Select } from '@ui-kit/core/select';
	import { Spinner } from '@ui-kit/core/spinner';
	import Fold from '#lib/Fold.svelte';
	import { fetchAccessModel } from '#lib/remote/access.api.ts';
	import { parseModelTypes } from '../access.ts';
	import AccessCanvas from './AccessCanvas.svelte';
	import ActionField from './ActionField.svelte';
	import { kindWords } from './asked-words.ts';
	import type { GraphNode } from './graph.ts';
	import { refusalReason } from './levels.ts';
	import {
		buildModelGraph,
		definedRelations,
		definitionOf,
		isAbove,
		relationNodeId,
	} from './model-graph.ts';

	const read = fetchAccessModel();
	const model = $derived(read.current);
	const dsl = $derived(model?.ok ? model.data.dsl : '');

	let type = $state('table');
	const types = $derived(
		parseModelTypes(dsl).filter((name) => definedRelations(dsl, name).length > 0),
	);
	let picked = $state('can_read_data');
	/** What was picked, or the first action of a type that does not define it. */
	const relation = $derived.by(() => {
		const defined = definedRelations(dsl, type);
		if (defined.includes(picked)) return picked;
		return defined.find((name) => name.startsWith('can_')) ?? defined[0] ?? '';
	});
	const graph = $derived(buildModelGraph(dsl, type, relation));
	const line = $derived(definitionOf(dsl, type, relation));

	const describe = (node: GraphNode) => ({
		kind: kindWords(node.fgaType),
		name: node.label,
		note: isAbove(node.id) ? 'that holds it' : null,
		title: node.via ?? node.label,
	});
</script>

{#if model === undefined}
	<Spinner label="Reading the model…" showLabel />
{:else if !model.ok}
	<Alert.Root variant="destructive" size="sm">
		<Alert.Title>
			The authorization model could not be read: {refusalReason(model.status, model.detail)}.
		</Alert.Title>
	</Alert.Root>
{:else}
	<div class="flex flex-wrap items-center gap-x-3 gap-y-2">
		<span class="text-muted-foreground">What lets someone</span>
		<div class="w-64 max-w-full">
			<ActionField
				bind:value={() => relation, (next) => (picked = next)}
				label="What the model gives"
				{dsl}
				kind={type}
			/>
		</div>
		<span class="text-muted-foreground">on a</span>
		<div class="w-48">
			<Select
				bind:value={type}
				ariaLabel="Type of the model"
				options={types.map((name) => ({ value: name, label: kindWords(name) }))}
			/>
		</div>
	</div>
	<div class="flex h-[26rem] max-h-[60vh]">
		<AccessCanvas {graph} {describe} around={relationNodeId(type, relation)} />
	</div>
	<p class="text-muted-foreground m-0 max-w-[85ch]">
		Each arrow gives what it points to. A name drawn faint is worked out by the model, and no grant
		can give it.
		{#if line}The model writes it <code class="text-foreground">{line}</code>.{/if}
	</p>
	<Fold label="The whole model as it is written">
		<CodeBlock.Root size="sm" class="mt-2">
			<CodeBlock.Content code={dsl} class="max-h-[32rem]" aria-label="The authorization model" />
		</CodeBlock.Root>
	</Fold>
{/if}
