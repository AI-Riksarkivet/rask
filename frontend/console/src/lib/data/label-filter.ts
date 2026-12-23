import type { Filter } from '#lib/list/filters.ts';

/** The filter by label, over the names in use. */
export const labelFilter = (names: readonly string[]): Filter => ({
	name: 'label',
	label: 'Label',
	options: names.map((name) => ({ value: name, label: name })),
});

/** `the label pii`, or `the label pii or owner`. */
export const labelsInWords = (labels: readonly string[]): string =>
	`the label ${labels.join(' or ')}`;
