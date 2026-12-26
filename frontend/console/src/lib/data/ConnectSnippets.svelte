<script lang="ts">
	// The Connect tab: a pylance and a LanceDB snippet that open this table, namespace or warehouse, or one that reads the
	// rows through the catalog where it hands out no file.
	import * as Alert from '@ui-kit/core/alert';
	import { Button } from '@ui-kit/core/button';
	import * as CodeBlock from '@ui-kit/core/code-block';
	import { KeyRound } from '@lucide/svelte';
	import { auth, expired, renew } from '#lib/auth.svelte.ts';
	import { shortMoment } from '#lib/moment.ts';
	import { CATALOG_API } from '#lib/upstreams.ts';
	import { connectSnippets, rowsSnippet, type ConnectRequest } from './connect';

	let {
		id,
		kind,
		classified = [],
	}: {
		id: string;
		kind: ConnectRequest['kind'];
		/** The table's classified columns. With any, the catalog gives nobody a storage credential for it. */
		classified?: string[];
	} = $props();

	const request = $derived<ConnectRequest>({
		catalogUrl: `${location.origin}${CATALOG_API}`,
		id,
		kind,
		signIn: auth.enabled && auth.issuer ? { issuer: auth.issuer, scopes: auth.scopes } : null,
	});
	const clients = $derived.by(() => {
		if (classified.length > 0)
			return [{ name: 'Python', install: 'pylance lance-namespace', code: rowsSnippet(request) }];
		const { pylance, lancedb } = connectSnippets(request);
		return [
			{ name: 'pylance', install: 'pylance lance-namespace', code: pylance },
			{ name: 'LanceDB', install: 'lancedb', code: lancedb },
		];
	});

	const ending = (expiresAt: number): string =>
		expiresAt > 0 ? `until ${shortMoment(expiresAt * 1000)}` : 'without an end';

	let copied = $state.raw<{ ok: boolean; text: string } | null>(null);

	/** The token goes to the clipboard alone. It is never drawn, and copying it is no write that the activity log keeps. */
	async function copyToken(): Promise<void> {
		copied = null;
		// A laptop that slept can hold a token that ended before its renewal.
		if (auth.session && expired(auth.session)) await renew();
		const session = auth.session;
		if (session === null || expired(session)) {
			copied = { ok: false, text: 'Nothing was copied: your session has ended. Sign in again.' };
			return;
		}
		try {
			await navigator.clipboard.writeText(session.accessToken);
			// The console renews its own token, so the one copied can end before the one named below.
			copied = { ok: true, text: `Token copied. It works ${ending(session.expiresAt)}.` };
		} catch {
			copied = { ok: false, text: 'The browser refused the copy, so nothing was copied.' };
		}
	}
</script>

<section class="flex flex-col gap-4" data-testid="connect">
	<p class="text-muted-foreground max-w-[78ch] text-sm">
		{#if classified.length > 0}
			The catalog gives nobody the files of this table, because
			{#if classified.length === 1}
				its column <code class="font-mono">{classified[0]}</code> is classified.
			{:else}
				{classified.length} of its columns are classified.
			{/if}
			It reads the rows itself and sends them to whoever may read the table. Set
			<code class="font-mono">RASK_TOKEN</code> to your bearer and run this.
		{:else}
			Any engine reaches this {kind} through the catalog's Lance REST namespace, signed in as you. Set
			<code class="font-mono">RASK_TOKEN</code> to your bearer and run one of these.
		{/if}
	</p>
	{#if auth.session}
		<div class="flex flex-col gap-2">
			<div class="flex flex-wrap items-center gap-x-3 gap-y-2">
				<Button variant="secondary" size="sm" onclick={copyToken}>
					<KeyRound aria-hidden="true" /> Copy token
				</Button>
				<p class="text-muted-foreground max-w-[78ch] text-sm" data-testid="token-terms">
					It carries all your rights in rask and works {ending(auth.session.expiresAt)}, for whoever
					holds it.
				</p>
			</div>
			{#if copied}
				<Alert.Root
					variant={copied.ok ? 'success' : 'destructive'}
					live={copied.ok ? 'polite' : 'assertive'}
					size="sm"
				>
					<Alert.Title>{copied.text}</Alert.Title>
				</Alert.Root>
			{/if}
		</div>
	{/if}
	{#each clients as client (client.name)}
		<CodeBlock.Root data-testid="connect-{client.name.toLowerCase()}">
			<CodeBlock.Header>
				<CodeBlock.Title>{client.name}</CodeBlock.Title>
				<span class="text-muted-foreground font-mono text-xs">pip install {client.install}</span>
				<CodeBlock.Actions>
					<CodeBlock.CopyButton value={client.code} label="{client.name} snippet" />
				</CodeBlock.Actions>
			</CodeBlock.Header>
			<CodeBlock.Content code={client.code} aria-label="{client.name} snippet" />
		</CodeBlock.Root>
	{/each}
</section>
