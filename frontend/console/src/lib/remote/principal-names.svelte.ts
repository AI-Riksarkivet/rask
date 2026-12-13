/**
 * The names of the principals a page shows, for the page's life: every key a rendered principal asks
 * for is batched by `createNameBatcher` (`#lib/access/principal-names.ts`) into calls of the catalog's
 * names door, each key asked once, and the answer is held here so every holder of the key renders it.
 * The door answers only what the caller may see; a key it does not name shows as itself.
 */
import * as v from 'valibot';
import { SvelteMap } from 'svelte/reactivity';
import type { ApiResult } from '#lib/api/client.ts';
import type { components } from '#lib/api/generated/catalog.ts';
import { mirrors } from '#lib/api/mirrors.ts';
import { catalogJSON, parsed } from '#lib/doors.ts';
import {
	createNameBatcher,
	isPrincipalKey,
	machineDescription,
	machineName,
	machineOf,
	type PrincipalName,
} from '#lib/access/principal-names.ts';

type Wire = components['schemas'];

// `POST /management/v1/principals/names` answers each key in the order asked, `null` where the name is not
// the caller's to see or not known. `complete: false` says the catalog judged only part of the caller's
// projects, so a null there may hide a name the caller could see; such a key is shown as its key, which
// is always true, rather than asked again.
const NamesSchema = mirrors<Wire['PrincipalNames']>()(
	v.object({
		names: v.array(
			v.object({
				key: v.string(),
				display_name: v.nullable(v.string()),
				email: v.nullable(v.string()),
			}),
		),
		complete: v.boolean(),
	}),
);

async function namesDoor(keys: readonly string[]): Promise<ApiResult<PrincipalName[]>> {
	const result = parsed(
		await catalogJSON('/management/v1/principals/names', {
			method: 'POST',
			body: JSON.stringify({ keys: [...keys] } satisfies Wire['PrincipalNamesRequest']),
		}),
		NamesSchema,
	);
	return result.ok ? { ok: true, data: result.data.names } : result;
}

const batcher = createNameBatcher(namesDoor);
/** Each key's answer once it landed: its name, or `null` for none. Absent while it is asked. */
const answered = new SvelteMap<string, PrincipalName | null>();
/** The keys asked in this page's life, so each is asked once. Plain: asking renders nothing. */
const asked = new Set<string>();

function ask(key: string): void {
	if (asked.has(key)) return;
	asked.add(key);
	void batcher.request(key).then((name) => answered.set(key, name));
}

/** How a principal is shown: the text a person reads, and what the title says beside it. */
export type PrincipalLabel = { text: string; title: string | null };

/**
 * The label of a principal key: a machine's ServiceAccount or client name, read off the key; a
 * person's display name once the names door answered one; the key itself otherwise (any value that is
 * no key, a userset or an object id, is shown as it is). Reactive: a holder re-renders when the name
 * lands. Asking starts no write a render could see: the answer is set when the call returns.
 */
export function principalLabel(key: string): PrincipalLabel {
	const machine = machineOf(key);
	if (machine !== null) return { text: machineName(machine), title: machineDescription(machine) };
	if (!isPrincipalKey(key)) return { text: key, title: null };
	ask(key);
	const name = answered.get(key);
	if (!name?.display_name) return { text: key, title: null };
	return { text: name.display_name, title: name.email ? `${name.email} · ${key}` : key };
}

/** A principal's name as words for the activity log: its name when one is known, else its key. Not
 *  reactive: the log keeps the words it was given, and the entry carries the key beside them. */
export function principalWords(key: string): string {
	const machine = machineOf(key);
	if (machine !== null) return machineName(machine);
	return answered.get(key)?.display_name || key;
}
