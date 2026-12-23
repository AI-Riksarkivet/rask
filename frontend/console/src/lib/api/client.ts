// The browser's one transport to the lakehouse's doors: same-origin `/api/*`, with the signed-in person's
// bearer, which the app supplies through `setBearerProvider`.
//
// Every request leaves through `send`. On a 401 it renews the session once and sends the request again; a
// 401 means the door did nothing, so a write is as safe to resend as a read. One the network dropped may have
// arrived, so only a GET or a HEAD is sent again.
import * as v from 'valibot';

/** A read's timeout: a hung backend must not stack poll ticks. */
const FETCH_TIMEOUT_MS = 8000;

/** An Arrow write's timeout. It is long because a write given up on may land anyway. */
const WRITE_TIMEOUT_MS = 120_000;

// `AbortSignal.timeout` is missing before Safari 16 and Chrome 103. Calling it there would throw inside a
// fetcher's catch, and the app would look offline for good.
export function timeoutSignal(ms: number = FETCH_TIMEOUT_MS): AbortSignal {
	if (typeof AbortSignal.timeout === 'function') return AbortSignal.timeout(ms);
	const controller = new AbortController();
	setTimeout(() => controller.abort(), ms);
	return controller.signal;
}

/** A request's outcome. A failure's `status` is 0 when no answer came, 502 when a 200's body is not JSON or
 *  does not fit its schema, and otherwise what the door answered. */
export type ApiResult<T> = { ok: true; data: T } | ApiFailure;

/** Whether nobody can tell if a write that failed was made: no answer came, or the server failed, maybe after it. */
export const unconfirmed = ({ status }: { status: number }): boolean =>
	status === 0 || status >= 500;

/** Whether a write may have changed something. */
export const mayHaveLanded = (result: ApiResult<unknown>): boolean =>
	result.ok || unconfirmed(result);

/** A request that did not succeed, with what the door's RFC 9457 problem said. A page shows `detail` and
 *  branches on `code`, `type` and `members`, never on the sentence. */
export interface ApiFailure {
	ok: false;
	status: number;
	detail: string;
	/** `ProblemDetails.code` in `docs/catalog-openapi.json`. */
	code?: number;
	/** The problem's type URI, which tells apart refusals that share a code. */
	type?: string;
	/** The problem's extension members, such as `holds`. */
	members?: Readonly<Record<string, unknown>>;
	/** The request's own time ran out, so the door may still have acted. Only on `status: 0`. */
	timedOut?: true;
	/** The answer's `Retry-After`, when it named seconds. */
	retryAfterSeconds?: number;
}

const PROTECTED_TABLE = 'https://lance.org/problems/protectedtableerror';
const PROTECTED_PROBLEMS: ReadonlySet<string> = new Set([
	PROTECTED_TABLE,
	'https://lance.org/problems/protectedcontainererror',
]);

/** Whether a delete was refused because its object is protected against deletion. */
export function refusedAsProtected(failure: ApiFailure): boolean {
	return failure.type !== undefined && PROTECTED_PROBLEMS.has(failure.type);
}

/** The object whose protection stopped a delete, which can be one inside what was to be deleted. */
export type Protected = {
	/** A `container` is a namespace, a warehouse or a project. */
	kind: 'table' | 'container';
	/** As the catalog names it. */
	id: string;
};

/** What a refusal over deletion protection names, or `null` when it was refused for another reason. */
export function protectedObject(failure: ApiFailure): Protected | null {
	const id = failure.members?.['protected'];
	if (!refusedAsProtected(failure) || typeof id !== 'string') return null;
	return { kind: failure.type === PROTECTED_TABLE ? 'table' : 'container', id };
}

/** What a refused delete says its container still holds; empty when it names nothing. */
function heldChildren(failure: ApiFailure): string[] {
	const holds = failure.members?.['holds'];
	return Array.isArray(holds) ? holds.filter((id): id is string => typeof id === 'string') : [];
}

/** How many rows fit in one answer, where a read was refused because it asked for more than that; else null. */
export function rowsThatFit(failure: ApiFailure): number | null {
	const rows = failure.members?.['rows_that_fit'];
	return typeof rows === 'number' && Number.isInteger(rows) && rows >= 1 ? rows : null;
}

/** What stands in the way of a warehouse's delete or a namespace's drop: what it holds, dropped objects that can still
 *  be restored into it, or files of destroyed tables that maintenance has yet to delete. */
export type Hold = {
	kind: 'children' | 'trash' | 'files';
	/** As the catalog lists them: a name can stand twice, for two dropped objects that had it. */
	names: string[];
};

const HOLD_PROBLEMS: ReadonlyMap<string, Hold['kind']> = new Map([
	['https://lance.org/problems/containerholdserror', 'children'],
	['https://lance.org/problems/heldintrasherror', 'trash'],
	['https://lance.org/problems/bytesawaitingpurgeerror', 'files'],
]);

/** The hold a refusal names, or `null` when it was refused for another reason. */
export function holdOf(failure: ApiFailure): Hold | null {
	const kind = failure.type === undefined ? undefined : HOLD_PROBLEMS.get(failure.type);
	return kind === undefined ? null : { kind, names: heldChildren(failure) };
}

const PROBLEM_MEMBERS: ReadonlySet<string> = new Set([
	'type',
	'title',
	'status',
	'detail',
	'code',
	'error',
	'instance',
]);

function refusal(status: number, body: unknown, fallback: string): ApiFailure {
	const failure: ApiFailure = { ok: false, status, detail: detailFrom(body, fallback) };
	if (body === null || typeof body !== 'object') return failure;
	const problem = body as Record<string, unknown>;
	if (typeof problem['code'] === 'number') failure.code = problem['code'];
	if (typeof problem['type'] === 'string') failure.type = problem['type'];
	const members = Object.fromEntries(
		Object.entries(problem).filter(([name]) => !PROBLEM_MEMBERS.has(name)),
	);
	if (Object.keys(members).length > 0) failure.members = members;
	return failure;
}

/** A request no answer came to. */
function unanswered(err: unknown, detail: string = String(err)): ApiFailure {
	const name = err instanceof Error ? err.name : '';
	const failure: ApiFailure = { ok: false, status: 0, detail };
	if (name === 'TimeoutError' || name === 'AbortError') failure.timedOut = true;
	return failure;
}

let bearerProvider: () => string | undefined = () => undefined;

/** Install the source of the signed-in person's access token. */
export function setBearerProvider(provider: () => string | undefined): void {
	bearerProvider = provider;
}

/** The current access token, or `undefined` when signed out or on an auth-off stack. */
function currentBearer(): string | undefined {
	return bearerProvider();
}

let renewBearer: () => Promise<boolean> = () => Promise.resolve(false);

/** Install what renews the session; it answers whether a new access token is now held. */
export function setBearerRenewal(renew: () => Promise<boolean>): void {
	renewBearer = renew;
}

/** Whether `url` resolves to this page's own origin. Off a page (a unit test) only a relative URL does. */
function sameOrigin(url: string): boolean {
	if (typeof location === 'undefined') return url.startsWith('/') && !url.startsWith('//');
	try {
		return new URL(url, location.href).origin === location.origin;
	} catch {
		return false;
	}
}

/** How long until a read the network dropped is asked again. Chromium drops every connection it is opening when an
 *  interface of the machine gains or loses an address (a VPN, a container), twice within 30 ms (measured on 158). */
const ASK_AGAIN_MS = 250;

/** The answer to `ask`, which is called once more when the network dropped the request, so only for a request that may
 *  arrive twice. */
export async function askAgainIfDropped(ask: () => Promise<Response>): Promise<Response> {
	try {
		return await ask();
	} catch (err) {
		// `fetch` rejects with a TypeError for the network, and with a DOMException for a timeout or an abort.
		if (!(err instanceof TypeError)) throw err;
	}
	await new Promise((resolve) => setTimeout(resolve, ASK_AGAIN_MS));
	return ask();
}

interface Sending {
	/** The browser's by default; a load function passes its own. */
	fetch?: typeof globalThis.fetch | undefined;
	/** The bearer of the first attempt; omitted, the installed provider's. */
	bearer?: string | undefined;
	/** How long each attempt may take; omitted, `init.signal` alone bounds it. */
	timeoutMs?: number | undefined;
}

/** The bearer a door refused although it was just renewed. It is not renewed again, or a door that refuses
 *  every token would cost the issuer one exchange a poll. */
let refusedAfterRenewal: string | undefined;

/** The one way a request leaves the browser. The bearer is attached unless the caller set `authorization`,
 *  and only to this origin: no other origin may be handed it. */
async function send(input: string, init: RequestInit, sending: Sending = {}): Promise<Response> {
	const doFetch = sending.fetch ?? globalThis.fetch;
	const attempt = (bearer: string | undefined): Promise<Response> => {
		const headers = new Headers(init.headers);
		if (bearer) headers.set('authorization', `Bearer ${bearer}`);
		const ask = (): Promise<Response> => {
			const signal = sending.timeoutMs ? timeoutSignal(sending.timeoutMs) : init.signal;
			return doFetch(input, { ...init, headers, ...(signal ? { signal } : {}) });
		};
		return isRead(init) ? askAgainIfDropped(ask) : ask();
	};
	const mayCarry = sameOrigin(input) && !new Headers(init.headers).has('authorization');
	const bearer = mayCarry ? (sending.bearer ?? currentBearer()) : undefined;
	const answer = await attempt(bearer);
	if (answer.status !== 401 || !bearer) return answer;
	// Another request's 401 renewed it meanwhile.
	const held = currentBearer();
	if (held && held !== bearer) return attempt(held);
	if (bearer === refusedAfterRenewal || !(await renewBearer())) return answer;
	const renewed = currentBearer();
	const again = await attempt(renewed);
	if (again.status === 401) refusedAfterRenewal = renewed;
	return again;
}

/** `fetch`, with the person's bearer and its renewal. */
export function authorizedFetch(input: string, init: RequestInit = {}): Promise<Response> {
	return send(input, init);
}

function detailFrom(body: unknown, fallback: string): string {
	if (body !== null && typeof body === 'object' && 'detail' in body) {
		const detail = (body as { detail: unknown }).detail;
		return typeof detail === 'string' ? detail : JSON.stringify(detail);
	}
	return fallback;
}

export interface UpstreamRequest {
	/** The browser's by default. */
	fetch?: typeof globalThis.fetch | undefined;
	/** The upstream's same-origin base (`/api/catalog`). */
	base: string;
	path: string;
	init?: RequestInit | undefined;
	/** An explicit bearer; omitted, the installed provider's is used. */
	bearer?: string | undefined;
	/** Each attempt's timeout; by default a read's is {@link FETCH_TIMEOUT_MS} and a write has none. */
	timeoutMs?: number | undefined;
	/** Names the upstream in a failure's detail ("catalog answered 503"). */
	upstream: string;
}

function isRead(init: RequestInit | undefined): boolean {
	const method = (init?.method ?? 'GET').toUpperCase();
	return method === 'GET' || method === 'HEAD';
}

/** One JSON call to an upstream. Never throws. */
export async function upstreamJSON(req: UpstreamRequest): Promise<ApiResult<unknown>> {
	const { base, path, init, upstream } = req;
	let res: Response;
	try {
		res = await send(
			`${base}${path}`,
			{
				...init,
				headers: {
					...(init?.body ? { 'content-type': 'application/json' } : {}),
					...init?.headers,
				},
			},
			{
				fetch: req.fetch,
				bearer: req.bearer,
				// A write is never cut off: one given up on may land anyway.
				timeoutMs: req.timeoutMs ?? (isRead(init) && !init?.signal ? FETCH_TIMEOUT_MS : undefined),
			},
		);
	} catch (err) {
		return unanswered(err);
	}
	if (!res.ok) {
		const body: unknown = await res.json().catch(() => null);
		const failure = refusal(res.status, body, `${upstream} answered ${res.status}`);
		const retryAfter = Number(res.headers.get('retry-after') ?? Number.NaN);
		if (Number.isInteger(retryAfter) && retryAfter >= 0) failure.retryAfterSeconds = retryAfter;
		return failure;
	}
	try {
		return { ok: true, data: await res.json() };
	} catch (err) {
		return {
			ok: false,
			status: 502,
			detail: `${upstream} answered 200 with a non-JSON body: ${String(err)}`,
		};
	}
}

/** Parse a successful payload; one that does not fit `schema` is a 502 failure. */
export function parsed<T>(
	result: ApiResult<unknown>,
	schema: v.GenericSchema<unknown, T>,
	upstream = 'upstream',
): ApiResult<T> {
	if (!result.ok) return result;
	try {
		return { ok: true, data: v.parse(schema, result.data) };
	} catch (err) {
		return { ok: false, status: 502, detail: `${upstream} contract drift: ${String(err)}` };
	}
}

/** An unchecked cast, for the types generated from a service's OpenAPI (`generated/*.ts`) alone. Any other
 *  shape is read as `unknown` and parsed. */
const declaredAs = <T>(body: unknown): T => body as T;

/** One JSON request to `<apiBase>/<path>`, cut off after {@link FETCH_TIMEOUT_MS}. */
export async function requestJSON<T = unknown>(
	apiBase: string,
	path: string,
	init?: RequestInit,
): Promise<ApiResult<T>> {
	try {
		const res = await send(`${apiBase}/${path}`, init ?? {}, { timeoutMs: FETCH_TIMEOUT_MS });
		const body: unknown = await res.json().catch(() => ({}));
		if (!res.ok) return refusal(res.status, body, `HTTP ${res.status}`);
		return { ok: true, data: declaredAs<T>(body) };
	} catch (err) {
		return unanswered(err);
	}
}

/** {@link requestJSON} for an answer that is bytes: an Arrow IPC file, a blob. */
export async function requestBinary(
	apiBase: string,
	path: string,
	init?: RequestInit,
): Promise<ApiResult<ArrayBuffer>> {
	try {
		const res = await send(`${apiBase}/${path}`, init ?? {}, { timeoutMs: FETCH_TIMEOUT_MS });
		if (!res.ok) {
			const body: unknown = await res.json().catch(() => ({}));
			return refusal(res.status, body, `HTTP ${res.status}`);
		}
		return { ok: true, data: await res.arrayBuffer() };
	} catch (err) {
		return unanswered(err);
	}
}

/** GET a file from the byte `from` on, up to and with the byte `to` where one is given, and answer the size of the whole.
 *  Each run of bytes is handed to `onbytes` as it comes, with that size. However long it takes, it is given up only once
 *  nothing has come for {@link FETCH_TIMEOUT_MS}. */
export async function requestPart(
	apiBase: string,
	path: string,
	{ from, to }: { from: number; to?: number | undefined },
	onbytes: (bytes: Uint8Array<ArrayBuffer>, size: number) => void,
	signal: AbortSignal,
): Promise<ApiResult<{ size: number }>> {
	const silence = new AbortController();
	const listen = () =>
		setTimeout(() => {
			silence.abort(new DOMException('nothing came', 'TimeoutError'));
		}, FETCH_TIMEOUT_MS);
	const stop = AbortSignal.any([signal, silence.signal]);
	let timer = listen();
	try {
		const res = await send(`${apiBase}/${path}`, {
			headers: { range: `bytes=${from}-${to ?? ''}` },
			signal: stop,
		});
		const whole = /\/(\d+)$/.exec(res.headers.get('content-range') ?? '')?.[1];
		const size = Number(whole ?? res.headers.get('content-length') ?? 0);
		// No range lies in an empty file.
		if (res.status === 416 && size === 0) return { ok: true, data: { size } };
		if (!res.ok) {
			const body: unknown = await res.json().catch(() => ({}));
			return refusal(res.status, body, `HTTP ${res.status}`);
		}
		const reader = res.body?.getReader();
		for (let run = await reader?.read(); run?.value; run = await reader?.read()) {
			stop.throwIfAborted();
			clearTimeout(timer);
			timer = listen();
			onbytes(run.value, size);
		}
		return { ok: true, data: { size } };
	} catch (err) {
		return unanswered(err);
	} finally {
		clearTimeout(timer);
	}
}

/** POST bytes (an Arrow body) and read a JSON answer, waiting up to {@link WRITE_TIMEOUT_MS}.
 *
 *  A failure with `status: 0` may still have been written. Send it again with the same `idempotencyKey`: the
 *  catalog answers a key it has seen with that attempt's response and does not write twice. */
export async function requestBytes(
	apiBase: string,
	path: string,
	body: BodyInit,
	options: { contentType?: string; idempotencyKey?: string } = {},
): Promise<ApiResult<unknown>> {
	const { contentType = 'application/vnd.apache.arrow.stream', idempotencyKey } = options;
	try {
		const res = await send(
			`${apiBase}/${path}`,
			{
				method: 'POST',
				headers: {
					'content-type': contentType,
					...(idempotencyKey ? { 'idempotency-key': idempotencyKey } : {}),
				},
				body,
			},
			{ timeoutMs: WRITE_TIMEOUT_MS },
		);
		const payload: unknown = await res.json().catch(() => ({}));
		if (!res.ok) return refusal(res.status, payload, `HTTP ${res.status}`);
		return { ok: true, data: payload };
	} catch (err) {
		return unanswered(err, `no answer came (${String(err)})`);
	}
}
