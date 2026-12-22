import * as v from 'valibot';

/** Parse an answer's JSON; throws when it does not fit `schema`. */
export function parse<S extends v.GenericSchema>(schema: S, data: unknown): v.InferOutput<S> {
	return v.parse(schema, data);
}
