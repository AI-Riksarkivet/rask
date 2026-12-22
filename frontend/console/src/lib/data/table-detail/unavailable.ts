/** Lance's directory namespace, which the catalog runs on, does not implement `alter_table_backfill_columns`, so the
 *  catalog answers it 501 for every table. An update of the column does the same job; `add_columns` cannot, because it
 *  only makes new columns. */
export const BACKFILL_UNAVAILABLE =
	'The catalog cannot backfill a column, on any table. “Update or delete rows” in the table’s Settings does the same job: it sets the column to a SQL expression, for every row or for those a filter matches.';
