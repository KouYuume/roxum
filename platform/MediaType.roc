import MediaSyntax

## A media type for a `Content-Type` field, such as `application/pdf`.
##
## A string literal whose expected type is `MediaType` is checked at compile time,
## so `Reply.bytes(data, "application/pdf")` cannot carry a misspelled form. A value
## computed at run time goes through `from_str`.
MediaType :: Str.{
	is_eq : _

	## Converts a plain string literal.
	from_quote : Str -> Try(MediaType, [BadQuotedBytes(Str)])
	from_quote = |raw|
		match MediaType.from_str(raw) {
			Ok(value) => Ok(value)
			Err(InvalidMediaType) => Err(BadQuotedBytes("a media type is type/subtype, with optional ; parameters and no trailing spaces or tabs"))
		}

	## Converts a string computed at run time, such as a type stored with an upload.
	from_str : Str -> Try(MediaType, [InvalidMediaType])
	from_str = |raw| {
		# Unlike request extractors, we emit the original bytes as a field value.
		bytes = raw.to_utf8()
		match List.last(bytes) {
			Ok(' ') | Ok('\t') => return Err(InvalidMediaType)
			_ => {}
		}
		kind = MediaSyntax.take_token(bytes)
		if List.is_empty(kind.token) {
			return Err(InvalidMediaType)
		}
		match kind.rest {
			['/', .. as tail] => {
				subtype = MediaSyntax.take_token(tail)
				if List.is_empty(subtype.token) {
					return Err(InvalidMediaType)
				}
				if !MediaSyntax.parameters(MediaSyntax.skip_ows(subtype.rest)) {
					return Err(InvalidMediaType)
				}
				Ok(MediaType.(raw))
			}
			_ => Err(InvalidMediaType)
		}
	}

	inner : MediaType -> Str
	inner = |MediaType.(value)| value
}

expect MediaType.from_str("application/pdf") == Ok(MediaType.("application/pdf"))
expect MediaType.from_str("text/csv; charset=utf-8") == Ok(MediaType.("text/csv; charset=utf-8"))
expect MediaType.from_str("text/csv; profile=\"a;b\"") == Ok(MediaType.("text/csv; profile=\"a;b\""))
expect MediaType.from_str("text/csv; profile=a b") == Err(InvalidMediaType)
expect MediaType.from_str("application/vnd.api+json") == Ok(MediaType.("application/vnd.api+json"))
expect MediaType.from_str("") == Err(InvalidMediaType)
expect MediaType.from_str("pdf") == Err(InvalidMediaType)
expect MediaType.from_str("application/") == Err(InvalidMediaType)
expect MediaType.from_str("/pdf") == Err(InvalidMediaType)
expect MediaType.from_str("a/b/c") == Err(InvalidMediaType)
expect MediaType.from_str("a b/c") == Err(InvalidMediaType)
expect MediaType.from_str("text/csv ") == Err(InvalidMediaType)
expect MediaType.from_str("text/csv; charset") == Err(InvalidMediaType)
expect MediaType.from_str("text/csv; charset=") == Err(InvalidMediaType)
expect MediaType.from_str("text/csv\r\nx: y") == Err(InvalidMediaType)
expect MediaType.from_str("text/csv;\tcharset=utf-8") == Ok(MediaType.("text/csv;\tcharset=utf-8"))
expect MediaType.from_str("text/csv;\rcharset=utf-8") == Err(InvalidMediaType)
expect MediaType.from_str("text/csv; charset=utf-8\n") == Err(InvalidMediaType)

# Only semicolons outside a quoted string separate parameters.
expect {
	raw = "text/csv \t; profile=\"a; b\\\"c\\\\\"; charset=utf-8"
	MediaType.from_str(raw) == Ok(MediaType.(raw))
}
expect MediaType.from_str("text/csv; p=\"\"") == Ok(MediaType.("text/csv; p=\"\""))
expect MediaType.from_str("text/csv; p=\"unfinished") == Err(InvalidMediaType)
expect MediaType.from_str("text/csv; p=\"dangling\\") == Err(InvalidMediaType)
expect MediaType.from_str("text/csv; p=\"a\"b") == Err(InvalidMediaType)
expect MediaType.from_str("text/csv; p=a=b") == Err(InvalidMediaType)
expect MediaType.from_str("text/csv; p =a") == Err(InvalidMediaType)
expect MediaType.from_str("text/csv; p= a") == Err(InvalidMediaType)
expect MediaType.from_str("text/csv; =a") == Err(InvalidMediaType)
expect MediaType.from_str("text/csv; p=a;") == Err(InvalidMediaType)
expect MediaType.from_str("text/csv; p=a;;q=b") == Err(InvalidMediaType)
expect MediaType.from_str("text/csv; p=a,b") == Err(InvalidMediaType)
expect MediaType.from_str("text/csv; p=\"a\\\rb\"") == Err(InvalidMediaType)
expect MediaType.from_str("text/csv; p=\"a\nb\"") == Err(InvalidMediaType)

# A response field cannot end in SP or HTAB, even after a complete parameter.
expect {
	List.all(
		["text/csv", "text/csv; p=a", "text/csv; p=\"a\""],
		|raw| {
			MediaType.from_str(raw) == Ok(MediaType.(raw)) and
				List.all([" ", "\t", " \t"], |ows| MediaType.from_str(raw.concat(ows)) == Err(InvalidMediaType))
		},
	)
}

# Whitespace inside the quotes and around a separator remains part of the field.
expect {
	raw = "text/csv; p=\"a \t\" \t; q=b ; r=c"
	MediaType.from_str(raw) == Ok(MediaType.(raw))
}
