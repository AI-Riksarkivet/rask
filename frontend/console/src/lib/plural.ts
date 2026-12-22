/** `n` and its noun: `1 grant`, `2 grants`. A noun that does not just add an s gives its plural. */
export const plural = (n: number, one: string, many = `${one}s`): string =>
	`${n} ${n === 1 ? one : many}`;
