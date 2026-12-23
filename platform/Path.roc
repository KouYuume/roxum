import PercentEncoding
import RoutePattern

## A route's pattern as a value, for registering the route and building links to
## it from one place:
##
## ```roc
## article = Path.new("/articles/{id}")
##
## Router.route(router, Path.pattern(article), MethodRouter.get(show))
## link = Path.url(article, { id: 42.U64 })   # Ok("/articles/42")
## ```
Path :: Str.{
	## Makes a path from `pattern`, written as for `Router.route`. Crashes on a
	## malformed one, which at the top level fails when the app is built.
	## Use a slash-prefixed pattern with unique parameter names and any
	## catch-all at the end. A link cannot contain consecutive slashes
	## or encoded dot segments that URL resolution would remove.
	## Write a literal percent sign as `%25`. Every escape must have two
	## hexadecimal digits. A segment that decodes to invalid UTF-8 must
	## already be fully encoded because the router matches it verbatim.
	## The OPTIONS target `*` is not a path.
	new : Str -> Path
	new = |text|
		match link_pattern(text) {
			Ok(_) => Path.(text)
			Err(_) => crash "roxum Path: invalid route pattern `${text}`"
		}

	## The original pattern, for `Router.route`.
	pattern : Path -> Str
	pattern = |Path.(text)| text

	## The path with each parameter filled in from the record `params`.
	## Static segments keep existing escapes and encode characters such as
	## `?` and `#` as path data. Fields hold a `Str`, an integer, a `Dec`, or
	## a `Bool`. A nested record is invalid at its outer field. Values are
	## percent-encoded, so one cannot add a segment.
	## The slashes of a `{*rest}` value separate segments.
	## Fails for a parameter with no value (`MissingParam`), a
	## value for no parameter (`UnknownParam`), or a value the router would refuse:
	## an empty value, NUL, a leading or repeated slash, or a `.` or `..` segment
	## (`InvalidValue`). A single trailing slash is allowed.
	url : Path, params -> Try(Str, [MissingParam(Str), UnknownParam(Str), InvalidValue(Str)])
		where [params.encoder_for : Path.Format -> (params, Path.Values -> Try(Path.Values, []))]
	url = |path, params| {
		Shape : params
		encode_params = Shape.encoder_for(Path.Format.Default)
		Ok(encoded) = encode_params(params, Path.Values.{ field: "", entries: [] })
		fill(path, encoded.entries)
	}

	## The record's fields as text, so far.
	Values := { field : Str, entries : List((Str, Str)) }

	## The format that reads a record of values for `url`.
	Format := [Default].{
		rename_field : Path.Format, Str -> Str
		rename_field = |_, name| name

		encode_record : Path.Values, U64, (Path.Values, (Path.Values, Str, (Path.Values -> Try(Path.Values, [])) -> Try(Path.Values, [])) -> Try(Path.Values, [])) -> Try(Path.Values, [])
		encode_record = |state, _, write_fields|
			if Str.is_empty(state.field) {
				write_fields(state, |fields, name, write_value| write_value({ ..fields, field: name }))
			} else {
				# An empty value is invalid for every parameter. Keep the outer
				# name so a nested field can never supply another parameter.
				Path.Format.encode_str("", state)
			}

		encode_str : Str, Path.Values -> Try(Path.Values, [])
		encode_str = |value, state| Ok({ ..state, entries: List.append(state.entries, (state.field, value)) })

		encode_bool : Bool, Path.Values -> Try(Path.Values, [])
		encode_bool = |value, state| Path.Format.encode_str(if value { "true" } else { "false" }, state)

		encode_dec : Dec, Path.Values -> Try(Path.Values, [])
		encode_dec = |value, state| Path.Format.encode_str(value.to_str(), state)

		encode_u8 : U8, Path.Values -> Try(Path.Values, [])
		encode_u8 = |value, state| Path.Format.encode_str(value.to_str(), state)

		encode_i8 : I8, Path.Values -> Try(Path.Values, [])
		encode_i8 = |value, state| Path.Format.encode_str(value.to_str(), state)

		encode_u16 : U16, Path.Values -> Try(Path.Values, [])
		encode_u16 = |value, state| Path.Format.encode_str(value.to_str(), state)

		encode_i16 : I16, Path.Values -> Try(Path.Values, [])
		encode_i16 = |value, state| Path.Format.encode_str(value.to_str(), state)

		encode_u32 : U32, Path.Values -> Try(Path.Values, [])
		encode_u32 = |value, state| Path.Format.encode_str(value.to_str(), state)

		encode_i32 : I32, Path.Values -> Try(Path.Values, [])
		encode_i32 = |value, state| Path.Format.encode_str(value.to_str(), state)

		encode_u64 : U64, Path.Values -> Try(Path.Values, [])
		encode_u64 = |value, state| Path.Format.encode_str(value.to_str(), state)

		encode_i64 : I64, Path.Values -> Try(Path.Values, [])
		encode_i64 = |value, state| Path.Format.encode_str(value.to_str(), state)

		encode_u128 : U128, Path.Values -> Try(Path.Values, [])
		encode_u128 = |value, state| Path.Format.encode_str(value.to_str(), state)

		encode_i128 : I128, Path.Values -> Try(Path.Values, [])
		encode_i128 = |value, state| Path.Format.encode_str(value.to_str(), state)
	}
}

# The HTTP host rejects empty segments before routing. A link beginning
# with two slashes would also be interpreted as a reference to another host.
link_pattern = |text| {
	if Str.contains(text, "//") {
		return Err(InvalidPattern(text))
	}
	parsed = RoutePattern.parse(text)?
	if !List.all(parsed.parts, linkable) {
		return Err(InvalidPattern(text))
	}
	Ok(parsed)
}

linkable = |part|
	match part {
		Param(_) | Rest(_) => Bool.True
		Literal(value) =>
			match PercentEncoding.decode(value) {
				Ok(decoded) => decoded != "." and decoded != ".."
				# The router falls back to exact spelling for this segment.
				Err(InvalidUtf8) => PercentEncoding.encode_literal(value) == value
				Err(InvalidHex) | Err(InvalidPercentEncoding) => Bool.False
			}
	}

fill : Path, List((Str, Str)) -> Try(Str, [MissingParam(Str), UnknownParam(Str), InvalidValue(Str)])
fill = |path, values| {
	text = Path.pattern(path)
	parsed = match RoutePattern.parse(text) {
		Ok(found) => found
		Err(_) => crash "roxum Path: invalid route pattern `${text}`"
	}
	for (name, _) in values {
		if !List.contains(parsed.names, name) { return Err(UnknownParam(name)) }
	}
	var $built = ""
	for part in parsed.parts {
		piece = match part {
			Literal(value) => PercentEncoding.encode_literal(value)
			Param(name) | Rest(name) => {
				value = value_of(values, name)?
				if !RoutePattern.is_safe_param(value) { return Err(InvalidValue(name)) }
				if part == Rest(name) {
					Str.join_with(List.map(Str.split_on(value, "/"), PercentEncoding.encode), "/")
				} else {
					PercentEncoding.encode(value)
				}
			}
		}
		$built = "${$built}/${piece}"
	}
	Ok($built)
}

value_of = |values, name|
	match List.find_first(values, |(key, _)| key == name) {
		Ok((_, value)) => Ok(value)
		Err(_) => Err(MissingParam(name))
	}

article = Path.new("/articles/{id}")

expect Path.pattern(article) == "/articles/{id}"
expect Path.url(article, { id: "42" }) == Ok("/articles/42")
# A value of any type that is a path segment, across the integer types' ends.
expect Path.url(article, { id: 42.U64 }) == Ok("/articles/42")
expect Path.url(article, { id: 0.U8 }) == Ok("/articles/0")
expect Path.url(article, { id: -1.I64 }) == Ok("/articles/-1")
expect Path.url(article, { id: 340282366920938463463374607431768211455.U128 }) == Ok("/articles/340282366920938463463374607431768211455")
expect Path.url(article, { id: 1.5.Dec }) == Ok("/articles/1.5")
expect Path.url(article, { id: Bool.True }) == Ok("/articles/true")
# A value cannot add a segment or leave the path.
expect Path.url(article, { id: "a/b c" }) == Ok("/articles/a%2Fb%20c")
expect Path.url(article, { id: "鵬" }) == Ok("/articles/%E9%B5%AC")
expect Path.url(article, {}) == Err(MissingParam("id"))
expect Path.url(article, { idd: "1" }) == Err(UnknownParam("idd"))
expect Path.url(article, { id: "1", other: "2" }) == Err(UnknownParam("other"))
expect Path.url(article, { id: "" }) == Err(InvalidValue("id"))
expect Path.url(article, { id: "." }) == Err(InvalidValue("id"))
expect Path.url(article, { id: ".." }) == Err(InvalidValue("id"))
# A value that is not in a record has no name.
expect Path.url(article, "1") == Err(UnknownParam(""))
# A record inside a field cannot capture a parameter, even with the same name.
expect Path.url(article, { id: { nested: "1" } }) == Err(InvalidValue("id"))
expect Path.url(article, { id: { id: "1" } }) == Err(InvalidValue("id"))
expect Path.url(article, { id: {} }) == Err(InvalidValue("id"))
expect Path.url(article, { author: { id: "1" } }) == Err(UnknownParam("author"))
expect Path.url(article, { id: "2", author: { id: "1" } }) == Err(UnknownParam("author"))
expect Path.url(article, { id: "2", user: { id: "1" } }) == Err(UnknownParam("user"))
expect Path.url(article, { id: "2", author: {} }) == Err(UnknownParam("author"))
expect Path.url(Path.new("/"), {}) == Ok("/")
expect Path.url(Path.new("/users/"), {}) == Ok("/users/")
expect Path.url(Path.new("/orgs/{org}/users/{id}"), { id: 2.U64, org: "a" }) == Ok("/orgs/a/users/2")
expect Path.url(Path.new("/files/{*rest}"), { rest: "a b/c" }) == Ok("/files/a%20b/c")
expect Path.url(Path.new("/files/{*rest}"), { rest: "a/../b" }) == Err(InvalidValue("rest"))

# Check the decoded value before encoding slashes or splitting a catch-all.
expect Path.url(article, { id: "/a" }) == Err(InvalidValue("id"))
expect Path.url(article, { id: "a/./b" }) == Err(InvalidValue("id"))
expect Path.url(article, { id: "a/.." }) == Err(InvalidValue("id"))
expect Path.url(article, { id: "a\u(0)" }) == Err(InvalidValue("id"))
expect Path.url(article, { id: "a/" }) == Ok("/articles/a%2F")
expect Path.url(article, { id: "a//" }) == Err(InvalidValue("id"))
expect Path.url(Path.new("/files/{*rest}"), { rest: "" }) == Err(InvalidValue("rest"))
expect Path.url(Path.new("/files/{*rest}"), { rest: "a//b" }) == Err(InvalidValue("rest"))
expect Path.url(Path.new("/files/{*rest}"), { rest: "a/b/" }) == Ok("/files/a/b/")
expect Path.url(Path.new("/%61/{id}/"), { id: 1.U8 }) == Ok("/%61/1/")

# A literal is one path segment, even when it contains URL delimiters.
docs = Path.new("/docs/a?b/{id}")
expect Path.pattern(docs) == "/docs/a?b/{id}"
expect Path.url(docs, { id: 42.U64 }) == Ok("/docs/a%3Fb/42")
expect Path.url(Path.new("/a#b/鵬 x"), {}) == Ok("/a%23b/%E9%B5%AC%20x")
expect Path.url(Path.new("/[x]\\y/\u(0)\t"), {}) == Ok("/%5Bx%5D%5Cy/%00%09")
# Keep valid segment punctuation and the original spelling of escapes.
expect Path.url(Path.new("/!$&'()*+,;=:@-._~"), {}) == Ok("/!$&'()*+,;=:@-._~")
expect Path.url(Path.new("/%2f%25%3F?/{id}"), { id: "%2f?" }) == Ok("/%2f%25%3F%3F/%252f%3F")
expect Path.url(Path.new("/%ff/?"), {}) == Ok("/%ff/%3F")
expect Path.url(Path.new("/%FF%3F"), {}) == Ok("/%FF%3F")

# Incomplete escapes and non-hex digits cannot appear in an HTTP target.
expect List.all(["/%", "/%2", "/%2G", "/%GG/{id}", "/%20%/"], |pattern|
	link_pattern(pattern) == Err(InvalidPattern(pattern)))
# The router compares an invalid UTF-8 segment verbatim, so it cannot be rewritten.
expect link_pattern("/%FF?") == Err(InvalidPattern("/%FF?"))

# Only the root and a single trailing slash may have an empty segment.
expect List.all(["//docs/{id}", "/docs//{id}", "/docs/{id}//"], |pattern|
	link_pattern(pattern) == Err(InvalidPattern(pattern)))

# URL resolution removes dot segments even when their dots are escaped.
expect List.all(["/%2e", "/a/%2E%2e/b", "/.%2e", "/%2E."], |pattern|
	link_pattern(pattern) == Err(InvalidPattern(pattern)))
expect Path.url(Path.new("/%2e%2e%2e/%252e"), {}) == Ok("/%2e%2e%2e/%252e")
