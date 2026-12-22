/** The names of the principals on a page. Each key is asked once, and one without a name is shown as the key. */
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

// The catalog answers in the order asked, with `null` for a name that is unknown or not the reader's to see. With
// `complete: false` a `null` may also hide a name that the reader could see.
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
/** `null` for a key without a name; absent until the answer is there. */
const answered = new SvelteMap<string, PrincipalName | null>();
const asked = new Set<string>();

function ask(key: string): void {
	if (asked.has(key)) return;
	asked.add(key);
	void batcher.request(key).then((name) => answered.set(key, name));
}

export type PrincipalLabel = { text: string; title: string | null };

/** A principal's name, or the key itself until a name is known and when there is none. Reactive. It may be called while
 *  rendering, because nothing reactive is written before the answer. */
export function principalLabel(key: string): PrincipalLabel {
	const machine = machineOf(key);
	if (machine !== null) return { text: machineName(machine), title: machineDescription(machine) };
	if (!isPrincipalKey(key)) return { text: key, title: null };
	ask(key);
	const name = answered.get(key);
	if (!name?.display_name) return { text: key, title: null };
	return { text: name.display_name, title: name.email ? `${name.email} · ${key}` : key };
}

/** A principal's name if it is already known, else the key. It asks for nothing. */
export function principalWords(key: string): string {
	const machine = machineOf(key);
	if (machine !== null) return machineName(machine);
	return answered.get(key)?.display_name || key;
}
