import { DataType, DateUnit, TimeUnit, type Field } from 'apache-arrow';
import type { SchemaField } from '../table-detail/type-name.ts';

const UNITS: Readonly<Record<TimeUnit, string>> = {
	[TimeUnit.SECOND]: 's',
	[TimeUnit.MILLISECOND]: 'ms',
	[TimeUnit.MICROSECOND]: 'us',
	[TimeUnit.NANOSECOND]: 'ns',
};

const FLOATS = ['float16', 'float32', 'float64'] as const;

function described(type: DataType): Record<string, unknown> {
	const holds = (fields: readonly Field[]) => ({ fields: fields.map(describedField) });
	if (DataType.isDictionary(type)) return described(type.dictionary as DataType);
	if (DataType.isInt(type)) return { type: `${type.isSigned ? '' : 'u'}int${type.bitWidth}` };
	if (DataType.isFloat(type)) return { type: FLOATS[type.precision] };
	if (DataType.isDecimal(type))
		return { type: `decimal${type.bitWidth}`, length: type.precision * 1000 + type.scale };
	if (DataType.isBool(type)) return { type: 'bool' };
	if (DataType.isDate(type)) return { type: type.unit === DateUnit.DAY ? 'date32' : 'date64' };
	if (DataType.isTime(type)) return { type: `time${type.bitWidth}` };
	if (DataType.isTimestamp(type))
		return { type: `timestamp:${UNITS[type.unit]}:${type.timezone || '-'}` };
	if (DataType.isDuration(type)) return { type: `duration:${UNITS[type.unit]}` };
	if (DataType.isUtf8(type) || DataType.isUtf8View(type)) return { type: 'utf8' };
	if (DataType.isLargeUtf8(type)) return { type: 'large_utf8' };
	if (DataType.isBinary(type) || DataType.isBinaryView(type)) return { type: 'binary' };
	if (DataType.isLargeBinary(type)) return { type: 'large_binary' };
	if (DataType.isFixedSizeBinary(type))
		return { type: 'fixed_size_binary', length: type.byteWidth };
	if (DataType.isFixedSizeList(type))
		return { type: 'fixed_size_list', length: type.listSize, ...holds(type.children) };
	if (DataType.isList(type)) return { type: 'list', ...holds(type.children) };
	if (DataType.isLargeList(type)) return { type: 'large_list', ...holds(type.children) };
	if (DataType.isStruct(type)) return { type: 'struct', ...holds(type.children) };
	if (DataType.isMap(type)) return { type: 'map', ...holds(type.children) };
	return { type: String(type).toLowerCase() };
}

/** A field of an Arrow answer in the words the catalog describes a table's columns with. */
export function describedField(field: Field): SchemaField {
	return {
		name: field.name,
		nullable: field.nullable,
		metadata: Object.fromEntries(field.metadata),
		type: described(field.type),
	};
}
