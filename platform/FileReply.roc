import Compression
import ContentCoding
import FileRoot
import HeaderValue
import HostFiles
import HostStream
import Http
import MediaSyntax
import Time

## Sends the file of a `Reply.file`, after the middleware. The host
## only opens files, tells their size and time, and sends a range of one;
## what the response is, from the request's headers, is decided here.
## Platform code only.
FileReply := [].{
	## Opens the file and sends it with `response`'s status and headers;
	## returns the response for the host to send, or the head of the one
	## already sent.
	## HTTP/1 can gzip a whole file dynamically. Both protocols can
	## serve a precompressed file.
	send! : Http.Request, Http.Response, { root : FileRoot, path : Str }, Try({ above_bytes : U64 }, [NotCompressible]), Str => Http.Response
	send! = |request, original, target, compression, route| {
		response = { ..original, headers: List.map(original.headers, trim_date) }
		root = target.root
		path = relative(target.path)
		answer = match HostFiles.open!(FileRoot.handle(root), path) {
			HostFiles.FileOpened.Opened(entry) =>
				if !entry.directory {
					Answered(file_answer!(request, response, root, path, entry, compression, route))
				} else if Str.ends_with(request.path, "/") {
					index = if path == "" or Str.ends_with(path, "/") { "${path}index.html" } else { "${path}/index.html" }
					match HostFiles.open!(FileRoot.handle(root), index) {
						HostFiles.FileOpened.Opened(index_entry) =>
							if index_entry.directory {
								Missing
							} else {
								Answered(file_answer!(request, response, root, index, index_entry, compression, route))
							}
						HostFiles.FileOpened.NotFound => Missing
						HostFiles.FileOpened.Failed => Broken
					}
				} else {
					# Relative links in the directory's page resolve under it.
					query = if List.is_empty(request.query) { "" } else { "?${Str.from_utf8_lossy(request.query)}" }
					# Only captures decode the separator. Static braces at route boundaries are escaped.
					base = if route.ends_with("}") and (request.path.ends_with("%2F") or request.path.ends_with("%2f")) {
						Str.from_utf8_lossy(request.path.to_utf8().drop_last(3))
					} else {
						request.path
					}
					Redirect("${base}/${query}")
				}
			HostFiles.FileOpened.NotFound => Missing
			HostFiles.FileOpened.Failed => Broken
		}
		HostFiles.close!({})
		match answer {
			Missing => { ..response, status: 404, body: Http.ResponseBody.Empty }
			Broken => { ..response, status: 500, body: Http.ResponseBody.Empty }
			Redirect(location) => { ..response, status: 301, headers: set_header(response.headers, "location", location), body: Http.ResponseBody.Empty }
			Answered(sent) => sent
		}
	}

	## The media type of a file, from its extension, for `content-type`.
	content_type : Str -> Str
	content_type = |path| {
		filename = match Str.split_last(path, "/") {
			Ok(split) => split.after
			Err(NotFound) => path
		}
		extension = match Str.split_last(filename, ".") {
			Ok(split) => split.after.with_ascii_lowercased()
			Err(_) => ""
		}
		match extension {
			"html" | "htm" => "text/html; charset=utf-8"
			"css" => "text/css; charset=utf-8"
			"js" | "mjs" => "text/javascript; charset=utf-8"
			"json" | "map" => "application/json"
			"txt" => "text/plain; charset=utf-8"
			"md" => "text/markdown; charset=utf-8"
			"csv" => "text/csv; charset=utf-8"
			"xml" => "application/xml"
			"svg" => "image/svg+xml"
			"png" => "image/png"
			"jpg" | "jpeg" => "image/jpeg"
			"gif" => "image/gif"
			"webp" => "image/webp"
			"avif" => "image/avif"
			"ico" => "image/x-icon"
			"woff" => "font/woff"
			"woff2" => "font/woff2"
			"ttf" => "font/ttf"
			"otf" => "font/otf"
			"pdf" => "application/pdf"
			"wasm" => "application/wasm"
			"mp4" => "video/mp4"
			"webm" => "video/webm"
			"mp3" => "audio/mpeg"
			"ogg" => "audio/ogg"
			"wav" => "audio/wav"
			"zip" => "application/zip"
			"gz" => "application/gzip"
			_ => "application/octet-stream"
		}
	}

	## A time as an HTTP date (IMF-fixdate), such as
	## `Sun, 06 Nov 1994 08:49:37 GMT`, from seconds since the Unix epoch.
	http_date : I64 -> Try(Str, [OutOfRange])
	http_date = |seconds| {
		if !representable_http_time(seconds) { return Err(OutOfRange) }
		# Count from 1900 so division gives a nonnegative time of day before 1970 too.
		since_1900 = seconds - first_http_second
		days = since_1900 // 86_400 + days_from_civil(1900, 1, 1)
		of_day = since_1900 % 86_400
		{ year, month, day } = civil_from_days(days)
		month_name = match List.get(month_names, (month - 1).to_u64_wrap()) {
			Ok(name) => name
			Err(_) => "Jan"
		}
		Ok("${weekday_name(days)}, ${two(day)} ${month_name} ${year.to_str()} ${two(of_day // 3600)}:${two((of_day % 3600) // 60)}:${two(of_day % 60)} GMT")
	}

	## Parse the canonical form after normalizing obsolete HTTP dates.
	parse_http_date : Str -> Try(I64, [Invalid])
	parse_http_date = |text| {
		if List.len(Str.to_utf8(text)) != 29 { return Err(Invalid) }
		(weekday, day_text, month_text, year_text, time) = match Str.split_on(text, " ") {
			[w, d, m, y, t, "GMT"] => (w, d, m, y, t)
			_ => return Err(Invalid)
		}
		(hour_text, minute_text, second_text) = match Str.split_on(time, ":") {
			[h, m, s] => (h, m, s)
			_ => return Err(Invalid)
		}
		day = date_number(day_text, 2)?
		month = match List.find_first_index(month_names, |name| name == month_text) {
			Ok(index) => index.to_i64_wrap() + 1
			Err(_) => return Err(Invalid)
		}
		year = date_number(year_text, 4)?
		hour = date_number(hour_text, 2)?
		minute = date_number(minute_text, 2)?
		second = date_number(second_text, 2)?
		if year < 1900 or day < 1 or day > 31 or hour > 23 or minute > 59 or second > 60 {
			return Err(Invalid)
		}
		days = days_from_civil(year, month, day)
		if civil_from_days(days).day != day or weekday != "${weekday_name(days)}," {
			return Err(Invalid)
		}
		# A positive UTC leap second can occur only at the end of a month.
		if second == 60 and (hour != 23 or minute != 59 or civil_from_days(days + 1).day != 1) {
			return Err(Invalid)
		}
		Ok(days * 86_400 + hour * 3600 + minute * 60 + second)
	}

	## A weak validator from a file's size and timestamps, and the content coding of
	## a precompressed one.
	etag : HostFiles.Entry, Str -> Str
	etag = |entry, coding| {
		suffix = if coding == "" {
			""
		} else {
			"-${coding}"
		}
		modified = "${hex(entry.modified_seconds.to_u64_wrap())}-${hex(entry.modified_nanoseconds.to_u64())}"
		changed = "${hex(entry.changed_seconds.to_u64_wrap())}-${hex(entry.changed_nanoseconds.to_u64())}"
		"W/\"${hex(entry.size)}-${modified}-${changed}${suffix}\""
	}

	## Whether a request with these validators already has the file: an
	## `If-None-Match` that names its ETag (compared weakly) or is `*`, or,
	## without one, an `If-Modified-Since` at or after its time.
	not_modified : { if_none_match : Try(Str, [Missing]), if_modified_since : Try(Str, [Missing]) }, Str, I64, U32 -> Bool
	not_modified = |conditions, tag, modified_seconds, modified_nanoseconds|
		match conditions.if_none_match {
			Ok(list) => matches_etag(list, tag)
			Err(Missing) =>
				match conditions.if_modified_since {
					Ok(date) =>
						match FileReply.parse_http_date(date) {
							Ok(since) => {
								at_boundary = modified_seconds == since and modified_nanoseconds == 0
								representable_http_time(modified_seconds) and (modified_seconds < since or at_boundary)
							}
							Err(Invalid) => Bool.False
						}
					Err(Missing) => Bool.False
				}
		}

	## The one byte range a `Range` header asks of a file of `size` bytes:
	## `Whole` for anything but a single satisfiable or unsatisfiable range of
	## bytes (several ranges, another unit, or a malformed header are served
	## whole), `Part` for the bytes to send, `Unsatisfiable` for 416.
	range : Str, U64 -> [Whole, Part({ start : U64, length : U64 }), Unsatisfiable]
	range = |header, size| {
		spec = match Str.split_first(header, "=") {
			Ok(parts) if parts.before.caseless_ascii_equals("bytes") => parts.after
			_ => return Whole
		}
		match Str.split_on(spec, "-") {
			["", suffix] =>
				match range_digits(suffix) {
					Ok(digits) =>
						if size == 0 or List.is_empty(digits) {
							Unsatisfiable
						} else {
							length = range_value(digits)
							taken = if length > size { size } else { length }
							Part({ start: size - taken, length: taken })
						}
					Err(_) => Whole
				}
			[first, last] => {
				start_digits = match range_digits(first) {
					Ok(value) => value
					Err(_) => return Whole
				}
				start = range_value(start_digits)
				limit = if last == "" {
					size
				} else {
					end_digits = match range_digits(last) {
						Ok(value) => value
						Err(_) => return Whole
					}
					if range_less(end_digits, start_digits) {
						return Whole
					}
					end = range_value(end_digits)
					if end >= size {
						size
					} else {
						end + 1
					}
				}
				if start >= size {
					Unsatisfiable
				} else {
					Part({ start, length: limit - start })
				}
			}
			_ => Whole
		}
	}
}

# Strip leading zeros so length and byte order give the numeric order at any precision.
range_digits : Str -> Try(List(U8), [Invalid])
range_digits = |text| {
	bytes = Str.to_utf8(text)
	if List.is_empty(bytes) or !List.all(bytes, |b| b >= '0' and b <= '9') { return Err(Invalid) }
	first = List.find_first_index(bytes, |b| b != '0') ?? List.len(bytes)
	Ok(List.drop_first(bytes, first))
}

range_less : List(U8), List(U8) -> Bool
range_less = |a, b| {
	if List.len(a) != List.len(b) { return List.len(a) < List.len(b) }
	var $index = 0
	for byte in a {
		other = List.get(b, $index) ?? '0'
		if byte != other { return byte < other }
		$index = $index + 1
	}
	Bool.False
}

# File sizes fit in U64. Larger positions can be clamped after ordering the endpoints.
range_value : List(U8) -> U64
range_value = |digits| {
	if List.is_empty(digits) { return 0 }
	U64.from_str(Str.from_utf8_lossy(digits)) ?? 18_446_744_073_709_551_615
}

## A file opened under the root, or the precompressed one the client takes:
## its response, sent or to send.
file_answer! : Http.Request, Http.Response, FileRoot, Str, HostFiles.Entry, Try({ above_bytes : U64 }, [NotCompressible]), Str => Http.Response
file_answer! = |request, response, root, path, entry, compression, route| {
	variants = FileRoot.precompressed(root)
	(chosen, coding) = if List.is_empty(variants) {
		(entry, "")
	} else {
		match choose_variant!(root, path, entry, variants, ContentCoding.field_value(request.headers)) {
			Ok(selected) => selected
			Err(status) => return variant_error_response(response, status)
		}
	}
	tag = FileReply.etag(chosen, coding)
	now = Time.Timestamp.to_unix_milliseconds(Time.now!({})) // 1000
	last_modified = modification_date(chosen.modified_seconds, now, response.headers)
	# Revalidation uses the selected file's metadata, including for precompressed files.
	kept = List.drop_if(
		response.headers,
		|header| {
			name = Http.HeaderName.inner(header.name)
			name.caseless_ascii_equals("etag") or name.caseless_ascii_equals("last-modified")
		},
	)
	base_headers = if List.is_empty(variants) {
		kept
	} else {
		ContentCoding.vary_on_accept_encoding(kept)
	}
	file_headers =
		with_content_type(base_headers, path)
		|> with_header("etag", tag)
		|> with_header("accept-ranges", "bytes")
	validated = match last_modified {
		Ok(date) => with_header(file_headers, "last-modified", date)
		Err(OutOfRange) => file_headers
	}
	headers = if coding == "" { validated } else { with_header(validated, "content-encoding", coding) }
	# Keep the selected file's metadata without starting a writer or reading file bytes.
	if ContentCoding.status_forbids_body(response.status) {
		return { ..response, headers, body: Http.ResponseBody.Empty }
	}
	range_field = single_header_value(request, "range")
	# Evaluate the representation before allowing a client to reuse its cached copy.
	planned = match compression {
		Ok(options) => {
			# Even repeated or ignored Range fields disable dynamic gzip.
			file = File({ size: chosen.size, range_requested: range_field != Err(Missing) })
			match Compression.plan(request, options, { ..response, headers }, file) {
				Ok(plan) => plan
				Err(NotAcceptable) => return Compression.not_acceptable({ ..response, headers: base_headers })
			}
		}
		Err(NotCompressible) => { headers, gzip: Bool.False, negotiated: Bool.False }
	}
	# A 304 keeps the validators and a 416 omits them. Both vary with the
	# negotiated representation even though neither sends file bytes.
	with_vary = |fields|
		if planned.negotiated and List.is_empty(variants) {
			ContentCoding.vary_on_accept_encoding(fields)
		} else {
			fields
		}
	method_has_body = request.method == Http.Method.GET or request.method == Http.Method.HEAD
	conditions = {
		if_none_match: if_none_match_value(request),
		if_modified_since: single_header_value(request, "if-modified-since").map_err(|_| Missing).map_ok(|date| canonical_date(date, now)),
	}
	if response.status == 200 and method_has_body and FileReply.not_modified(conditions, tag, chosen.modified_seconds, chosen.modified_nanoseconds) {
		return { ..response, status: 304, headers: with_vary(headers), body: Http.ResponseBody.Empty }
	}
	wanted = if response.status == 200 and request.method == Http.Method.GET and range_applies(request) {
		match range_field {
			Ok(value) => FileReply.range(value, chosen.size)
			Err(_) => Whole
		}
	} else {
		Whole
	}
	match wanted {
		Unsatisfiable => {
			..response,
			status: 416,
			headers: set_header(with_vary(base_headers), "content-range", "bytes */${chosen.size.to_str()}"),
			body: Http.ResponseBody.Empty,
		}
		Whole => stream!(request, { ..response, headers: planned.headers }, 0, chosen.size, planned.gzip, route)
		Part({ start, length }) => {
			partial = set_header(planned.headers, "content-range", "bytes ${start.to_str()}-${(start + length - 1).to_str()}/${chosen.size.to_str()}")
			stream!(request, { ..response, status: 206, headers: partial }, start, length, Bool.False, route)
		}
	}
}

## Opens the first precompressed file beside `path` the client accepts; the
## original, opened again, when there is none.
choose_variant! : FileRoot, Str, HostFiles.Entry, List({ suffix : Str, coding : Str }), Str => Try((HostFiles.Entry, Str), U16)
choose_variant! = |root, path, entry, variants, accepted| {
	var $tried = Bool.False
	for variant in variants {
		if ContentCoding.accepts(accepted, variant.coding) {
			$tried = Bool.True
			match HostFiles.open!(FileRoot.handle(root), "${path}${variant.suffix}") {
				HostFiles.FileOpened.Opened(found) =>
					if !found.directory {
						return Ok((found, variant.coding))
					}
				HostFiles.FileOpened.NotFound | HostFiles.FileOpened.Failed => {}
			}
		}
	}
	if $tried {
		# Opening a variant closed the original.
		reopened_original(HostFiles.open!(FileRoot.handle(root), path))
	} else {
		Ok((entry, ""))
	}
}

variant_error_response : Http.Response, U16 -> Http.Response
variant_error_response = |response, status|
	{ ..response, status, headers: ContentCoding.vary_on_accept_encoding(response.headers), body: Http.ResponseBody.Empty }

expect {
	base = Http.Response.{ status: 200, headers: with_header([], "vary", "origin"), body: Http.ResponseBody.Bytes([1]) }
	List.all([404, 500], |status| {
		failed = variant_error_response(base, status)
		empty = match failed.body {
			Http.ResponseBody.Empty => Bool.True
			_ => Bool.False
		}
		failed.status == status and empty and
			List.map(failed.headers, |h| (Http.HeaderName.inner(h.name), HeaderValue.inner(h.value))) == [("vary", "origin"), ("vary", "accept-encoding")]
	})
}

reopened_original : HostFiles.FileOpened -> Try((HostFiles.Entry, Str), U16)
reopened_original = |opened|
	match opened {
		HostFiles.FileOpened.Opened(entry) => if entry.directory { Err(404) } else { Ok((entry, "")) }
		HostFiles.FileOpened.NotFound => Err(404)
		HostFiles.FileOpened.Failed => Err(500)
	}

expect reopened_original(HostFiles.FileOpened.NotFound) == Err(404)
expect reopened_original(HostFiles.FileOpened.Failed) == Err(500)
expect reopened_original(HostFiles.FileOpened.Opened({ size: 0, modified_seconds: 1, modified_nanoseconds: 0, changed_seconds: 0, changed_nanoseconds: 0, directory: Bool.True })) == Err(404)
expect {
	entry = { size: 0, modified_seconds: 1, modified_nanoseconds: 0, changed_seconds: 0, changed_nanoseconds: 0, directory: Bool.False }
	reopened_original(HostFiles.FileOpened.Opened(entry)) == Ok((entry, ""))
}

## Sends `length` bytes of the open file from `start` as the body of
## `response`: the head with `Content-Length`, then the bytes, unless the
## request is `HEAD`. With `gzip`, the host compresses them as they go, and
## the length is not known in the head.
stream! : Http.Request, Http.Response, U64, U64, Bool, Str => Http.Response
stream! = |request, response, start, length, gzip, route| {
	head = { ..response, body: Http.ResponseBody.Empty }
	token = HostStream.start!(head, 0, [], Bool.False, if gzip { 18_446_744_073_709_551_615 } else { length }, gzip, route)
	if token != 0 and request.method != Http.Method.HEAD and length != 0 {
		_ = HostFiles.send!(token, start, length)
	}
	head
}

## Neither a weak ETag nor a whole-second file date can prove that
## partial responses belong to the same representation (RFC 9110 §13.1.5).
range_applies : Http.Request -> Bool
range_applies = |request|
	!List.any(request.headers, |header| Http.HeaderName.inner(header.name) == "if-range")

single_header_value : Http.Request, Str -> Try(Str, [Missing, Repeated])
single_header_value = |request, name|
	match List.keep_if(request.headers, |header| Http.HeaderName.inner(header.name) == name) {
		[] => Err(Missing)
		[one] => Ok(Str.from_utf8_lossy(one.value))
		_ => Err(Repeated)
	}

set_header = |headers, name, text| {
	kept = List.drop_if(headers, |field| Http.HeaderName.inner(field.name).caseless_ascii_equals(name))
	with_header(kept, name, text)
}

with_header : List(Http.ResponseHeader), Str, Str -> List(Http.ResponseHeader)
with_header = |headers, name, text|
	match HeaderValue.from_str(text) {
		Ok(value) => List.append(headers, Http.ResponseHeader.{ name: Http.HeaderName.(name), value })
		Err(CrlfInjection) => headers
	}

# Use the same field value for the validator cap and the wire. HTTP/2
# rejects field values with leading or trailing spaces or tabs.
trim_date : Http.ResponseHeader -> Http.ResponseHeader
trim_date = |field| {
	if !Http.HeaderName.inner(field.name).caseless_ascii_equals("date") {
		return field
	}
	value = HeaderValue.from_str(MediaSyntax.trim_ows(HeaderValue.inner(field.value).to_utf8())) ?? field.value
	{ ..field, value }
}

# An explicit Date may have been sampled before the file was opened.
modification_date = |modified, now, headers| {
	var $limit = now
	for header in headers {
		if Http.HeaderName.inner(header.name).caseless_ascii_equals("date") {
			date = canonical_date(HeaderValue.inner(header.value), now)
			sent = FileReply.parse_http_date(date) ?? now
			if sent < $limit { $limit = sent }
		}
	}
	FileReply.http_date(if modified > $limit { $limit } else { modified })
}

expect {
	headers = [Http.ResponseHeader.{ name: Http.HeaderName.("Date"), value: "Thu, 01 Jan 1970 00:00:01 GMT" }]
	modification_date(0, 3, headers) == FileReply.http_date(0)
		and modification_date(1, 3, headers) == FileReply.http_date(1)
		and modification_date(2, 3, headers) == FileReply.http_date(1)
		and modification_date(2, 3, []) == FileReply.http_date(2)
}

expect {
	headers = [Http.ResponseHeader.{ name: Http.HeaderName.("date"), value: "\t Thu, 01 Jan 1970 00:00:01 GMT \t" }]
	modification_date(2, 3, List.map(headers, trim_date)) == FileReply.http_date(1)
}

# RFC 9110 §5.6.7. Keep validation of the calendar and weekday in one place.
canonical_date : Str, I64 -> Str
canonical_date = |text, now| match text.split_on(" ") {
	[w, m, "", d, t, y] if d.to_utf8().len() == 1 and w.to_utf8().len() == 3 => "${w}, 0${d} ${m} ${y} ${t} GMT"
	[w, m, d, t, y] if d.to_utf8().len() == 2 and w.to_utf8().len() == 3 => "${w}, ${d} ${m} ${y} ${t} GMT"
	[w, date, t, "GMT"] => {
		names = ["Sunday,", "Monday,", "Tuesday,", "Wednesday,", "Thursday,", "Friday,", "Saturday,"]
		if !names.contains(w) { return text }
		short = Str.from_utf8_lossy(w.to_utf8().take_first(3))
		(d, m, yy) = match date.split_on("-") {
			[day, month, year] => (day, month, date_number(year, 2) ?? return text)
			_ => return text
		}
		today = civil_from_days(now // 86400)
		limit = today.year + 50
		candidate = limit // 100 * 100 + yy
		month = (month_names.find_first_index(|name| name == m) ?? return text).to_i64_wrap() + 1
		day = date_number(d, 2) ?? return text
		later = month > today.month or (month == today.month and (day > today.day or (day == today.day and later_time(t, now))))
		year = if candidate > limit or (candidate == limit and later) { candidate - 100 } else { candidate }
		"${short}, ${d} ${m} ${year.to_str()} ${t} GMT"
	}
	_ => text
}

later_time = |time, now| match time.split_on(":") {
	[h, m, s] => (date_number(h, 2) ?? 0) * 3600 + (date_number(m, 2) ?? 0) * 60 + (date_number(s, 2) ?? 0) > now % 86400
	_ => Bool.False
}

# Exactly fifty years ahead is still in the future century.
expect canonical_date("Thursday, 01-Jan-20 00:00:01 GMT", 0) == "Thu, 01 Jan 1920 00:00:01 GMT"
expect canonical_date("Wednesday, 01-Jan-20 00:00:00 GMT", 0) == "Wed, 01 Jan 2020 00:00:00 GMT"
expect canonical_date("Tuesday, 31-Dec-19 23:59:59 GMT", 0) == "Tue, 31 Dec 2019 23:59:59 GMT"
expect canonical_date("Sunday, 06-Nov-94 08:49:37 GMT", 1700000000) == "Sun, 06 Nov 1994 08:49:37 GMT"
expect canonical_date("Sun Nov  6 08:49:37 1994", 1700000000) == "Sun, 06 Nov 1994 08:49:37 GMT"

first_http_second : I64
first_http_second = -2_208_988_800

# The parser accepts four-digit years starting at 1900.
representable_http_time : I64 -> Bool
representable_http_time = |seconds| seconds >= first_http_second and seconds <= 253_402_300_799

month_names : List(Str)
month_names = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]

## Year, month, and day of a count of days since 1970-01-01 (Howard
## Hinnant's `civil_from_days`).
civil_from_days : I64 -> { year : I64, month : I64, day : I64 }
civil_from_days = |days| {
	shifted = days + 719_468
	era = (if shifted >= 0 { shifted } else { shifted - 146_096 }) // 146_097
	day_of_era = shifted - era * 146_097
	year_of_era = (day_of_era - day_of_era // 1460 + day_of_era // 36_524 - day_of_era // 146_096) // 365
	day_of_year = day_of_era - (365 * year_of_era + year_of_era // 4 - year_of_era // 100)
	month_index = (5 * day_of_year + 2) // 153
	day = day_of_year - (153 * month_index + 2) // 5 + 1
	month = if month_index < 10 { month_index + 3 } else { month_index - 9 }
	year = year_of_era + era * 400 + (if month <= 2 { 1 } else { 0 })
	{ year, month, day }
}

## Days since 1970-01-01 of a date (Howard Hinnant's `days_from_civil`).
days_from_civil : I64, I64, I64 -> I64
days_from_civil = |year, month, day| {
	shifted_year = if month <= 2 { year - 1 } else { year }
	era = (if shifted_year >= 0 { shifted_year } else { shifted_year - 399 }) // 400
	year_of_era = shifted_year - era * 400
	day_of_year = (153 * (if month > 2 { month - 3 } else { month + 9 }) + 2) // 5 + day - 1
	day_of_era = year_of_era * 365 + year_of_era // 4 - year_of_era // 100 + day_of_year
	era * 146_097 + day_of_era - 719_468
}

# Epoch day zero is Thursday (index 4). Adding a full week keeps pre-epoch remainders positive.
weekday_name : I64 -> Str
weekday_name = |days|
	match ((days % 7) + 11) % 7 {
		0 => "Sun"
		1 => "Mon"
		2 => "Tue"
		3 => "Wed"
		4 => "Thu"
		5 => "Fri"
		_ => "Sat"
	}

date_number : Str, U64 -> Try(I64, [Invalid])
date_number = |text, width| {
	digits = Str.to_utf8(text)
	if List.len(digits) != width or !List.all(digits, |digit| digit >= '0' and digit <= '9') { return Err(Invalid) }
	match I64.from_str(text) {
		Ok(value) => Ok(value)
		Err(_) => Err(Invalid)
	}
}

two : I64 -> Str
two = |value| if value < 10 { "0${value.to_str()}" } else { value.to_str() }

hex : U64 -> Str
hex = |value| {
	digits = "0123456789abcdef".to_utf8()
	var $rest = value
	var $text = []
	while $rest >= 16 {
		$text = List.prepend($text, List.get(digits, $rest % 16) ?? '0')
		$rest = $rest // 16
	}
	Str.from_utf8_lossy(List.prepend($text, List.get(digits, $rest) ?? '0'))
}

if_none_match_value : Http.Request -> Try(Str, [Missing])
if_none_match_value = |request| {
	fields = List.keep_if(request.headers, |h| Http.HeaderName.inner(h.name) == "if-none-match")
	match fields {
		[] => Err(Missing)
		[one] => Ok(Str.from_utf8_lossy(one.value))
		_ => Ok(Str.join_with(List.map(fields, |h| Str.from_utf8_lossy(h.value)), ","))
	}
}

matches_etag : Str, Str -> Bool
matches_etag = |value, tag| {
	bytes = Str.to_utf8(value)
	expected = Str.to_utf8(Str.drop_prefix(tag, "W/"))
	var $pos = 0
	var $matched = Bool.False
	while $pos < List.len(bytes) {
		match List.get(bytes, $pos) {
			Ok(' ') | Ok('\t') | Ok(',') => { $pos = $pos + 1 }
			Ok('*') => {
				# A wildcard must be the entire field value, apart from optional whitespace.
				return List.all(bytes.take_first($pos), etag_space) and List.all(bytes.drop_first($pos + 1), etag_space)
			}
			_ => {
				if List.get(bytes, $pos) == Ok('W') and List.get(bytes, $pos + 1) == Ok('/') { $pos = $pos + 2 }
				start = $pos
				if List.get(bytes, $pos) != Ok('"') { return Bool.False }
				$pos = $pos + 1
				while List.get(bytes, $pos) != Ok('"') {
					byte = List.get(bytes, $pos) ?? 0
					if byte < 0x21 or byte == 0x7f { return Bool.False }
					$pos = $pos + 1
				}
				$pos = $pos + 1
				if bytes.sublist({ start, len: $pos - start }) == expected { $matched = Bool.True }
				while etag_space(List.get(bytes, $pos) ?? 0) { $pos = $pos + 1 }
				if $pos < List.len(bytes) and List.get(bytes, $pos) != Ok(',') { return Bool.False }
			}
		}
	}
	$matched
}

etag_space : U8 -> Bool
etag_space = |byte| byte == ' ' or byte == '\t'

## A path under the root: leading slashes, as in a URL path, are dropped.
relative : Str -> Str
relative = |path| {
	var $rest = path
	while Str.starts_with($rest, "/") {
		$rest = Str.drop_prefix($rest, "/")
	}
	$rest
}

## Keeps a `content-type` the app set; otherwise adds the file's.
with_content_type : List(Http.ResponseHeader), Str -> List(Http.ResponseHeader)
with_content_type = |headers, path|
	if List.any(headers, |header| Http.HeaderName.inner(header.name).caseless_ascii_equals("content-type")) {
		headers
	} else {
		with_header(headers, "content-type", FileReply.content_type(path))
	}

expect FileReply.content_type("index.html") == "text/html; charset=utf-8"
expect FileReply.content_type("app/main.JS") == "text/javascript; charset=utf-8"
expect FileReply.content_type("archive.tar.GZ") == "application/gzip"
expect FileReply.content_type(".html") == "text/html; charset=utf-8"
expect FileReply.content_type("app.js.") == "application/octet-stream"
expect FileReply.content_type("app.js/") == "application/octet-stream"
expect FileReply.content_type("README") == "application/octet-stream"
expect FileReply.content_type(".config/settings") == "application/octet-stream"
expect FileReply.content_type("a.b/c") == "application/octet-stream"
expect relative("//a/b.txt") == "a/b.txt"

expect FileReply.http_date(-2_208_988_801) == Err(OutOfRange)
expect FileReply.http_date(-2_208_988_800) == Ok("Mon, 01 Jan 1900 00:00:00 GMT")
expect FileReply.http_date(-2_208_988_799) == Ok("Mon, 01 Jan 1900 00:00:01 GMT")
expect FileReply.http_date(-1) == Ok("Wed, 31 Dec 1969 23:59:59 GMT")
expect FileReply.http_date(253_402_300_798) == Ok("Fri, 31 Dec 9999 23:59:58 GMT")
expect FileReply.http_date(253_402_300_799) == Ok("Fri, 31 Dec 9999 23:59:59 GMT")
expect FileReply.http_date(253_402_300_800) == Err(OutOfRange)
expect FileReply.http_date(784_111_777) == Ok("Sun, 06 Nov 1994 08:49:37 GMT")
expect FileReply.http_date(0) == Ok("Thu, 01 Jan 1970 00:00:00 GMT")
expect FileReply.http_date(951_782_400) == Ok("Tue, 29 Feb 2000 00:00:00 GMT")
expect FileReply.parse_http_date("Sun, 06 Nov 1994 08:49:37 GMT") == Ok(784_111_777)
expect FileReply.parse_http_date("Tue, 29 Feb 2000 00:00:00 GMT") == Ok(951_782_400)
expect FileReply.parse_http_date("Sunday, 06-Nov-94 08:49:37 GMT") == Err(Invalid)
expect FileReply.parse_http_date("Sun; 06 Nov 1994 08:49:37 GMT") == Err(Invalid)
expect FileReply.parse_http_date("Sun, 06 Nov 1994 08-49:37 GMT") == Err(Invalid)
expect FileReply.parse_http_date("Mon, 06 Nov 1994 08:49:37 GMT") == Err(Invalid)
expect FileReply.parse_http_date("Sun, +6 Nov 1994 08:49:37 GMT") == Err(Invalid)
expect FileReply.parse_http_date("Thu, 29 Feb 1900 00:00:00 GMT") == Err(Invalid)
expect FileReply.parse_http_date("Mon, 31 Apr 2000 00:00:00 GMT") == Err(Invalid)
expect FileReply.parse_http_date("Wed, 28 Feb 1900 00:00:00 GMT") == Ok(-2_203_977_600)
expect FileReply.parse_http_date("Wed, 01 Mar 2000 00:00:00 GMT") == Ok(951_868_800)
expect FileReply.parse_http_date("Sun, 31 Dec 1899 23:59:59 GMT") == Err(Invalid)
expect FileReply.parse_http_date("Mon, 01 Jan 1900 00:00:00 GMT") == Ok(-2_208_988_800)
expect FileReply.parse_http_date("Tue, 01 Jan 1901 00:00:00 GMT") == Ok(-2_177_452_800)
expect FileReply.parse_http_date("Fri, 30 Dec 2016 23:59:60 GMT") == Err(Invalid)
expect FileReply.parse_http_date("Sat, 31 Dec 2016 22:59:60 GMT") == Err(Invalid)
expect FileReply.parse_http_date("Sat, 31 Dec 2016 23:58:60 GMT") == Err(Invalid)
expect FileReply.parse_http_date("Sat, 31 Dec 2016 23:59:59 GMT") == Ok(1_483_228_799)
expect FileReply.parse_http_date("Sat, 31 Dec 2016 23:59:60 GMT") == Ok(1_483_228_800)
expect FileReply.parse_http_date("Sat, 31 Dec 2016 23:59:61 GMT") == Err(Invalid)
expect FileReply.parse_http_date("Wed, 31 Dec 1969 23:59:59 GMT") == Ok(-1)
expect FileReply.parse_http_date(FileReply.http_date(1_798_765_432) ?? "") == Ok(1_798_765_432)

expect FileReply.etag({ size: 255, modified_seconds: 16, modified_nanoseconds: 1, changed_seconds: 17, changed_nanoseconds: 2, directory: Bool.False }, "") == "W/\"ff-10-1-11-2\""
expect FileReply.etag({ size: 0, modified_seconds: 0, modified_nanoseconds: 0, changed_seconds: 0, changed_nanoseconds: 0, directory: Bool.False }, "br") == "W/\"0-0-0-0-0-br\""

expect {
	conditions = { if_none_match: Ok("\"x\", W/\"ff-10\""), if_modified_since: Err(Missing) }
	FileReply.not_modified(conditions, "W/\"ff-10\"", 16, 0)
}
expect FileReply.not_modified({ if_none_match: Ok("*"), if_modified_since: Err(Missing) }, "W/\"a\"", 0, 0)
expect !FileReply.not_modified({ if_none_match: Ok("\"x,*,y\""), if_modified_since: Err(Missing) }, "W/\"a\"", 0, 0)
expect !FileReply.not_modified({ if_none_match: Ok("\"a\", *"), if_modified_since: Err(Missing) }, "W/\"a\"", 0, 0)
expect !FileReply.not_modified({ if_none_match: Ok("\"a\", broken"), if_modified_since: Err(Missing) }, "W/\"a\"", 0, 0)
expect matches_etag(" , W/\"a,b\",\t", "\"a,b\"")
expect matches_etag(" \t* ", "W/\"a\"")
expect !matches_etag("\"a\"\"b\"", "W/\"a\"")
expect !matches_etag("\"a", "W/\"a\"")
# If-None-Match wins over If-Modified-Since.
expect !FileReply.not_modified({ if_none_match: Ok("\"other\""), if_modified_since: Ok("Sun, 06 Nov 1994 08:49:37 GMT") }, "W/\"a\"", 0, 0)
# One nanosecond before, at, and after the whole-second HTTP date.
expect {
	conditions = { if_none_match: Err(Missing), if_modified_since: Ok("Sun, 06 Nov 1994 08:49:37 GMT") }
	FileReply.not_modified(conditions, "W/\"a\"", 784_111_776, 999_999_999)
	and FileReply.not_modified(conditions, "W/\"a\"", 784_111_777, 0)
	and !FileReply.not_modified(conditions, "W/\"a\"", 784_111_777, 1)
	and !FileReply.not_modified(conditions, "W/\"a\"", 784_111_778, 0)
}
expect {
	conditions = { if_none_match: Err(Missing), if_modified_since: Ok("Mon, 01 Jan 1900 00:00:00 GMT") }
	!FileReply.not_modified(conditions, "W/\"a\"", -2_208_988_801, 0)
}
expect {
	conditions = { if_none_match: Ok("\"a\""), if_modified_since: Ok("Mon, 01 Jan 1900 00:00:00 GMT") }
	FileReply.not_modified(conditions, "W/\"a\"", -2_208_988_801, 0)
}
expect !FileReply.not_modified({ if_none_match: Err(Missing), if_modified_since: Ok("yesterday") }, "W/\"a\"", 0, 0)

expect FileReply.range("bytes=0-9", 100) == Part({ start: 0, length: 10 })
expect FileReply.range("ByTeS=0-9", 100) == Part({ start: 0, length: 10 })
expect FileReply.range("BYTES=100-", 100) == Unsatisfiable
expect FileReply.range("Bytes =0-9", 100) == Whole
expect FileReply.range("Bytes==0-9", 100) == Whole
expect FileReply.range("bytes=90-", 100) == Part({ start: 90, length: 10 })
expect FileReply.range("bytes=-10", 100) == Part({ start: 90, length: 10 })
expect FileReply.range("bytes=-500", 100) == Part({ start: 0, length: 100 })
expect FileReply.range("bytes=50-500", 100) == Part({ start: 50, length: 50 })
# Validate an explicit end even when the start is at or beyond EOF.
expect FileReply.range("bytes=99-x", 100) == Whole
expect FileReply.range("bytes=100-x", 100) == Whole
expect FileReply.range("bytes=101-x", 100) == Whole
expect FileReply.range("bytes=100-99", 100) == Whole
expect FileReply.range("bytes=100-100", 100) == Unsatisfiable
# The transport removes field OWS. Unicode spaces are part of the value.
expect FileReply.range("\u(A0)bytes=0-1", 5) == Whole
expect FileReply.range("bytes=0-1\u(A0)", 5) == Whole
expect FileReply.range("bytes=5-\u(A0)", 5) == Whole
expect FileReply.range("bytes= 0-1", 5) == Whole
expect FileReply.range("bytes=18446744073709551614-18446744073709551615", 18_446_744_073_709_551_615) == Part({ start: 18_446_744_073_709_551_614, length: 1 })
expect FileReply.range("bytes=0-+1", 5) == Whole
expect FileReply.range("bytes=5-0x10", 5) == Whole
expect FileReply.range("bytes=1_0-", 5) == Whole
expect FileReply.range("bytes=-+1", 5) == Whole
expect FileReply.range("bytes=0002-0003", 5) == Part({ start: 2, length: 2 })
expect FileReply.range("bytes=5-18446744073709551616", 5) == Unsatisfiable
expect FileReply.range("bytes=1-18446744073709551616", 5) == Part({ start: 1, length: 4 })
expect FileReply.range("bytes=-18446744073709551616", 5) == Part({ start: 0, length: 5 })
expect FileReply.range("bytes=18446744073709551617-18446744073709551616", 5) == Whole
expect FileReply.range("bytes=018446744073709551616-18446744073709551617", 5) == Unsatisfiable
expect FileReply.range("bytes=0-0", 0) == Unsatisfiable
expect FileReply.range("bytes=100-", 100) == Unsatisfiable
expect FileReply.range("bytes=-0", 100) == Unsatisfiable
expect FileReply.range("bytes=0-1,5-6", 100) == Whole
expect FileReply.range("items=0-1", 100) == Whole
expect FileReply.range("bytes=9-1", 100) == Whole
expect FileReply.range("bytes=x-1", 100) == Whole

