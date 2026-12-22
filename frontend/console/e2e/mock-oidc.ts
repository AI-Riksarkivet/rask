// The mock OIDC issuer of the tests that sign in, served under `/oidc` on the console's own origin. It refuses what Dex
// refuses for the console's client: another client or callback, a sign-in without an S256 challenge, and a verifier that
// does not match it. It gives a refresh token only for the scope `offline_access`, and each refresh token works once.
//
// A test sets the issuer's behaviour with cookies. `signIn()` sets `mock_oidc_identity`, which stands for the issuer's
// session: with it `/auth` answers at once, unless `prompt=login` asks for the login page. For the other cookies see
// `issuerBehaviour` and `withoutEndSession` in `admin/session.ts`.
//
// The authorization code itself holds who signs in, so parallel tests share no identity.

import { MOCK_OIDC_PORT } from './ports';

/** Who signs in. `token` is the bearer of the console's API calls. */
export interface MockIdentity {
	token: string;
	sub: string;
	name: string;
	email: string;
}

const COOKIE = 'mock_oidc_identity';
/** With it the discovery document has no `end_session_endpoint`, like Dex without its sessions. */
const NO_END_SESSION_COOKIE = 'mock_oidc_no_end_session';
const CLIENT_ID = 'rask-console';

/** The content of an authorization code. */
interface Grant {
	identity: MockIdentity;
	clientId: string;
	redirectUri: string;
	challenge: string;
	scope: string;
}

/** The content of a refresh token. */
interface Refresh {
	identity: MockIdentity;
	clientId: string;
	scope: string;
	/** Makes every token different, so that a used one can be recognized. */
	nonce: string;
}

/** The refresh tokens already used. */
const spent = new Set<string>();

/** How long an access token is valid, in seconds. */
const LIFETIME = 3600;

const b64url = (text: string): string => Buffer.from(text, 'utf8').toString('base64url');
const unb64url = (text: string): string => Buffer.from(text, 'base64url').toString('utf8');

function cookieOf(req: Request, name: string): string | null {
	for (const part of (req.headers.get('cookie') ?? '').split(';')) {
		const [key, ...value] = part.trim().split('=');
		if (key === name) return decodeURIComponent(value.join('='));
	}
	return null;
}

const json = (body: unknown, status = 200): Response =>
	new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } });

/** The S256 challenge of RFC 7636. */
const s256 = (verifier: string): string =>
	new Bun.CryptoHasher('sha256').update(verifier).digest('base64url');

const refused = (error: string, description: string): Response =>
	json({ error, error_description: description }, 400);

Bun.serve({
	port: MOCK_OIDC_PORT,
	async fetch(req) {
		const url = new URL(req.url);
		const origin = `http://${req.headers.get('x-forwarded-host') ?? req.headers.get('host')}`;
		const issuer = `${origin}/oidc`;

		if (url.pathname === '/.well-known/openid-configuration') {
			return json({
				issuer,
				authorization_endpoint: `${issuer}/auth`,
				token_endpoint: `${issuer}/token`,
				jwks_uri: `${issuer}/keys`,
				...(cookieOf(req, NO_END_SESSION_COOKIE)
					? {}
					: { end_session_endpoint: `${issuer}/logout` }),
				response_types_supported: ['code'],
				grant_types_supported: ['authorization_code', 'refresh_token'],
				scopes_supported: ['openid', 'profile', 'email', 'offline_access'],
				subject_types_supported: ['public'],
				id_token_signing_alg_values_supported: ['none'],
				code_challenge_methods_supported: ['S256'],
			});
		}
		if (url.pathname === '/keys') return json({ keys: [] });

		if (url.pathname === '/auth') {
			const params = url.searchParams;
			if (params.get('client_id') !== CLIENT_ID) return json({ error: 'unauthorized_client' }, 400);
			const callback = `${origin}/auth/callback`;
			if (params.get('redirect_uri') !== callback) {
				return refused('invalid_request', `redirect_uri is not the registered ${callback}`);
			}
			if (params.get('code_challenge_method') !== 'S256' || !params.get('code_challenge')) {
				return refused('invalid_request', 'PKCE S256 is required');
			}
			const failure = cookieOf(req, 'mock_oidc_error');
			if (failure) {
				const back = new URL(callback);
				back.searchParams.set('error', failure);
				back.searchParams.set('error_description', `the issuer answered ${failure}`);
				back.searchParams.set('state', params.get('state') ?? '');
				return new Response(null, { status: 302, headers: { location: back.href } });
			}
			const identity = cookieOf(req, COOKIE);
			if (!identity || params.get('prompt') === 'login') {
				return new Response('<!doctype html><title>Mock IdP</title><h1>Mock IdP login</h1>', {
					headers: { 'content-type': 'text/html' },
				});
			}
			const grant: Grant = {
				identity: JSON.parse(identity) as MockIdentity,
				clientId: CLIENT_ID,
				redirectUri: callback,
				challenge: params.get('code_challenge') ?? '',
				scope: params.get('scope') ?? '',
			};
			const back = new URL(grant.redirectUri);
			back.searchParams.set('code', b64url(JSON.stringify(grant)));
			back.searchParams.set('state', params.get('state') ?? '');
			return new Response(null, { status: 302, headers: { location: back.href } });
		}

		if (url.pathname === '/token' && req.method === 'POST') {
			const form = new URLSearchParams(await req.text());
			const tokens = (who: MockIdentity, clientId: string, access: string, lifetime: number) => {
				const now = Math.floor(Date.now() / 1000);
				const claims = {
					iss: issuer,
					aud: clientId,
					sub: who.sub,
					name: who.name,
					email: who.email,
					iat: now,
					exp: now + lifetime,
				};
				return {
					access_token: access,
					id_token: `${b64url('{"alg":"none","typ":"JWT"}')}.${b64url(JSON.stringify(claims))}.`,
					token_type: 'Bearer',
					expires_in: lifetime,
				};
			};
			const refreshFor = (who: MockIdentity, clientId: string, scope: string): string =>
				b64url(
					JSON.stringify({
						identity: who,
						clientId,
						scope,
						nonce: crypto.randomUUID(),
					} satisfies Refresh),
				);
			if (form.get('grant_type') === 'refresh_token') {
				const presented = form.get('refresh_token') ?? '';
				let held: Refresh;
				try {
					held = JSON.parse(unb64url(presented)) as Refresh;
				} catch {
					return refused('invalid_grant', 'unknown refresh token');
				}
				if (spent.has(presented)) {
					return refused('invalid_grant', 'the refresh token was already used');
				}
				const granted = held.scope.split(' ');
				const asked = (form.get('scope') ?? '').split(' ').filter(Boolean);
				if (asked.some((scope) => !granted.includes(scope))) {
					return refused(
						'invalid_scope',
						'the refresh asks for a scope the sign-in was not granted',
					);
				}
				if (form.get('client_id') !== held.clientId) {
					return refused('invalid_client', 'the refresh token was issued to another client');
				}
				if (cookieOf(req, 'mock_oidc_refuse_refresh')) {
					return refused('invalid_grant', 'the refresh token was revoked');
				}
				spent.add(presented);
				const access = cookieOf(req, 'mock_oidc_renewed_token') ?? held.identity.token;
				return json({
					...tokens(held.identity, held.clientId, access, LIFETIME),
					refresh_token: refreshFor(held.identity, held.clientId, held.scope),
				});
			}
			if (form.get('grant_type') !== 'authorization_code') {
				return refused(
					'unsupported_grant_type',
					'only the authorization code and refresh token grants',
				);
			}
			let grant: Grant;
			try {
				grant = JSON.parse(unb64url(form.get('code') ?? '')) as Grant;
			} catch {
				return refused('invalid_grant', 'unknown code');
			}
			if (form.get('client_id') !== grant.clientId) {
				return refused('invalid_client', 'the code was issued to another client');
			}
			if (form.get('redirect_uri') !== grant.redirectUri) {
				return refused('invalid_grant', 'redirect_uri differs from the authorize request');
			}
			const verifier = form.get('code_verifier');
			if (!verifier || s256(verifier) !== grant.challenge) {
				return refused('invalid_grant', 'code_verifier does not match the code_challenge');
			}
			const who = grant.identity;
			const lifetime = Number(cookieOf(req, 'mock_oidc_expires_in') ?? LIFETIME);
			return json({
				...tokens(who, grant.clientId, who.token, lifetime),
				...(grant.scope.split(' ').includes('offline_access')
					? { refresh_token: refreshFor(who, grant.clientId, grant.scope) }
					: {}),
			});
		}

		if (url.pathname === '/logout') {
			return new Response('<!doctype html><title>Mock IdP</title><h1>Mock IdP signed out</h1>', {
				headers: { 'content-type': 'text/html' },
			});
		}
		return json({ detail: `unstubbed ${req.method} ${url.pathname}` }, 404);
	},
});

console.log(`mock OIDC issuer on :${MOCK_OIDC_PORT}`);
