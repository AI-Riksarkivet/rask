/** The catalog's answer for the statistics of a table with one fragment. */
export const tableStats = (rows: number, bytes: number, indices = 0) => ({
	num_rows: rows,
	total_bytes: bytes,
	num_indices: indices,
	fragment_stats: {
		num_fragments: 1,
		num_small_fragments: 1,
		lengths: { min: rows, max: rows, mean: rows, p25: rows, p50: rows, p75: rows, p99: rows },
	},
});
