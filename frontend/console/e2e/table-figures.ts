/** The catalog's answer for the statistics of a table with one fragment. */
export const tableStats = (rows: number, indices = 0) => ({
	num_rows: rows,
	total_bytes: 0,
	num_indices: indices,
	fragment_stats: {
		num_fragments: 1,
		num_small_fragments: 1,
		lengths: { min: rows, max: rows, mean: rows, p25: rows, p50: rows, p75: rows, p99: rows },
	},
});

/** Its answer for what a table takes, `inFiles` of it in blob files. */
export const tableSize = (bytes: number, { inFiles = 0, complete = true } = {}) => ({
	version: 1,
	bytes,
	blob_bytes: inFiles,
	complete,
});
