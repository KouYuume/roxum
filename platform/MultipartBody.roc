import Http
import MediaSyntax

## multipart/form-data, as pure functions over bytes: an
## incremental parser that takes a body in parts cut anywhere, and a reader of a
## whole body into a record. `Multipart` and `Extract.Multipart` connect these to
## requests. A field's `filename` is what the client wrote: never use it as a path.
MultipartBody :: [].{
	## Limits on one body. Equality is allowed. Each field's header size
	## includes line breaks between headers and excludes the final CRLFCRLF.
	Limits := {
		max_fields : U64 ?? 128,
		max_header_bytes : U64 ?? 8192,
		max_field_bytes : U64 ?? 18_446_744_073_709_551_615,
	}

	## The headers of one field.
	FieldHead := {
		name : Str,
		filename : Try(Str, [NoFilename]),
		content_type : Try(Str, [NoContentType]),
	}.{
		is_eq : _
	}

	## An uploaded field, read whole.
	Upload := {
		filename : Try(Str, [NoFilename]),
		content_type : Try(Str, [NoContentType]),
		bytes : List(U8),
	}.{
		is_eq : _

		parser_for : MultipartEncoding -> (MultipartState -> Try({ value : MultipartBody.Upload, rest : MultipartState }, [Invalid, TooLarge, BadValue, MissingRequiredField(Str)]))
		parser_for = |_encoding| |state|
			match state.values {
				[first, .. as rest] => Ok({
					value: MultipartBody.Upload.{ filename: first.head.filename, content_type: first.head.content_type, bytes: first.bytes },
					rest: MultipartState.{ groups: state.groups, values: rest },
				})
				[] => Err(BadValue)
			}
	}

	## A type that can be read from a body: a record whose fields are `Str`, a
	## number, `Bool`, `Upload`, a `List` of those for a name that repeats, or a
	## `Try(_, [Missing])` for a name that may be left out.
	a.Parseable(errs) :
		where [
			a.parser_for : MultipartEncoding -> (MultipartState -> Try({ value : a, rest : MultipartState }, errs)),
		]

	## What the parser has seen so far of a body.
	Parser := {
		delimiter : List(U8),
		buffer : List(U8),
		phase : [Preamble, AfterDelimiter, Headers, Body, Closing, Epilogue],
		fields : U64,
		field_bytes : U64,
		limits : MultipartBody.Limits,
	}

	## The boundary of a `multipart/form-data` Content-Type value.
	boundary : List(U8) -> Try(List(U8), [NotMultipart])
	boundary = |value| {
		text = Str.from_utf8_lossy(value)
		pieces = Str.split_on(text, ";")
		media = MediaSyntax.trim_ows((List.first(pieces) ?? "").to_utf8())
		if !media.caseless_ascii_equals("multipart/form-data") {
			return Err(NotMultipart)
		}
		found = match parameters(value) {
			Ok(params) => params
			Err(Invalid) => return Err(NotMultipart)
		}
		for (name, parameter) in found {
			if name == "boundary" and !List.is_empty(parameter) and List.len(parameter) <= 70 {
				return Ok(parameter)
			}
		}
		Err(NotMultipart)
	}

	## Returns the boundary bytes from exactly one `multipart/form-data` Content-Type.
	## Field names match regardless of ASCII case. Returns `Err(NotMultipart)` if
	## Content-Type is missing or repeated (even with identical values), or if
	## `MultipartBody.boundary` rejects the single value.
	request_boundary : List(Http.RequestHeader) -> Try(List(U8), [NotMultipart])
	request_boundary = |headers|
		match MediaSyntax.single_content_type(headers) {
			One(value) => MultipartBody.boundary(value)
			MissingOrRepeated => Err(NotMultipart)
		}

	new : List(U8), MultipartBody.Limits -> MultipartBody.Parser
	new = |boundary_bytes, limits| MultipartBody.Parser.{
		delimiter: List.concat("\r\n--".to_utf8(), boundary_bytes),
		# The first delimiter has no line before it.
		buffer: "\r\n".to_utf8(),
		phase: Preamble,
		fields: 0,
		field_bytes: 0,
		limits,
	}

	## Takes the next part of the body, cut anywhere, and returns what it
	## completed, in order: the head of a field, then the field's bytes in parts.
	feed : MultipartBody.Parser, List(U8) -> Try({ parser : MultipartBody.Parser, events : List([Field(MultipartBody.FieldHead), Data(List(U8))]) }, [Invalid, TooLarge])
	feed = |parser, bytes| advance({ ..parser, buffer: List.concat(parser.buffer, bytes) }, [])

	## Checks that the body ended at its closing delimiter.
	finish : MultipartBody.Parser -> Try({}, [Invalid, TooLarge])
	finish = |parser|
		match parser.phase {
			Closing => if List.is_empty(parser.buffer) {
				Ok({})
			} else {
				Err(Invalid)
			}
			Epilogue => Ok({})
			Preamble | AfterDelimiter | Headers | Body => Err(Invalid)
		}

	## The fields of a whole body, in order.
	parts : List(U8), List(U8), MultipartBody.Limits -> Try(List({ head : MultipartBody.FieldHead, bytes : List(U8) }), [Invalid, TooLarge])
	parts = |body, boundary_bytes, limits| {
		fed = MultipartBody.feed(MultipartBody.new(boundary_bytes, limits), body)?
		MultipartBody.finish(fed.parser)?
		# The current field is kept apart from the finished ones. Replacing the last of
		# the list reads freed memory with the pinned compiler speed backend.
		var $parts = []
		var $current = Err(NoField)
		for event in fed.events {
			match event {
				Field(head) => {
					match $current {
						Ok(field) => { $parts = List.append($parts, field) }
						Err(NoField) => {}
					}
					$current = Ok({ head, bytes: [] })
				}
				Data(bytes) => {
					$current = match $current {
						Ok(field) => Ok({ head: field.head, bytes: List.concat(field.bytes, bytes) })
						Err(NoField) => Err(NoField)
					}
				}
			}
		}
		match $current {
			Ok(field) => Ok(List.append($parts, field))
			Err(NoField) => Ok($parts)
		}
	}

	## Reads a whole body into `a`, chosen by the caller's type.
	parse : List(U8), List(U8), MultipartBody.Limits -> Try(a, [Invalid, TooLarge, BadValue, ..errs])
		where [a.Parseable([Invalid, TooLarge, BadValue, ..errs])]
	parse = |body, boundary_bytes, limits| {
		fields = match MultipartBody.parts(body, boundary_bytes, limits) {
			Ok(found) => found
			Err(Invalid) => return Err(Invalid)
			Err(TooLarge) => return Err(TooLarge)
		}
		Shape : a
		parse_shape = Shape.parser_for(MultipartEncoding.Standard)
		parsed = parse_shape(MultipartState.{ groups: grouped(fields), values: [] })?
		Ok(parsed.value)
	}
}

MultipartState :: { groups : List({ name : Str, values : List({ head : MultipartBody.FieldHead, bytes : List(U8) }) }), values : List({ head : MultipartBody.FieldHead, bytes : List(U8) }) }

## The format derived parsers read fields through.
MultipartEncoding :: [Standard].{
	rename_field : MultipartEncoding, Str -> Str
	rename_field = |_, name| name

	parse_str : MultipartEncoding, MultipartState -> Try({ value : Str, rest : MultipartState }, [Invalid, TooLarge, BadValue, MissingRequiredField(Str)])
	parse_str = |_, state|
		match state.values {
			[first, .. as rest] =>
				match Str.from_utf8(first.bytes) {
					Ok(value) => Ok({ value, rest: MultipartState.{ groups: state.groups, values: rest } })
					Err(_) => Err(BadValue)
				}
			[] => Err(BadValue)
		}

	parse_bool : MultipartEncoding, MultipartState -> Try({ value : Bool, rest : MultipartState }, [Invalid, TooLarge, BadValue, MissingRequiredField(Str)])
	parse_bool = |encoding, state| {
		taken = MultipartEncoding.parse_str(encoding, state)?
		match taken.value {
			"true" => Ok({ value: Bool.True, rest: taken.rest })
			"false" => Ok({ value: Bool.False, rest: taken.rest })
			_ => Err(BadValue)
		}
	}

	parse_u8 : MultipartEncoding, MultipartState -> Try({ value : U8, rest : MultipartState }, [Invalid, TooLarge, BadValue, MissingRequiredField(Str)])
	parse_u8 = |encoding, state| {
		taken = MultipartEncoding.parse_str(encoding, state)?
		match U8.from_str(taken.value) {
			Ok(value) => Ok({ value, rest: taken.rest })
			Err(_) => Err(BadValue)
		}
	}

	parse_u16 : MultipartEncoding, MultipartState -> Try({ value : U16, rest : MultipartState }, [Invalid, TooLarge, BadValue, MissingRequiredField(Str)])
	parse_u16 = |encoding, state| {
		taken = MultipartEncoding.parse_str(encoding, state)?
		match U16.from_str(taken.value) {
			Ok(value) => Ok({ value, rest: taken.rest })
			Err(_) => Err(BadValue)
		}
	}

	parse_u32 : MultipartEncoding, MultipartState -> Try({ value : U32, rest : MultipartState }, [Invalid, TooLarge, BadValue, MissingRequiredField(Str)])
	parse_u32 = |encoding, state| {
		taken = MultipartEncoding.parse_str(encoding, state)?
		match U32.from_str(taken.value) {
			Ok(value) => Ok({ value, rest: taken.rest })
			Err(_) => Err(BadValue)
		}
	}

	parse_u64 : MultipartEncoding, MultipartState -> Try({ value : U64, rest : MultipartState }, [Invalid, TooLarge, BadValue, MissingRequiredField(Str)])
	parse_u64 = |encoding, state| {
		taken = MultipartEncoding.parse_str(encoding, state)?
		match U64.from_str(taken.value) {
			Ok(value) => Ok({ value, rest: taken.rest })
			Err(_) => Err(BadValue)
		}
	}

	parse_i8 : MultipartEncoding, MultipartState -> Try({ value : I8, rest : MultipartState }, [Invalid, TooLarge, BadValue, MissingRequiredField(Str)])
	parse_i8 = |encoding, state| {
		taken = MultipartEncoding.parse_str(encoding, state)?
		match I8.from_str(taken.value) {
			Ok(value) => Ok({ value, rest: taken.rest })
			Err(_) => Err(BadValue)
		}
	}

	parse_i16 : MultipartEncoding, MultipartState -> Try({ value : I16, rest : MultipartState }, [Invalid, TooLarge, BadValue, MissingRequiredField(Str)])
	parse_i16 = |encoding, state| {
		taken = MultipartEncoding.parse_str(encoding, state)?
		match I16.from_str(taken.value) {
			Ok(value) => Ok({ value, rest: taken.rest })
			Err(_) => Err(BadValue)
		}
	}

	parse_i32 : MultipartEncoding, MultipartState -> Try({ value : I32, rest : MultipartState }, [Invalid, TooLarge, BadValue, MissingRequiredField(Str)])
	parse_i32 = |encoding, state| {
		taken = MultipartEncoding.parse_str(encoding, state)?
		match I32.from_str(taken.value) {
			Ok(value) => Ok({ value, rest: taken.rest })
			Err(_) => Err(BadValue)
		}
	}

	parse_i64 : MultipartEncoding, MultipartState -> Try({ value : I64, rest : MultipartState }, [Invalid, TooLarge, BadValue, MissingRequiredField(Str)])
	parse_i64 = |encoding, state| {
		taken = MultipartEncoding.parse_str(encoding, state)?
		match I64.from_str(taken.value) {
			Ok(value) => Ok({ value, rest: taken.rest })
			Err(_) => Err(BadValue)
		}
	}

	parse_f64 : MultipartEncoding, MultipartState -> Try({ value : F64, rest : MultipartState }, [Invalid, TooLarge, BadValue, MissingRequiredField(Str)])
	parse_f64 = |encoding, state| {
		taken = MultipartEncoding.parse_str(encoding, state)?
		match F64.from_str(taken.value) {
			Ok(value) => Ok({ value, rest: taken.rest })
			Err(_) => Err(BadValue)
		}
	}

	parse_list_start : MultipartEncoding, MultipartState -> Try([Counted({ len : U64, rest : MultipartState }), Uncounted(MultipartState)], [Invalid, TooLarge, BadValue, MissingRequiredField(Str)])
	parse_list_start = |_, state| Ok(Counted({ len: List.len(state.values), rest: state }))

	## Never reached: a list always reports its count.
	parse_list_next : MultipartEncoding, MultipartState -> Try([Item(MultipartState), Done(MultipartState)], [Invalid, TooLarge, BadValue, MissingRequiredField(Str)])
	parse_list_next = |_, state| Ok(Done(state))

	parse_list_after_item : MultipartEncoding, MultipartState -> Try([Continue(MultipartState), Done(MultipartState)], [Invalid, TooLarge, BadValue, MissingRequiredField(Str)])
	parse_list_after_item = |_, state| Ok(Done(state))

	parse_record_start : MultipartEncoding, MultipartState -> Try([Counted({ len : U64, rest : MultipartState }), Uncounted(MultipartState)], [Invalid, TooLarge, BadValue, MissingRequiredField(Str)])
	parse_record_start = |_, state| Ok(Uncounted(state))

	parse_record_field : MultipartEncoding,
	Encoding.FieldName.FieldNames(_shape),
	MultipartState -> Try(
		[
			Field({ field : Encoding.FieldName(_shape), rest : MultipartState }),
			TryField({ name : Str, rest : MultipartState }),
			TryFieldCaseless({ name : Str, rest : MultipartState }),
			Continue(MultipartState),
			Done(MultipartState),
		],
		[Invalid, TooLarge, BadValue, MissingRequiredField(Str)],
	)
	parse_record_field = |_, _fields, state|
		match state.groups {
			[] => Ok(Done(state))
			[first, .. as rest] => Ok(TryField({ name: first.name, rest: MultipartState.{ groups: rest, values: first.values } }))
		}

	## A single-valued field with values left over is a name that repeated.
	parse_record_after_field : MultipartEncoding, MultipartState -> Try([Continue(MultipartState), Done(MultipartState)], [Invalid, TooLarge, BadValue, MissingRequiredField(Str)])
	parse_record_after_field = |_, state|
		if List.is_empty(state.values) { Ok(Continue(state)) } else { Err(BadValue) }

	skip_record_field : MultipartEncoding, MultipartState -> Try(MultipartState, [Invalid, TooLarge, BadValue, MissingRequiredField(Str)])
	skip_record_field = |_, state| Ok(MultipartState.{ groups: state.groups, values: [] })

	invalid_value : MultipartEncoding, MultipartState -> [Invalid, TooLarge, BadValue, MissingRequiredField(Str)]
	invalid_value = |_, _| BadValue

	missing_field : MultipartEncoding, Str -> [Invalid, TooLarge, BadValue, MissingRequiredField(Str)]
	missing_field = |_, name| MissingRequiredField(name)
}

grouped = |fields| {
	var $groups = []
	for field in fields {
		$groups = match List.find_first_index($groups, |group| group.name == field.head.name) {
			Ok(index) => List.update($groups, index, |group| { name: group.name, values: List.append(group.values, field) }) ?? $groups
			Err(_) => List.append($groups, { name: field.head.name, values: [field] })
		}
	}
	$groups
}

## Runs the parser as far as its buffer allows.
advance = |parser, events|
	match parser.phase {
		Preamble | Body => advance_data(parser, events)
		AfterDelimiter => advance_delimiter(parser, events)
		Headers => advance_headers(parser, events)
		Closing => advance_closing(parser, events)
		Epilogue => Ok({ parser: { ..parser, buffer: [] }, events })
	}

## Looks for the delimiter. Without one, passes on all but what could be its start.
advance_data = |parser, events|
	match find(parser.buffer, parser.delimiter) {
		Found(index) => {
			with_data = emit(parser, events, List.take_first(parser.buffer, index))?
			advance({ ..with_data.parser, buffer: List.drop_first(parser.buffer, index + List.len(parser.delimiter)), phase: AfterDelimiter }, with_data.events)
		}
		NotFound => {
			most = List.len(parser.delimiter) - 1
			kept = if List.len(parser.buffer) < most { List.len(parser.buffer) } else { most }
			ready = List.len(parser.buffer) - kept
			with_data = emit(parser, events, List.take_first(parser.buffer, ready))?
			Ok({ parser: { ..with_data.parser, buffer: List.drop_first(parser.buffer, ready) }, events: with_data.events })
		}
	}

## The bytes of the current field, counted against its limit. Before the first
## delimiter they are the preamble, which is dropped.
emit = |parser, events, bytes|
	if parser.phase == Preamble or List.is_empty(bytes) {
		Ok({ parser, events })
	} else {
		total = parser.field_bytes + List.len(bytes)
		if total > parser.limits.max_field_bytes {
			Err(TooLarge)
		} else {
			Ok({ parser: { ..parser, field_bytes: total }, events: List.append(events, Data(bytes)) })
		}
	}

## After a delimiter: `--` starts the closing line. A part requires a line end.
advance_delimiter = |parser, events| {
	buffer = parser.buffer
	if List.len(buffer) < 2 {
		return Ok({ parser, events })
	}
	if List.take_first(buffer, 2) == "--".to_utf8() {
		return advance_closing({ ..parser, buffer: List.drop_first(buffer, 2), phase: Closing }, events)
	}
	after = MediaSyntax.skip_ows(buffer)
	if List.len(buffer) - List.len(after) > parser.limits.max_header_bytes {
		return Err(TooLarge)
	}
	if List.len(after) < 2 {
		return Ok({ parser, events })
	}
	if List.take_first(after, 2) != "\r\n".to_utf8() {
		return Err(Invalid)
	}
	advance({ ..parser, buffer: List.drop_first(after, 2), phase: Headers }, events)
}

# EOF after padding is valid. Keep a lone CR until the next chunk confirms LF.
advance_closing = |parser, events|
	match MediaSyntax.skip_ows(parser.buffer) {
		[] => Ok({ parser: { ..parser, buffer: [] }, events })
		['\r'] => Ok({ parser: { ..parser, buffer: ['\r'] }, events })
		['\r', '\n', ..] => Ok({ parser: { ..parser, buffer: [], phase: Epilogue }, events })
		_ => Err(Invalid)
	}

## Until the blank line arrives, exclude only the longest suffix that
## could still be the start of CRLFCRLF. A later mismatch counts it again.
confirmed_header_bytes : List(U8) -> U64
confirmed_header_bytes = |buffer|
	match buffer {
		[.. as head, '\r', '\n', '\r'] => List.len(head)
		[.. as head, '\r', '\n'] => List.len(head)
		[.. as head, '\r'] => List.len(head)
		_ => List.len(buffer)
	}

## A field's headers end at a blank line.
advance_headers = |parser, events| {
	if parser.fields >= parser.limits.max_fields and !List.is_empty(parser.buffer) {
		return Err(TooLarge)
	}
	match find(parser.buffer, "\r\n\r\n".to_utf8()) {
		NotFound =>
			if confirmed_header_bytes(parser.buffer) > parser.limits.max_header_bytes {
				Err(TooLarge)
			} else {
				Ok({ parser, events })
			}
		Found(index) =>
			if index > parser.limits.max_header_bytes {
				Err(TooLarge)
			} else {
				head = parse_head(List.take_first(parser.buffer, index))?
				advance(
					{ ..parser, buffer: List.drop_first(parser.buffer, index + 4), phase: Body, fields: parser.fields + 1, field_bytes: 0 },
					List.append(events, Field(head)),
				)
			}
	}
}

parse_head = |bytes| {
	var $disposition = Err(Missing)
	var $content_type = Err(NoContentType)
	for line in Str.split_on(Str.from_utf8_lossy(bytes), "\r\n") {
		match Str.split_first(line, ":") {
			Ok({ before, after }) => {
				name = MediaSyntax.trim_ows(before.to_utf8()).with_ascii_lowercased()
				if name == "content-disposition" {
					$disposition = Ok((after, parameters(after.to_utf8())?))
				} else if name == "content-type" {
					if !MediaSyntax.parameters(skip_to_semicolon(after.to_utf8())) {
						return Err(Invalid)
					}
					$content_type = Ok(MediaSyntax.trim_ows(after.to_utf8()))
				}
			}
			Err(NotFound) => return Err(Invalid)
		}
	}
	(disposition, found) = match $disposition {
		Ok(parsed) => parsed
		Err(Missing) => return Err(Invalid)
	}
	if !MediaSyntax.trim_ows((List.first(Str.split_on(disposition, ";")) ?? "").to_utf8()).caseless_ascii_equals("form-data") {
		return Err(Invalid)
	}
	name = match List.find_first(found, |(key, _)| key == "name") {
		Ok((_, value)) => Str.from_utf8_lossy(value)
		Err(_) => return Err(Invalid)
	}
	filename = match List.find_first(found, |(key, _)| key == "filename") {
		Ok((_, value)) => Ok(Str.from_utf8_lossy(value))
		Err(_) => Err(NoFilename)
	}
	Ok(MultipartBody.FieldHead.{ name, filename, content_type: $content_type })
}

## The `; name=value` parameters of a header value, with quoted values unescaped.
parameters = |header| {
	var $rest = skip_to_semicolon(header)
	var $found = []
	while !List.is_empty($rest) {
		name = match $rest {
			[';', .. as next] => MediaSyntax.take_token(MediaSyntax.skip_ows(next))
			_ => return Err(Invalid)
		}
		if List.is_empty(name.token) {
			return Err(Invalid)
		}
		value = match name.rest {
			['=', .. as tail] => tail
			_ => return Err(Invalid)
		}
		parsed = match value {
			['"', .. as quoted] => take_quoted(quoted, [])?
			_ => {
				unquoted = MediaSyntax.take_token(value)
				if List.is_empty(unquoted.token) {
					return Err(Invalid)
				}
				{ value: unquoted.token, rest: unquoted.rest }
			}
		}
		$found = List.append($found, (Str.from_utf8_lossy(name.token).with_ascii_lowercased(), parsed.value))
		$rest = MediaSyntax.skip_ows(parsed.rest)
	}
	Ok($found)
}

skip_to_semicolon = |bytes| {
	var $index = 0
	for byte in bytes {
		if byte == ';' { break }
		$index = $index + 1
	}
	List.drop_first(bytes, $index)
}

take_quoted = |bytes, value|
	match bytes {
		[] => Err(Invalid)
		['"', .. as rest] => Ok({ value, rest })
		['\\', escaped, .. as rest] if MediaSyntax.allowed_in_quote(escaped) => take_quoted(rest, List.append(value, escaped))
		['\\', ..] => Err(Invalid)
		[byte, .. as rest] if MediaSyntax.allowed_in_quote(byte) => take_quoted(rest, List.append(value, byte))
		_ => Err(Invalid)
	}

## The first index of `needle` in `haystack`.
find = |haystack, needle| {
	first = List.first(needle) ?? 0
	length = List.len(needle)
	var $index = 0
	while $index + length <= List.len(haystack) {
		if List.get(haystack, $index) == Ok(first) and List.take_first(List.drop_first(haystack, $index), length) == needle {
			return Found($index)
		}
		$index = $index + 1
	}
	NotFound
}

## A body with a text field, an empty field, a file, and a value that holds the
## start of the delimiter.
sample : List(U8)
sample =
	"preamble\r\n--B\r\nContent-Disposition: form-data; name=\"title\"\r\n\r\nhello\r\n--B\r\nContent-Disposition: form-data; name=\"empty\"\r\n\r\n\r\n--B \t\r\nContent-Disposition: form-data; name=\"icon\"; filename=\"a\\\"b.png\"\r\nContent-Type: image/png\r\n\r\nx\r\n--Cy\r\n--\r\n--B--\r\nepilogue".to_utf8()

limits = MultipartBody.Limits.{}

## The fields a body gives when fed cut at `at`.
fields_cut_at = |body, at, bounds| {
	one = MultipartBody.feed(MultipartBody.new("B".to_utf8(), bounds), List.take_first(body, at))?
	two = MultipartBody.feed(one.parser, List.drop_first(body, at))?
	MultipartBody.finish(two.parser)?
	Ok(gather(List.concat(one.events, two.events)))
}

gather = |events| {
	var $text = []
	for event in events {
		match event {
			Field(head) => { $text = List.concat($text, "[${head.name}]".to_utf8()) }
			Data(bytes) => { $text = List.concat($text, bytes) }
		}
	}
	Str.from_utf8_lossy($text)
}

sample_fields = "[title]hello[empty][icon]x\r\n--Cy\r\n--"

# The result does not depend on where the body is cut: every position.
expect {
	var $at = 0
	var $all = Bool.True
	while $at <= List.len(sample) {
		$all = $all and fields_cut_at(sample, $at, limits) == Ok(sample_fields)
		$at = $at + 1
	}
	$all
}

# Fed one byte at a time.
expect {
	var $parser = MultipartBody.new("B".to_utf8(), limits)
	var $events = []
	for byte in sample {
		match MultipartBody.feed($parser, [byte]) {
			Ok(fed) => {
				$parser = fed.parser
				$events = List.concat($events, fed.events)
			}
			Err(_) => crash "feed failed"
		}
	}
	MultipartBody.finish($parser) == Ok({}) and gather($events) == sample_fields
}

parsed_sample = MultipartBody.parts(sample, "B".to_utf8(), limits)

expect match parsed_sample {
	Ok([title, empty, icon]) =>
		title.bytes == "hello".to_utf8()
			and empty.bytes == []
			and icon.head.filename == Ok("a\"b.png")
			and icon.head.content_type == Ok("image/png")
			and title.head.filename == Err(NoFilename)
	_ => Bool.False
}

# The body must reach its closing delimiter.
expect MultipartBody.parts("--B\r\nContent-Disposition: form-data; name=\"a\"\r\n\r\nx".to_utf8(), "B".to_utf8(), limits) == Err(Invalid)
expect MultipartBody.parts("no delimiter".to_utf8(), "B".to_utf8(), limits) == Err(Invalid)
# A field needs form-data and a name, and a line of headers needs a colon.
expect MultipartBody.parts("--B\r\nContent-Disposition: attachment; name=\"a\"\r\n\r\nx\r\n--B--".to_utf8(), "B".to_utf8(), limits) == Err(Invalid)
expect MultipartBody.parts("--B\r\nContent-Disposition: form-data\r\n\r\nx\r\n--B--".to_utf8(), "B".to_utf8(), limits) == Err(Invalid)
expect MultipartBody.parts("--B\r\nbad line\r\n\r\nx\r\n--B--".to_utf8(), "B".to_utf8(), limits) == Err(Invalid)
# After the delimiter: only padding and a line end, or `--`.
expect MultipartBody.parts("--Bad\r\nContent-Disposition: form-data; name=\"a\"\r\n\r\nx\r\n--B--".to_utf8(), "B".to_utf8(), limits) == Err(Invalid)

field_body = |count| {
	field = "--B\r\nContent-Disposition: form-data; name=\"a\"\r\n\r\nx\r\n".to_utf8()
	List.concat(List.join(List.repeat(field, count)), "--B--".to_utf8())
}

# The field limit: under, at, and over.
expect is_ok(MultipartBody.parts(field_body(1), "B".to_utf8(), MultipartBody.Limits.{ max_fields: 2 }))
expect is_ok(MultipartBody.parts(field_body(2), "B".to_utf8(), MultipartBody.Limits.{ max_fields: 2 }))
expect MultipartBody.parts(field_body(3), "B".to_utf8(), MultipartBody.Limits.{ max_fields: 2 }) == Err(TooLarge)

value_body = |text| "--B\r\nContent-Disposition: form-data; name=\"a\"\r\n\r\n${text}\r\n--B--".to_utf8()

# A closing line can end at EOF. Only CRLF starts an epilogue.
expect {
	List.all(
		[("", Bool.True), (" ", Bool.True), (" \t\r\ntext", Bool.True), ("\r\n", Bool.True), ("\r", Bool.False), ("\n", Bool.False), ("x\r\n", Bool.False), (" \tx", Bool.False), ("\rx", Bool.False)],
		|(suffix, valid)| {
			body = List.concat(value_body("x"), suffix.to_utf8())
			expected = if valid {
				Ok("[a]x")
			} else {
				Err(Invalid)
			}
			var $at = 0
			while $at <= List.len(body) {
				if fields_cut_at(body, $at, limits) != expected {
					return Bool.False
				}
				$at = $at + 1
			}
			Bool.True
		},
	)
}

# The bytes of one field: under, at, and over.
expect is_ok(MultipartBody.parts(value_body("ab"), "B".to_utf8(), MultipartBody.Limits.{ max_field_bytes: 3 }))
expect is_ok(MultipartBody.parts(value_body("abc"), "B".to_utf8(), MultipartBody.Limits.{ max_field_bytes: 3 }))
expect MultipartBody.parts(value_body("abcd"), "B".to_utf8(), MultipartBody.Limits.{ max_field_bytes: 3 }) == Err(TooLarge)

head_size = Str.count_utf8_bytes("Content-Disposition: form-data; name=\"a\"")

# The bytes of a field's headers: under, at, and over.
expect is_ok(MultipartBody.parts(value_body("x"), "B".to_utf8(), MultipartBody.Limits.{ max_header_bytes: head_size + 1 }))
expect is_ok(MultipartBody.parts(value_body("x"), "B".to_utf8(), MultipartBody.Limits.{ max_header_bytes: head_size }))
expect MultipartBody.parts(value_body("x"), "B".to_utf8(), MultipartBody.Limits.{ max_header_bytes: head_size - 1 }) == Err(TooLarge)

# Splitting at any byte, including each prefix of CRLFCRLF, must agree
# with the whole body at the limit, with spare capacity, and one byte over.
expect {
	body = value_body("x")
	List.all(
		[head_size - 1, head_size, head_size + 1, head_size + 2, head_size + 3],
		|bound| {
			bounds = MultipartBody.Limits.{ max_header_bytes: bound }
			expected = if bound < head_size {
				Err(TooLarge)
			} else {
				Ok("[a]x")
			}
			var $at = 0
			while $at <= List.len(body) {
				if fields_cut_at(body, $at, bounds) != expected {
					return Bool.False
				}
				$at = $at + 1
			}
			Bool.True
		},
	)
}

# An incomplete terminator is provisional only while its bytes still match.
expect {
	List.all(
		["", "\r", "\r\n", "\r\n\r"],
		|suffix| {
			start = "--B\r\nContent-Disposition: form-data; name=\"a\"${suffix}".to_utf8()
			parser = MultipartBody.new("B".to_utf8(), MultipartBody.Limits.{ max_header_bytes: head_size })
			match MultipartBody.feed(parser, start) {
				Err(_) => Bool.False
				Ok(fed) =>
					match MultipartBody.feed(fed.parser, ['x']) {
						Err(TooLarge) => List.is_empty(fed.events) and MultipartBody.finish(fed.parser) == Err(Invalid)
						_ => Bool.False
					}
			}
		},
	)
}

is_ok = |result|
	match result {
		Ok(_) => Bool.True
		Err(_) => Bool.False
	}

# The boundary: from a parameter, quoted, with case, or missing.
expect {
	value = "multipart/form-data; boundary=B".to_utf8()
	mixed = Http.RequestHeader.{ name: Http.HeaderName.("Content-Type"), value }
	lower = Http.RequestHeader.{ name: Http.HeaderName.("content-type"), value }
	MultipartBody.request_boundary([]) == Err(NotMultipart)
		and MultipartBody.request_boundary([mixed]) == Ok("B".to_utf8())
		and MultipartBody.request_boundary([lower]) == Ok("B".to_utf8())
		and MultipartBody.request_boundary([mixed, lower]) == Err(NotMultipart)
}

expect MultipartBody.boundary("multipart/form-data; boundary=abc".to_utf8()) == Ok("abc".to_utf8())
expect MultipartBody.boundary("Multipart/Form-Data; charset=utf-8; boundary=\"a b\"".to_utf8()) == Ok("a b".to_utf8())
expect MultipartBody.boundary("multipart/form-data".to_utf8()) == Err(NotMultipart)
expect MultipartBody.boundary("application/json; boundary=abc".to_utf8()) == Err(NotMultipart)

# A closing quote must be present and unescaped, even on a later parameter.
expect MultipartBody.boundary("multipart/form-data; boundary=\"B".to_utf8()) == Err(NotMultipart)
expect MultipartBody.boundary("multipart/form-data; boundary=B; extra=\"".to_utf8()) == Err(NotMultipart)
expect MultipartBody.boundary("multipart/form-data; boundary=\"B\"".to_utf8()) == Ok("B".to_utf8())
expect parse_head("Content-Disposition: form-data; name=\"title".to_utf8()) == Err(Invalid)
expect parse_head("Content-Disposition: form-data; name=a; filename=\"x\\".to_utf8()) == Err(Invalid)
expect parse_head("Content-Disposition: form-data; name=a; filename=\"x\\\"".to_utf8()) == Err(Invalid)
expect {
	head = "Content-Disposition: form-data; name=\"a;b\"; filename=\"x\\\"\""
	parse_head(head.to_utf8()) == Ok(MultipartBody.FieldHead.{ name: "a;b", filename: Ok("x\""), content_type: Err(NoContentType) })
}

# Only padding, a separator or the end of the field can follow a parameter.
expect MultipartBody.boundary("multipart/form-data; boundary=\"B\"x".to_utf8()) == Err(NotMultipart)
expect MultipartBody.boundary("multipart/form-data; boundary=B junk".to_utf8()) == Err(NotMultipart)
expect parse_head("Content-Disposition: form-data; name=\"title\"x".to_utf8()) == Err(Invalid)
expect parse_head("Content-Disposition: form-data; name=\"title\"\u(A0)".to_utf8()) == Err(Invalid)
expect parse_head("Content-Disposition: form-data; name=title; filename".to_utf8()) == Err(Invalid)
expect parse_head("Content-Disposition: form-data; name=a\r\nContent-Type: text/plain; p=\"open".to_utf8()) == Err(Invalid)
expect {
	head = "Content-Disposition: form-data; name=\"a\" \t; filename=\"\"\r\nContent-Type: text/plain; p=\"a;b\""
	parse_head(head.to_utf8()) == Ok(MultipartBody.FieldHead.{ name: "a", filename: Ok(""), content_type: Ok("text/plain; p=\"a;b\"") })
}

# The same byte limits apply before and after a backslash.
expect {
	valid = |byte|
		is_ok(take_quoted([byte, '"'], [])) and is_ok(take_quoted(['\\', byte, '"'], []))
	invalid = |byte|
		take_quoted([byte, '"'], []) == Err(Invalid) and take_quoted(['\\', byte, '"'], []) == Err(Invalid)
	invalid(8) and valid(9) and invalid(10)
		and invalid(31) and valid(32) and valid(33)
		and valid(126) and invalid(127) and valid(128)
}

# Every disposition must close its quotes, even when a later one supplies the field name.
expect {
	open = "Content-Disposition: form-data; name=\"first"
	last = "Content-Disposition: form-data; name=\"last\""
	parse_head("${open}\r\n${last}".to_utf8()) == Err(Invalid)
		and parse_head("${last}\r\n${open}".to_utf8()) == Err(Invalid)
		and parse_head("${open}\"\r\n${last}".to_utf8()) == Ok(MultipartBody.FieldHead.{ name: "last", filename: Err(NoFilename), content_type: Err(NoContentType) })
}

# Boundary values, field names, filenames and part content types retain their case.
expect MultipartBody.boundary("MULTIPART/FORM-DATA; BOUNDARY=AaZz".to_utf8()) == Ok("AaZz".to_utf8())
expect {
	head = "CONTENT-DISPOSITION: FORM-DATA; NAME=\"Photo\"; FILENAME=\"CAFÉ.JPG\"\r\nContent-Type: Image/JPEG"
	parse_head(head.to_utf8()) == Ok(MultipartBody.FieldHead.{ name: "Photo", filename: Ok("CAFÉ.JPG"), content_type: Ok("Image/JPEG") })
}

Profile : { title : Str, count : Try(U64, [Missing]), icon : MultipartBody.Upload, tags : Try(List(Str), [Missing]) }

parse_profile : List(U8) -> Try(Profile, _)
parse_profile = |body| MultipartBody.parse(body, "B".to_utf8(), limits)

named = |name, value| "--B\r\nContent-Disposition: form-data; name=\"${name}\"; filename=\"${name}.txt\"\r\n\r\n${value}\r\n"

expect match parse_profile("${named("title", "t")}${named("icon", "i")}${named("tags", "a")}${named("tags", "b")}--B--".to_utf8()) {
	Ok(profile) => profile.title == "t" and profile.icon.bytes == "i".to_utf8() and profile.count == Err(Missing) and profile.tags == Ok(["a", "b"])
	Err(_) => Bool.False
}
expect parse_profile("${named("icon", "i")}--B--".to_utf8()) == Err(MissingRequiredField("title"))
expect parse_profile("${named("title", "t")}${named("title", "u")}${named("icon", "i")}--B--".to_utf8()) == Err(BadValue)
