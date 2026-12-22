// Writes a checked verdict as a test for `model.fga.yaml`, in that file's own layout.

export type Assertion = {
	user: string;
	object: string;
	relation: string;
	allowed: boolean;
};

/** A stored tuple the verdict rests on. */
export type TupleFact = {
	user: string;
	relation: string;
	object: string;
};

/** A YAML double-quoted scalar. */
const scalar = (value: string): string => `"${value.replace(/\\/g, '\\\\').replace(/"/g, '\\"')}"`;

/** Render verdicts as a `tests:` block, with one `check` entry for each subject and object. */
export function toFgaYaml(
	name: string,
	assertions: readonly Assertion[],
	/** The stored tuples the verdict rests on. `fga model test` reads no server, only the tuples in the
	 *  YAML, so a subject from the live store fails its test without them. */
	tuples: readonly TupleFact[] = [],
): string {
	if (assertions.length === 0) return '';
	const grouped = new Map<string, { user: string; object: string; rels: Map<string, boolean> }>();
	for (const a of assertions) {
		const key = `${a.user} ${a.object}`;
		const entry = grouped.get(key) ?? { user: a.user, object: a.object, rels: new Map() };
		entry.rels.set(a.relation, a.allowed);
		grouped.set(key, entry);
	}

	const lines = ['tests:', `  - name: ${name}`];
	if (tuples.length > 0) {
		lines.push('    tuples:');
		for (const t of tuples) {
			lines.push(`      - user: ${scalar(t.user)}`);
			lines.push(`        relation: ${t.relation}`);
			lines.push(`        object: ${scalar(t.object)}`);
		}
	}
	lines.push('    check:');
	for (const { user, object, rels } of grouped.values()) {
		const map = [...rels].map(([r, ok]) => `${r}: ${ok}`).join(', ');
		lines.push(`      - user: ${scalar(user)}`);
		lines.push(`        object: ${scalar(object)}`);
		lines.push(`        assertions: { ${map} }`);
	}
	return `${lines.join('\n')}\n`;
}

export function assertionName(a: Assertion): string {
	return `${a.user} ${a.allowed ? 'holds' : 'does NOT hold'} ${a.relation} on ${a.object}`;
}
