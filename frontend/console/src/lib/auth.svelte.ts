/**
 * Sign-in in the browser: OpenID Connect authorization code with PKCE, as a public client.
 *
 * The tokens are kept in memory only. `sessionStorage` holds the PKCE verifier and the return path for the
 * length of one redirect. A reload starts signed out and goes back to the issuer.
 *
 * The refresh token (the `offline_access` scope) is exchanged shortly before the access token expires and
 * when a door answers 401. A session that cannot be renewed has ended: the page stays and offers to sign in
 * again, because a redirect would throw away what the person typed. Renewal never uses an iframe, which the
 * console's own policy forbids.
 *
 * The issuer, client and scopes come from `/config.json`. Sign-in is off only where it says
 * `{"signIn": false}`; the console refuses to run on a missing or malformed one.
 */
import {
	ErrorResponse,
	InMemoryWebStorage,
	User,
	UserManager,
	WebStorageStateStore,
} from 'oidc-client-ts';
import * as v from 'valibot';
import { askAgainIfDropped, setBearerProvider, setBearerRenewal } from '#lib/api/client.ts';
import { sameOriginPath } from './return-path.ts';

/** `/config.json`. `scopes` must carry the lakehouse's audience scope (Dex's
 *  `audience:server:client_id:<audience>`): the doors refuse a token whose `aud` does not name it. */
const SignInConfigSchema = v.object({
	/** Absolute, or a path on this origin (`/dex`). */
	issuer: v.pipe(v.string(), v.minLength(1)),
	clientId: v.pipe(v.string(), v.minLength(1)),
	scopes: v.array(v.string()),
});
const SignInOffSchema = v.object({ signIn: v.literal(false) });
const ConsoleConfigSchema = v.union([SignInOffSchema, SignInConfigSchema]);
export type ConsoleConfig = v.InferOutput<typeof SignInConfigSchema>;

export interface Session {
	sub: string;
	name: string;
	email: string | null;
	accessToken: string;
	/** Epoch seconds; 0 when the token names no expiry. */
	expiresAt: number;
}

class AuthState {
	/** Whether this stack signs people in at all. */
	enabled = $state(false);
	/** Why the console has no usable `/config.json`, as a sentence; it then runs nothing. */
	configError = $state<string | null>(null);
	session = $state.raw<Session | null>(null);
	/** The session's token expired or was refused, and the issuer gave no new one. */
	ended = $state(false);
	/** The issuer and scopes the connect snippets name; empty where sign-in is off. */
	issuer = $state<string | null>(null);
	scopes = $state.raw<readonly string[]>([]);
}

export const auth = new AuthState();

let manager: UserManager | null = null;
let ready: Promise<void> | null = null;

function toSession(user: User): Session {
	const claims = user.profile;
	const email = typeof claims.email === 'string' ? claims.email : null;
	return {
		sub: claims.sub,
		name: String(claims.name ?? claims.preferred_username ?? email ?? claims.sub),
		email,
		accessToken: user.access_token,
		expiresAt: user.expires_at ?? 0,
	};
}

type ConfigRead = { off: true } | { off: false; config: ConsoleConfig } | { error: string };

async function readConfig(fetch: typeof globalThis.fetch): Promise<ConfigRead> {
	const unusable = (why: string) => ({ error: `Sign-in is not configured: /config.json ${why}` });
	let body: unknown;
	try {
		const res = await askAgainIfDropped(() =>
			fetch('/config.json', { headers: { accept: 'application/json' } }),
		);
		if (!res.ok) return unusable(`answered ${res.status}`);
		body = await res.json();
	} catch (err) {
		if (err instanceof SyntaxError) return unusable(`is not JSON: ${err.message}`);
		return {
			error: `The console could not load its settings: ${String(err)}. Reload the page to try again.`,
		};
	}
	const read = v.safeParse(ConsoleConfigSchema, body);
	if (!read.success) return unusable(`is malformed: ${v.summarize(read.issues)}`);
	return 'signIn' in read.output ? { off: true } : { off: false, config: read.output };
}

/** Read the config and build the OIDC client, once: every caller awaits the first call, whose `fetch` it
 *  uses. */
export function initAuth(fetch: typeof globalThis.fetch = globalThis.fetch): Promise<void> {
	ready ??= (async () => {
		setBearerProvider(() => auth.session?.accessToken);
		setBearerRenewal(() => renew({ refused: true }));
		const read = await readConfig(fetch);
		if ('error' in read) {
			auth.configError = read.error;
			return;
		}
		if (read.off) return;
		const config = read.config;
		const authority = new URL(config.issuer, location.origin).href.replace(/\/$/, '');
		manager = new UserManager({
			authority,
			client_id: config.clientId,
			redirect_uri: `${location.origin}/auth/callback`,
			post_logout_redirect_uri: `${location.origin}/`,
			response_type: 'code',
			scope: config.scopes.join(' '),
			userStore: new WebStorageStateStore({ store: new InMemoryWebStorage() }),
			stateStore: new WebStorageStateStore({ store: window.sessionStorage }),
			loadUserInfo: false,
			automaticSilentRenew: false,
			monitorSession: false,
		});
		manager.events.addUserLoaded((user) => {
			if (signingOut) return;
			auth.session = toSession(user);
			auth.ended = false;
		});
		manager.events.addAccessTokenExpiring(() => void renew());
		auth.issuer = authority;
		auth.scopes = config.scopes;
		auth.enabled = true;
	})();
	return ready;
}

/** Set by `logout`: a renewal that settles while the browser is leaving signs nobody back in. */
let signingOut = false;
let renewing: Promise<boolean> | null = null;
/** Whether a caller of the exchange in flight came from a door's 401. */
let doorRefused = false;

/** Exchange the refresh token for a new access token, and answer whether the session now holds one. Callers
 *  during an exchange share its answer, so a burst of 401s spends one refresh token.
 *
 *  A failed exchange ends the session only when its token is useless: a door refused it (`refused`) or it
 *  has expired. An early renewal that fails while the token is still good ends nothing. */
export function renew({ refused = false } = {}): Promise<boolean> {
	// Without this every poll a page makes would ask the issuer again.
	if (auth.ended || auth.session === null) return Promise.resolve(false);
	doorRefused ||= refused;
	renewing ??= (async () => {
		try {
			const held = await manager?.getUser();
			if (!manager || !held?.refresh_token) return false;
			const user = await manager.signinSilent();
			// The person signed out while the exchange was in flight.
			if (!user || auth.session === null) return false;
			auth.session = toSession(user);
			return true;
		} catch {
			return false;
		}
	})().then((renewed) => {
		const useless = doorRefused || (auth.session !== null && expired(auth.session));
		renewing = null;
		doorRefused = false;
		if (renewed) auth.ended = false;
		else if (auth.session !== null && useless) auth.ended = true;
		return renewed;
	});
	return renewing;
}

/** `/auth/login?prompt=login`: OIDC's `prompt=login`, which makes an issuer that keeps a session
 *  authenticate the person again. Dex reads it only with `DEX_SESSIONS_ENABLED`. */
export const REAUTHENTICATE = { param: 'prompt', value: 'login' } as const;

/** Send the browser to the issuer; it comes back to `/auth/callback` and then to `returnTo`. */
export async function login(returnTo: string, { reauthenticate = false } = {}): Promise<void> {
	await initAuth();
	if (!manager) return;
	await manager.signinRedirect({
		state: { returnTo },
		// The issuer takes the page's place in the history. Left behind it, the issuer would sign the reader in again on
		// every Back, and they could never leave the page.
		redirectMethod: 'replace',
		...(reauthenticate ? { prompt: REAUTHENTICATE.value } : {}),
	});
}

/** How a sign-in ended. `returnTo` is the path the person was on when they were sent to sign in. */
export type SignIn =
	| { ok: true; returnTo: string }
	| { ok: false; returnTo: string; reason: string };

/** Finish the redirect. */
export async function completeLogin(): Promise<SignIn> {
	await initAuth();
	if (!manager) return { ok: true, returnTo: '/' };
	try {
		const user = await manager.signinRedirectCallback();
		auth.session = toSession(user);
		auth.ended = false;
		return { ok: true, returnTo: returnPath(user.state) };
	} catch (err) {
		return {
			ok: false,
			// The issuer's refusal brings the state back. Any other failure happened before the state was read.
			returnTo: returnPath(err instanceof ErrorResponse ? err.state : undefined),
			reason: err instanceof Error ? err.message : String(err),
		};
	}
}

function returnPath(state: unknown): string {
	const parsed = v.safeParse(v.object({ returnTo: v.string() }), state);
	return parsed.success ? sameOriginPath(parsed.output.returnTo) : '/';
}

/** End the session here, and at the issuer when it advertises an end-session endpoint.
 *
 *  Do not remove the user before `signoutRedirect`: it reads the held id token for `id_token_hint`, and
 *  removes the user itself.
 *
 *  An issuer with no such endpoint would sign whoever comes next straight back in from the session it
 *  keeps, so the browser goes to the sign-in route with `prompt=login`. */
export async function logout(): Promise<void> {
	await initAuth();
	signingOut = true;
	auth.session = null;
	auth.ended = false;
	if (!manager) {
		location.assign('/');
		return;
	}
	const metadata = await manager.metadataService.getMetadata().catch(() => null);
	if (metadata?.end_session_endpoint) {
		await manager.signoutRedirect();
		return;
	}
	await manager.removeUser();
	const next = new URLSearchParams({ [REAUTHENTICATE.param]: REAUTHENTICATE.value });
	location.assign(`/auth/login?${next}`);
}

/** A token with no expiry claim never expires. */
export function expired(session: Session, nowSeconds = Math.floor(Date.now() / 1000)): boolean {
	return session.expiresAt > 0 && session.expiresAt <= nowSeconds;
}

/** The identity the shell's account menu shows. */
export interface SessionUser {
	name: string;
	email?: string;
	initials?: string;
}

function initialsOf(name: string): string {
	const words = name.trim().split(/\s+/).filter(Boolean);
	const letters =
		words.length >= 2 ? words[0]![0]! + words[1]![0]! : (words[0] ?? name).slice(0, 2);
	return letters.toUpperCase();
}

export function sessionToUser(session: Session | null): SessionUser | null {
	if (!session) return null;
	const name = session.name || session.email || session.sub;
	const user: SessionUser = { name, initials: initialsOf(name) };
	if (session.email) user.email = session.email;
	return user;
}
