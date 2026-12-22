import { error } from '@sveltejs/kit';
import { fetchMe, MeSchema, parse, type Me } from '#lib/api/index.ts';
import { timeoutSignal, upstreamJSON } from '#lib/api/client.ts';
import { auth, initAuth, login, sessionToUser } from '#lib/auth.svelte.ts';
import { CATALOG_API } from '#lib/upstreams.ts';
import type { LayoutLoad } from './$types';

export const ssr = false;
export const prerender = false;

/** The pages that a signed-out visitor may open. */
const ROUND_TRIP = /^\/auth\/(login|callback)(\?|$)/;

/**
 * Sends a signed-out visitor to the issuer, which returns them to the page they asked for.
 *
 * `me` is `null` when nobody is signed in and also when the catalog did not answer; `hasSession` tells the two apart.
 * Use `load`'s own `fetch` for every request, so that `invalidate()` on `/config.json` or `/management/v1/me` runs this
 * again.
 */
export const load: LayoutLoad = async ({ fetch, url, untrack }) => {
	await initAuth(fetch);
	if (auth.configError) error(503, `Sign-in is not configured: ${auth.configError}`);
	const path = untrack(() => url.pathname + url.search);
	if (auth.enabled && !auth.session && !ROUND_TRIP.test(path)) {
		await login(path);
		// Never resolves, so that no page shows while the browser leaves.
		await new Promise<never>(() => {});
	}
	return {
		user: sessionToUser(auth.session),
		authEnabled: auth.enabled,
		hasSession: auth.session !== null,
		me: auth.enabled
			? await fetchMe({
					catalogUrl: CATALOG_API,
					accessToken: auth.session?.accessToken,
					fetchFn: fetch,
				})
			: await anonymousMe(fetch),
	};
};

/** With sign-in off the catalog answers for an anonymous caller. `null` on any failure. */
async function anonymousMe(fetch: typeof globalThis.fetch): Promise<Me | null> {
	const res = await upstreamJSON({
		fetch,
		base: CATALOG_API,
		path: '/management/v1/me',
		init: { signal: timeoutSignal() },
		upstream: 'catalog',
	});
	if (!res.ok) return null;
	try {
		return parse(MeSchema, res.data);
	} catch {
		return null;
	}
}
