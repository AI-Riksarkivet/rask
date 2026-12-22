<script lang="ts">
	import { Avatar, AvatarFallback } from '@ui-kit/core/avatar';
	import * as DropdownMenu from '@ui-kit/core/dropdown-menu';
	import { Button } from '@ui-kit/core/button';
	import { appearance } from '@ui-kit/core/appearance';
	import { Sun, Moon, LogIn, LogOut } from '@lucide/svelte';
	import type { NavUser } from './nav-config.ts';

	// The account menu: who is signed in, the theme, and sign in or sign out. Signing out is a callback and has no
	// address, so that no link from elsewhere can sign somebody out.
	let {
		user = null,
		authEnabled = false,
		pathname = '',
		onsignout,
	}: {
		user?: NavUser | null;
		authEnabled?: boolean;
		pathname?: string;
		onsignout?: (() => void) | undefined;
	} = $props();

	const signedIn = $derived(!!user);
	const identity = $derived(
		user ??
			(authEnabled
				? { name: 'Sign in', email: 'not signed in', initials: '?' }
				: { name: 'Not signed in', email: 'auth disabled on this stack', initials: '—' }),
	);
	// The login page checks that the path is a local one.
	const loginHref = $derived(`/auth/login?redirect=${encodeURIComponent(pathname || '/')}`);
</script>

<DropdownMenu.Root>
	<DropdownMenu.Trigger>
		{#snippet child({ props })}
			<Button {...props} variant="ghost" size="icon" class="rounded-full" aria-label="Account">
				<Avatar class="size-7 rounded-full">
					<AvatarFallback class="rounded-full text-xs">{identity.initials ?? '—'}</AvatarFallback>
				</Avatar>
			</Button>
		{/snippet}
	</DropdownMenu.Trigger>
	<DropdownMenu.Content class="min-w-56 rounded-lg" side="bottom" align="end" sideOffset={4}>
		<DropdownMenu.Label class="p-0 font-normal">
			<div class="flex items-center gap-2 px-1 py-1.5 text-left text-sm">
				<Avatar class="size-8 rounded-lg">
					<AvatarFallback class="rounded-lg">{identity.initials ?? '—'}</AvatarFallback>
				</Avatar>
				<div class="grid flex-1 text-left text-sm leading-tight">
					<span class="truncate font-medium">{identity.name}</span>
					<span class="truncate text-xs">{identity.email ?? 'local'}</span>
				</div>
			</div>
		</DropdownMenu.Label>
		<DropdownMenu.Separator />
		<DropdownMenu.Item onclick={() => appearance.set({ mode: appearance.dark ? 'light' : 'dark' })}>
			<Sun class="size-4 dark:hidden" />
			<Moon class="hidden size-4 dark:block" />
			Toggle theme
		</DropdownMenu.Item>
		{#if authEnabled}
			<DropdownMenu.Separator />
			{#if signedIn}
				<DropdownMenu.Item onSelect={() => onsignout?.()}>
					<LogOut class="size-4" />
					Sign out
				</DropdownMenu.Item>
			{:else}
				<DropdownMenu.Item>
					{#snippet child({ props })}
						<a {...props} href={loginHref}>
							<LogIn class="size-4" />
							Sign in
						</a>
					{/snippet}
				</DropdownMenu.Item>
			{/if}
		{/if}
	</DropdownMenu.Content>
</DropdownMenu.Root>
