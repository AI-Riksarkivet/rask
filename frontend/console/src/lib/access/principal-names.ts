/**
 * How a principal is named for a person: a display name the catalog keeps from the principal's own
 * verified token (`POST /management/v1/principals/names`), or, for a machine, the ServiceAccount or
 * client its key already spells. A name is for reading only and authorizes nothing: every door still
 * takes the key, which is what a copy control writes.
 *
 * This module holds the parts with no Svelte in them, so they are tested alone: what a key is, what a
 * machine's key names, and the batcher that turns the keys a page asks for into as few calls as the
 * door allows. The page-wide cache that renders from it is `#lib/remote/principal-names.svelte.ts`.
 */
import type { ApiResult } from '#lib/api/client.ts';
import type { components } from '#lib/api/generated/catalog.ts';

/** The most keys the names door takes in one call. */
export const NAMES_PER_CALL = 100;

/** One principal as the names door answers it. `null` is "not yours to see, or not known" alike. */
export type PrincipalName = components['schemas']['PrincipalName'];

/** The names door: the keys asked, answered in the order asked. */
export type NamesDoor = (keys: readonly string[]) => Promise<ApiResult<PrincipalName[]>>;

/**
 * Whether `value` is a principal key, `<idp id>~<subject>` (`dex~08a8…`,
 * `kubernetes~system:serviceaccount:<ns>:<name>`, `corp-client~etl`): an idp id holding no `:`, `#` or
 * space, then `~` and a subject. A stored `user:<id>`, a userset (`role:<id>#assignee`) and an object
 * id are not keys, and nothing is looked up for them.
 */
export function isPrincipalKey(value: string): boolean {
	return /^[^\s:#~]+~\S/.test(value);
}

/** The idp id the cluster's ServiceAccounts sign in under. */
const SERVICE_ACCOUNT_IDP = 'kubernetes';
/** The suffix of the idp id a client signed in for itself carries (`<idp id>-client~<client id>`). */
const CLIENT_IDP_SUFFIX = '-client';
/** The username the Kubernetes API server gives a ServiceAccount, before `<ns>:<name>`. */
const ACCOUNT_PREFIX = 'system:serviceaccount:';

/** What a machine's key names, read off the key itself with no lookup. */
export type Machine =
	| { kind: 'service-account'; namespace: string; name: string }
	| { kind: 'client'; idp: string; client: string };

/** The machine a principal key names, or `null` for a person (or anything that is not a key). */
export function machineOf(key: string): Machine | null {
	if (!isPrincipalKey(key)) return null;
	const at = key.indexOf('~');
	const idp = key.slice(0, at);
	const subject = key.slice(at + 1);
	if (idp === SERVICE_ACCOUNT_IDP) {
		if (!subject.startsWith(ACCOUNT_PREFIX)) return null;
		const [namespace, name, ...rest] = subject.slice(ACCOUNT_PREFIX.length).split(':');
		if (!namespace || !name || rest.length > 0) return null;
		return { kind: 'service-account', namespace, name };
	}
	if (idp.endsWith(CLIENT_IDP_SUFFIX) && idp.length > CLIENT_IDP_SUFFIX.length) {
		return { kind: 'client', idp: idp.slice(0, -CLIENT_IDP_SUFFIX.length), client: subject };
	}
	return null;
}

/** A machine's name for a person: its ServiceAccount's or its client's. */
export function machineName(machine: Machine): string {
	return machine.kind === 'service-account' ? machine.name : machine.client;
}

/** What a machine is, in words, for the name's title: where the name comes from. */
export function machineDescription(machine: Machine): string {
	return machine.kind === 'service-account'
		? `ServiceAccount ${machine.name} in namespace ${machine.namespace}`
		: `client ${machine.client} of ${machine.idp}`;
}

/** Asks for names on behalf of a page. */
export type NameBatcher = {
	/** The name of `key`, or `null` when the door answers none (or answers nothing). Asked once: a
	 *  second ask of the same key, in the same turn or later, is answered from the first. */
	request(key: string): Promise<PrincipalName | null>;
};

/**
 * A batcher over `door`: every key asked within one turn of the event loop is sent together, each key
 * once, at most {@link NAMES_PER_CALL} a call, and each answer is kept for the batcher's life. A call
 * that fails answers `null` for every key it carried, so a page shows those keys as they are.
 */
export function createNameBatcher(door: NamesDoor): NameBatcher {
	const answers = new Map<string, Promise<PrincipalName | null>>();
	let queued: { key: string; settle: (name: PrincipalName | null) => void }[] = [];

	async function send(batch: typeof queued): Promise<void> {
		let named = new Map<string, PrincipalName>();
		try {
			const result = await door(batch.map((q) => q.key));
			if (result.ok) named = new Map(result.data.map((n) => [n.key, n]));
		} catch {
			// A door that throws answers nothing: every key it carried shows as itself.
		}
		for (const { key, settle } of batch) settle(named.get(key) ?? null);
	}

	function flush(): void {
		const all = queued;
		queued = [];
		for (let i = 0; i < all.length; i += NAMES_PER_CALL) {
			void send(all.slice(i, i + NAMES_PER_CALL));
		}
	}

	return {
		request(key) {
			const held = answers.get(key);
			if (held) return held;
			const answer = new Promise<PrincipalName | null>((settle) => {
				if (queued.length === 0) setTimeout(flush, 0);
				queued.push({ key, settle });
			});
			answers.set(key, answer);
			return answer;
		},
	};
}
