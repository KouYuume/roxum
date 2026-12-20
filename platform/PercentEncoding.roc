PercentEncoding :: [].{
	encode = |value| encode_with(value, PercentEncoding.is_unreserved)

	## Static segments may contain path punctuation and existing escapes.
	## Path.new validates the escapes before a link can be generated.
	encode_literal = |value|
		if List.all(value.to_utf8(), literal_byte) {
			value
		} else {
			encode_with(value, literal_byte)
		}

	decode = |value| {
		if !Str.contains(value, "%") {
			return Ok(value)
		}
		bytes = Str.to_utf8(value)
		var $decoded = []
		var $index = 0
		while $index < List.len(bytes) {
			byte = byte_at(bytes, $index)
			if byte == '%' {
				if $index + 2 >= List.len(bytes) {
					return Err(InvalidPercentEncoding)
				}
				high = PercentEncoding.hex_value(byte_at(bytes, $index + 1))?
				low = PercentEncoding.hex_value(byte_at(bytes, $index + 2))?
				$decoded = List.append($decoded, high * 16 + low)
				$index = $index + 3
			} else {
				$decoded = List.append($decoded, byte)
				$index = $index + 1
			}
		}
		match Str.from_utf8($decoded) {
			Ok(text) => Ok(text)
			Err(_) => Err(InvalidUtf8)
		}
	}

	hex_value = |byte|
		if byte >= '0' and byte <= '9' {
			Ok(byte - '0')
		}
		else if byte >= 'A' and byte <= 'F' {
			Ok(byte - 'A' + 10)
		}
		else if byte >= 'a' and byte <= 'f' {
			Ok(byte - 'a' + 10)
		}
		else {
			Err(InvalidHex)
		}

	is_unreserved = |byte|
		(byte >= 'A' and byte <= 'Z')
			or (byte >= 'a' and byte <= 'z')
			or (byte >= '0' and byte <= '9')
			or byte == '-'
			or byte == '.'
			or byte == '_'
			or byte == '~'

	hex_digit = |nibble|
		if nibble < 10 {
			'0' + nibble
		} else {
			'A' + nibble - 10
		}
}

encode_with = |value, keep| {
	var $encoded = []
	for byte in value.to_utf8() {
		if keep(byte) {
			$encoded = List.append($encoded, byte)
		} else {
			$encoded = List.append($encoded, '%')
			$encoded = List.append($encoded, PercentEncoding.hex_digit(byte // 16))
			$encoded = List.append($encoded, PercentEncoding.hex_digit(byte % 16))
		}
	}
	Str.from_utf8_lossy($encoded)
}

literal_byte = |byte|
	PercentEncoding.is_unreserved(byte) or List.contains("!$&'()*+,;=:@%".to_utf8(), byte)

byte_at = |bytes, index|
	match List.get(bytes, index) {
		Ok(byte) => byte
		Err(_) => crash "roxum PercentEncoding internal byte index invariant"
	}

expect PercentEncoding.decode("a%2Fb") == Ok("a/b")
expect PercentEncoding.decode("%E9%B5%AC") == Ok("鵬")
expect match PercentEncoding.decode("%FF") {
	Err(InvalidUtf8) => Bool.True
	_ => Bool.False
}
expect match PercentEncoding.decode("%2") {
	Err(InvalidPercentEncoding) => Bool.True
	_ => Bool.False
}
expect match PercentEncoding.decode("%2G") {
	Err(InvalidHex) => Bool.True
	_ => Bool.False
}

expect PercentEncoding.encode("/09:") == "%2F09%3A"
expect PercentEncoding.encode("@AZ[") == "%40AZ%5B"
expect PercentEncoding.encode("`az{") == "%60az%7B"
expect PercentEncoding.encode(",-./") == "%2C-.%2F"
expect PercentEncoding.encode("^_`") == "%5E_%60"
expect PercentEncoding.encode("}~\u(7F)") == "%7D~%7F"
expect PercentEncoding.encode("鵬") == "%E9%B5%AC"
expect PercentEncoding.encode("") == ""
expect PercentEncoding.encode("%2F") == "%252F"
expect PercentEncoding.encode("\u(0)") == "%00"
