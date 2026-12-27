import HeaderValue
import Http
import MediaSyntax

## Negotiating content codings. Platform code only.
ContentCoding := [].{

	status_forbids_body : U16 -> Bool
	status_forbids_body = |status| status == 204 or status == 205 or status == 304

	## File selection and dynamic compression can both vary the same response.
	vary_on_accept_encoding : List(Http.ResponseHeader) -> List(Http.ResponseHeader)
	vary_on_accept_encoding = |headers| {
		for header in headers {
			if Http.HeaderName.inner(header.name).caseless_ascii_equals("vary") {
				for item in Str.split_on(HeaderValue.inner(header.value), ",") {
					field = MediaSyntax.take_token(MediaSyntax.skip_ows(item.to_utf8()))
					if Str.from_utf8_lossy(field.token).caseless_ascii_equals("accept-encoding") and List.is_empty(MediaSyntax.skip_ows(field.rest)) {
						return headers
					}
				}
			}
		}
		List.append(headers, Http.ResponseHeader.{ name: Http.HeaderName.("vary"), value: "accept-encoding" })
	}

	## Combine all Accept-Encoding field lines before evaluating wildcard and explicit codings.
	field_value : List(Http.RequestHeader) -> Str
	field_value = |headers| {
		fields = List.keep_if(headers, |header| Http.HeaderName.inner(header.name) == "accept-encoding")
		match fields {
			[] => ""
			[one] => Str.from_utf8_lossy(one.value)
			_ => Str.join_with(List.map(fields, |header| Str.from_utf8_lossy(header.value)), ",")
		}
	}

	## The content codings a client accepts, from `Accept-Encoding`: those
	## listed without `q=0`. Identity is allowed unless explicitly excluded
	## or covered by a refusing wildcard.
	accepts : Str, Str -> Bool
	accepts = |header, coding| {
		var $explicit_refusal = Bool.False
		var $wildcard_accepted = Bool.False
		var $wildcard_refused = Bool.False
		for item in Str.split_on(header, ",") {
			parts = Str.split_on(item, ";")
			name = MediaSyntax.trim_ows((List.first(parts) ?? "").to_utf8()).with_ascii_lowercased()
			if name == coding or name == "*" {
				accepted = !List.any(List.drop_first(parts, 1), is_zero_quality)
				if name == coding {
					if accepted { return Bool.True }
					$explicit_refusal = Bool.True
				} else if accepted {
					$wildcard_accepted = Bool.True
				} else {
					$wildcard_refused = Bool.True
				}
			}
		}
		!$explicit_refusal and ($wildcard_accepted or (coding == "identity" and !$wildcard_refused))
	}
}

## Whether a parameter is `q=0`, `q=0.0`, or the like: not accepted.
is_zero_quality : Str -> Bool
is_zero_quality = |parameter| {
	compact = Str.replace_each(MediaSyntax.trim_ows(parameter.to_utf8()), " ", "").with_ascii_lowercased()
	if Str.starts_with(compact, "q=") {
		match Str.to_utf8(Str.drop_prefix(compact, "q=")) {
			['0'] => Bool.True
			['0', '.', .. as rest] => List.all(rest, |digit| digit == '0')
			_ => Bool.False
		}
	} else {
		Bool.False
	}
}

# Match whole tokens in any field line and preserve the original spelling and order.
expect {
	origin = Http.ResponseHeader.{ name: Http.HeaderName.("vary"), value: "Origin" }
	combined = Http.ResponseHeader.{ name: Http.HeaderName.("VaRy"), value: "Cookie,\tAccept-Encoding , User-Agent" }
	near = Http.ResponseHeader.{ name: Http.HeaderName.("vary"), value: "X-Accept-Encoding, Accept-Encoding-Extra" }
	other = Http.ResponseHeader.{ name: Http.HeaderName.("x-test"), value: "Accept-Encoding" }
	added = Http.ResponseHeader.{ name: Http.HeaderName.("vary"), value: "accept-encoding" }
	ContentCoding.vary_on_accept_encoding([origin, combined]) == [origin, combined]
		and ContentCoding.vary_on_accept_encoding([near, other]) == [near, other, added]
		and ContentCoding.vary_on_accept_encoding([added]) == [added]
}

# Only SP and HTAB can surround a field name. Non-breaking spaces must
# not suppress the addition of a valid Accept-Encoding token.
expect {
	added = Http.ResponseHeader.{ name: Http.HeaderName.("vary"), value: "accept-encoding" }
	leading = Http.ResponseHeader.{ name: Http.HeaderName.("vary"), value: "Origin,\u(A0)Accept-Encoding" }
	trailing = Http.ResponseHeader.{ name: Http.HeaderName.("vary"), value: "Accept-Encoding\u(A0), Origin" }
	ContentCoding.vary_on_accept_encoding([leading]) == [leading, added]
		and ContentCoding.vary_on_accept_encoding([trailing]) == [trailing, added]
}

expect ContentCoding.accepts("gzip, deflate, br", "br")
expect ContentCoding.accepts("gzip;q=0.5", "gzip")
expect !ContentCoding.accepts("br;q=0, gzip", "br")
expect !ContentCoding.accepts("gzip", "br")
expect !ContentCoding.accepts("br; Q=0.000", "br")
expect ContentCoding.accepts("br;q=0.001", "br")
expect ContentCoding.accepts("*", "br")
expect !ContentCoding.accepts("", "gzip")
expect ContentCoding.accepts(" \tgzip\t ;q=1", "gzip")
expect !ContentCoding.accepts("\u(A0)gzip", "gzip")
expect !ContentCoding.accepts("gzip\u(A0);q=1", "gzip")
expect !ContentCoding.accepts("gzip,\u(A0)identity, *;q=0", "identity")

# Explicit refusal wins over a wildcard, in either field-value order.
expect !ContentCoding.accepts("gzip;q=0, *;q=1", "gzip")
expect !ContentCoding.accepts("*;q=1, GZip;q=0.000", "gzip")
# Explicit acceptance wins over a refusing wildcard; absent codings use it.
expect ContentCoding.accepts("*;q=0, gzip;q=0.001", "gzip")
expect !ContentCoding.accepts("*;q=0", "gzip")
expect ContentCoding.accepts("br;q=0, *;q=1", "gzip")

# Any accepted occurrence counts within the explicit or wildcard entries.
expect ContentCoding.accepts("gzip;q=0, gzip", "gzip")
expect ContentCoding.accepts("gzip, gzip;q=0", "gzip")
expect ContentCoding.accepts("*, *;q=0", "br")
expect ContentCoding.accepts("*;q=0, *", "br")

# Identity is implicit unless refused. An explicit quality overrides the wildcard.
expect ContentCoding.accepts("", "identity")
expect ContentCoding.accepts("gzip", "identity")
expect !ContentCoding.accepts("gzip, identity;q=0", "identity")
expect !ContentCoding.accepts("gzip, *;q=0", "identity")
expect !ContentCoding.accepts("*, IDENTITY;q=0.000", "identity")
expect ContentCoding.accepts("*;q=0, identity;q=0.001", "identity")
