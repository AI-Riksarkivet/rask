/** What a file is, by its first bytes. */
export type FileKind = {
	/** What a browser can do with it; `null` for a file that can only be saved. */
	shows: 'picture' | 'sound' | 'film' | null;
	/** `PNG picture` */
	name: string;
	/** The type its bytes are handed to the browser with. */
	mime: string;
	/** Without its dot; empty where the kind is not known. */
	extension: string;
};

/** Handed over with no type of its own: an SVG or an HTML document opened from the console's address would run there as the
 *  console. */
const UNKNOWN: FileKind = {
	shows: null,
	name: 'File',
	mime: 'application/octet-stream',
	extension: '',
};

type Test = (bytes: Uint8Array) => boolean;

/** Whether `text`, one byte to a character, stands `offset` bytes into the file. */
const at =
	(offset: number, text: string): Test =>
	(bytes) =>
		Array.from(text).every((char, i) => bytes[offset + i] === char.charCodeAt(0));
const all =
	(...tests: Test[]): Test =>
	(bytes) =>
		tests.every((test) => test(bytes));
const any =
	(...tests: Test[]): Test =>
	(bytes) =>
		tests.some((test) => test(bytes));

/** The family of files that MP4 began, told apart by the brand after `ftyp`. */
const branded = (...brands: string[]): Test =>
	all(at(4, 'ftyp'), any(...brands.map((brand) => at(8, brand))));

const picture = (name: string, mime: string, extension: string, test: Test) =>
	[{ shows: 'picture', name: `${name} picture`, mime, extension }, test] as const;
const sound = (name: string, mime: string, extension: string, test: Test) =>
	[{ shows: 'sound', name: `${name} sound`, mime, extension }, test] as const;
const film = (name: string, mime: string, extension: string, test: Test) =>
	[{ shows: 'film', name: `${name} film`, mime, extension }, test] as const;
/** One no browser shows, but which is worth its name. */
const other = (name: string, extension: string, test: Test) =>
	[{ ...UNKNOWN, name, extension }, test] as const;

/** An MP3 without a tag begins with a frame: eleven bits set, then "layer III". */
const mp3Frame: Test = ([first = 0, second = 0]) => first === 0xff && (second & 0xe6) === 0xe2;

/** Matroska's own files begin as WebM's do, and only the latter play. */
const webm: Test = (bytes) =>
	at(0, '\x1a\x45\xdf\xa3')(bytes) &&
	String.fromCharCode(...bytes.subarray(0, 64)).includes('webm');

const KINDS: readonly (readonly [FileKind, Test])[] = [
	picture('PNG', 'image/png', 'png', at(0, '\x89PNG\r\n\x1a\n')),
	picture('JPEG', 'image/jpeg', 'jpg', at(0, '\xff\xd8\xff')),
	picture('GIF', 'image/gif', 'gif', any(at(0, 'GIF87a'), at(0, 'GIF89a'))),
	picture('WebP', 'image/webp', 'webp', all(at(0, 'RIFF'), at(8, 'WEBP'))),
	picture('AVIF', 'image/avif', 'avif', branded('avif', 'avis')),
	picture('BMP', 'image/bmp', 'bmp', all(at(0, 'BM'), at(6, '\0\0\0\0'))),
	other('HEIC picture', 'heic', branded('heic', 'heix', 'mif1', 'msf1')),
	other('TIFF picture', 'tif', any(at(0, 'II*\0'), at(0, 'MM\0*'))),
	other('PDF document', 'pdf', at(0, '%PDF-')),
	sound('M4A', 'audio/mp4', 'm4a', branded('M4A ', 'M4B ')),
	sound('MP3', 'audio/mpeg', 'mp3', any(at(0, 'ID3'), mp3Frame)),
	sound('WAV', 'audio/wav', 'wav', all(at(0, 'RIFF'), at(8, 'WAVE'))),
	sound('FLAC', 'audio/flac', 'flac', at(0, 'fLaC')),
	sound('Ogg', 'audio/ogg', 'ogg', at(0, 'OggS')),
	film('MP4', 'video/mp4', 'mp4', at(4, 'ftyp')),
	film('WebM', 'video/webm', 'webm', webm),
];

/** What a file is. Its column's name and the type a neighbouring column claims are not looked at: anybody who may write the
 *  table writes those. */
export const kindOf = (start: Uint8Array): FileKind =>
	KINDS.find(([, test]) => test(start))?.[0] ?? UNKNOWN;
