import Http

## Media type syntax shared by response literals and request extractors.
## Platform code only. Work on bytes so incoming field values need no UTF-8 conversion.
MediaSyntax := [].{
	# Content-Type is a singleton, including when field names differ only in case.
	single_content_type : List(Http.RequestHeader) -> [One(List(U8)), MissingOrRepeated]
	single_content_type = |headers|
		match List.keep_if(headers, |field| Http.HeaderName.inner(field.name).caseless_ascii_equals("content-type")) {
			[field] => One(field.value)
			_ => MissingOrRepeated
		}

	skip_ows : List(U8) -> List(U8)
	skip_ows = |bytes| {
		var $count = 0
		for b in bytes {
			if b != ' ' and b != '\t' {
				break
			}
			$count = $count + 1
		}
		List.drop_first(bytes, $count)
	}

	trim_ows : List(U8) -> Str
	trim_ows = |bytes| {
		started = MediaSyntax.skip_ows(bytes)
		var $end = List.len(started)
		while $end > 0 and [Ok(' '), Ok('\t')].contains(List.get(started, $end - 1)) {
			$end = $end - 1
		}
		Str.from_utf8_lossy(List.take_first(started, $end))
	}

	take_token : List(U8) -> { token : List(U8), rest : List(U8) }
	take_token = |bytes| {
		var $count = 0
		for b in bytes {
			if !token_byte(b) {
				break
			}
			$count = $count + 1
		}
		{ token: List.take_first(bytes, $count), rest: List.drop_first(bytes, $count) }
	}

	## Quoted text and escaped bytes both exclude controls other than HTAB.
	allowed_in_quote : U8 -> Bool
	allowed_in_quote = |byte| byte == '\t' or (byte >= 32 and byte != 127)

	## Each semicolon must introduce a name=value pair. Only the separators
	## allow optional whitespace, never the equals sign.
	parameters : List(U8) -> Bool
	parameters = |bytes| {
		var $rest = bytes
		while !List.is_empty($rest) {
			name = match $rest {
				[';', .. as tail] => MediaSyntax.take_token(MediaSyntax.skip_ows(tail))
				_ => return Bool.False
			}
			if List.is_empty(name.token) {
				return Bool.False
			}
			suffix = match name.rest {
				['=', '"', .. as quoted] =>
					match after_quote(quoted) {
						Ok(remaining) => remaining
						Err(Invalid) => return Bool.False
					}
				['=', .. as value] => {
					parsed = MediaSyntax.take_token(value)
					if List.is_empty(parsed.token) {
						return Bool.False
					}
					parsed.rest
				}
				_ => return Bool.False
			}
			$rest = MediaSyntax.skip_ows(suffix)
		}
		Bool.True
	}
}

token_byte = |b|
	(b >= 'a' and b <= 'z')
		or (b >= 'A' and b <= 'Z')
		or (b >= '0' and b <= '9')
		or List.contains("!#$%&'*+-.^_`|~".to_utf8(), b)

## The opening quote has already been consumed. Both qdtext and quoted-pair
## exclude control bytes other than HTAB (RFC 9110 §5.6.4).
after_quote : List(U8) -> Try(List(U8), [Invalid])
after_quote = |bytes| {
	var $escaped = Bool.False
	var $count = 0
	for b in bytes {
		if !MediaSyntax.allowed_in_quote(b) {
			return Err(Invalid)
		}
		$count = $count + 1
		if $escaped {
			$escaped = Bool.False
		} else if b == '"' {
			return Ok(List.drop_first(bytes, $count))
		} else if b == '\\' {
			$escaped = Bool.True
		}
	}
	Err(Invalid)
}

# HTAB is the only allowed C0 control. DEL separates visible ASCII from obs-text.
expect {
	valid = |b| MediaSyntax.parameters([';', 'p', '=', '"', b, '"']) and MediaSyntax.parameters([';', 'p', '=', '"', '\\', b, '"'])
	invalid = |b| !MediaSyntax.parameters([';', 'p', '=', '"', b, '"']) and !MediaSyntax.parameters([';', 'p', '=', '"', '\\', b, '"'])
	invalid(8) and valid(9) and invalid(10)
		and invalid(31) and valid(32) and valid(33)
		and valid(126) and invalid(127) and valid(128)
}
