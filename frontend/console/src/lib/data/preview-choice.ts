// What the Preview tab reads: a version, on a branch or on main, and some of the columns. The page's address holds it, as
// `?version=`, `?branch=` and one `?column=` for each column; the first two are the Versions tab's own.

export type PreviewChoice = {
	/** Absent for the latest. */
	version?: number;
	/** Absent for main. */
	branch?: string;
	/** Absent for every column. */
	columns?: string[];
};

export function choiceIn(params: Pick<URLSearchParams, 'get' | 'getAll'>): PreviewChoice {
	const version = params.get('version');
	const branch = params.get('branch');
	const columns = params.getAll('column');
	const read = version !== null && /^\d+$/.test(version);
	return {
		...(read ? { version: Number(version) } : {}),
		...(read && branch ? { branch } : {}),
		...(columns.length > 0 ? { columns } : {}),
	};
}

/** The picker's value for a version: `3`, or `3@exp` on a branch; empty for the latest. */
const valueOf = (version: number, branch?: string | null): string =>
	`${version}${branch ? `@${branch}` : ''}`;

export const pickedValue = ({ version, branch }: PreviewChoice): string =>
	version === undefined ? '' : valueOf(version, branch);

/** The version and branch a picker's value names. */
export function versionPicked(value: string): Pick<PreviewChoice, 'version' | 'branch'> {
	const at = value.indexOf('@');
	if (value === '') return {};
	return at < 0
		? { version: Number(value) }
		: { version: Number(value.slice(0, at)), branch: value.slice(at + 1) };
}

type Tag = [name: string, target: { version?: number; branch?: string | null }];

/** The versions to pick from: main's as the log lists them, then those only a tag or the address names. A version
 *  that tags point at is offered once, with their names. */
export function versionOptions(
	logged: readonly number[],
	tags: readonly Tag[],
	chosen: PreviewChoice,
): { value: string; label: string }[] {
	const named = new Map<string, { label: string; tags: string[] }>();
	const offer = (version: number, branch?: string | null) => {
		const value = valueOf(version, branch);
		const held = named.get(value) ?? {
			label: `v${version}${branch ? ` @ ${branch}` : ''}`,
			tags: [],
		};
		named.set(value, held);
		return held;
	};
	for (const version of logged) offer(version);
	for (const [name, { version, branch }] of tags)
		if (version !== undefined) offer(version, branch).tags.push(name);
	if (chosen.version !== undefined) offer(chosen.version, chosen.branch);
	return [
		{ value: '', label: 'Latest' },
		...[...named].map(([value, { label, tags: names }]) => ({
			value,
			label: names.length > 0 ? `${label} · ${names.join(', ')}` : label,
		})),
	];
}
