/**
 * How a principal is named for a person: by the display name the catalog keeps
 * (`POST /management/v1/principals/names`), or, for a machine, by the ServiceAccount or client in its key.
 * A name authorizes nothing: every door takes the key.
 */
import type { ApiResult } from '#lib/api/client.ts';
import type { components } from '#lib/api/generated/catalog.ts';

/** The most keys the names door takes in one call. */
export const NAMES_PER_CALL = 100;

/** One principal as the names door answers it. A `null` name is one not known, or not yours to see. */
export type PrincipalName = components['schemas']['PrincipalName'];

export type NamesDoor = (keys: readonly string[]) => Promise<ApiResult<PrincipalName[]>>;

/**
 * Whether `value` is a principal key, `<idp id>~<subject>` (`dex~08a8…`,
 * `kubernetes~system:serviceaccount:<ns>:<name>`, `corp-client~etl`). A stored `user:<id>`, a userset
 * (`role:<id>#assignee`) and an object id are not.
 */
export function isPrincipalKey(value: string): boolean {
	return /^[^\s:#~]+~\S/.test(value);
}

/** The idp id the cluster's ServiceAccounts sign in under. */
const SERVICE_ACCOUNT_IDP = 'kubernetes';
/** Ends the idp id of a client signed in as itself (`<idp id>-client~<client id>`). */
const CLIENT_IDP_SUFFIX = '-client';
/** Opens a ServiceAccount's username, before `<ns>:<name>`. */
const ACCOUNT_PREFIX = 'system:serviceaccount:';

export type Machine =
	| { kind: 'service-account'; namespace: string; name: string }
	| { kind: 'client'; idp: string; client: string };

/** The machine a principal key names, or `null` for a person or anything that is not a key. */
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

export function machineName(machine: Machine): string {
	return machine.kind === 'service-account' ? machine.name : machine.client;
}

export function machineDescription(machine: Machine): string {
	return machine.kind === 'service-account'
		? `ServiceAccount ${machine.name} in namespace ${machine.namespace}`
		: `client ${machine.client} of ${machine.idp}`;
}

export type NameBatcher = {
	/** The name of `key`, or `null` when the door gave none. */
	request(key: string): Promise<PrincipalName | null>;
};

/**
 * A batcher over `door`: the keys asked within one turn of the event loop are sent together. Each key is
 * asked once and its answer kept for the batcher's life, the `null` of a failed call included.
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
			// Every key it carried is answered `null` below.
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
