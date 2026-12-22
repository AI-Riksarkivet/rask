// Ties a valibot schema to the model generated from the door's OpenAPI (`generated/*.ts`), at type-check
// time only. `mirrors<Model>()(schema)` fails the check when the schema outputs a field or a type the model
// does not declare, or refuses a value the model allows, absence included.
//
// A mirror may leave out fields it does not read. A field whose type the console decides itself is named in
// the second type argument, `mirrors<Model, 'field'>()`, beside a comment saying why. Naming a field that
// matches the model is an error too.
import type * as v from 'valibot';

type Present<T> = Exclude<T, null | undefined>;

/** The keys `T` names, its index signature left out. */
type Named<T> = keyof {
	[K in keyof T as string extends K ? never : number extends K ? never : K]: T[K];
};

/** Whether `K` may be absent from `T`. */
type IsOptional<T, K extends keyof T> = object extends Pick<T, K> ? true : false;

/** Bounds the walk into nested fields; a recursive model's schema is mirrored again at each level. */
type Depth = [never, 0, 1, 2, 3, 4];

type Join<P extends string, K extends string> = P extends '' ? K : `${P}.${K}`;

type Unmodelled<P extends string> = `${P} is not a field of the model`;
type Wide<P extends string> = `${P} parses to a type the model does not declare`;

/** Each path at or below `P` where the output `O` has a field the model `M` does not name, or a value it does
 *  not allow. */
type Outside<O, M, P extends string, D extends number = 5> = [D] extends [never]
	? never
	: unknown extends M
		? never
		: unknown extends O
			? Wide<P>
			:
					| (null extends O ? (null extends M ? never : Wide<P>) : never)
					| (undefined extends O ? (undefined extends M ? never : Wide<P>) : never)
					| PresentOutside<Present<O>, Present<M>, P, D>;

type PresentOutside<O, M, P extends string, D extends number> = [O] extends [never]
	? never
	: [M] extends [readonly (infer MI)[]]
		? [O] extends [readonly (infer OI)[]]
			? Outside<OI, MI, `${P}[]`, Depth[D]>
			: Wide<P>
		: [O] extends [readonly unknown[]]
			? Wide<P>
			: [M] extends [object]
				? [O] extends [object]
					? Fields<O, M, P, D>
					: Wide<P>
				: [O] extends [M]
					? never
					: Wide<P>;

/** {@link Outside} for each field of an object, and for the values of an open record. */
type Fields<O, M, P extends string, D extends number> =
	| {
			[K in Named<O> & string]: K extends keyof M
				? Outside<O[K], M[K], Join<P, K>, Depth[D]>
				: Unmodelled<Join<P, K>>;
	  }[Named<O> & string]
	| (string extends keyof O
			? string extends keyof M
				? Outside<O[string], M[string], Join<P, '*'>, Depth[D]>
				: Wide<P>
			: never);

/** {@link Fields} at the top level, where a field in `Own` need only be named by the model. */
type OutsideTop<O, M, Own> = {
	[K in Named<O> & string]: K extends keyof M
		? K extends Own
			? Extract<Outside<O[K], M[K], K>, Unmodelled<string>>
			: Outside<O[K], M[K], K>
		: Unmodelled<K>;
}[Named<O> & string];

type Shared<I, M> = Named<I> & keyof M & string;

/** Fields the schema requires and the model may leave out. */
type Demanded<I, M, Own> = {
	[K in Shared<I, M>]: K extends Own
		? never
		: IsOptional<I, K> extends true
			? never
			: IsOptional<M, K> extends true
				? K
				: never;
}[Shared<I, M>];

/** Fields where the model allows a value the schema refuses, absence aside. */
type Narrower<I, M, Own> = {
	[K in Shared<I, M>]: K extends Own | Demanded<I, M, Own>
		? never
		: [M[K]] extends [I[K]]
			? never
			: K;
}[Shared<I, M>];

/** Fields in `Own` that would pass without it. */
type Unneeded<I, O, M, Own> = {
	[K in Named<O> & keyof M & string]: K extends Own
		? [Outside<O[K], M[K], K> | Extract<Demanded<I, M, never> | Narrower<I, M, never>, K>] extends [
				never,
			]
			? K
			: never
		: never;
}[Named<O> & keyof M & string];

type Drift<I, O, M, Own> =
	| OutsideTop<O, M, Own>
	| `${Demanded<I, M, Own>} is required here and optional in the model`
	| `${Narrower<I, M, Own>} refuses a value the model allows`
	| `${Unneeded<I, O, M, Own>} is marked as the console's own but matches the model`;

/** Each drift as a property the schema lacks, so the type error at the call names it. */
type Verdict<I, O, M, Own> = { readonly [K in Drift<I, O, M, Own>]: true };

/** Declare `schema` a mirror of the generated model `M`; `Own` names the fields the console types itself. */
export function mirrors<M extends object, Own extends keyof M = never>() {
	return <S extends v.GenericSchema>(
		schema: S & Verdict<v.InferInput<S>, v.InferOutput<S>, M, Own>,
	): S => schema;
}
