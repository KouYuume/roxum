## Shared by route registration and link generation. Keep literal segments
## in their original spelling so only the router normalizes them for matching.
RoutePattern :: [].{
	parse = |pattern| {
		if !Str.starts_with(pattern, "/") {
			return Err(InvalidPattern(pattern))
		}
		segments = List.drop_first(Str.split_on(pattern, "/"), 1)
		var $parts = []
		var $names = []
		for segment in segments {
			part = match parse_segment(segment) {
				Ok(found) => found
				Err(_) => return Err(InvalidPattern(pattern))
			}
			match part {
				Literal(_) => {}
				Param(name) | Rest(name) => {
					if part == Rest(name) and List.len($parts) + 1 != List.len(segments) {
						return Err(CatchAllMustBeLast(pattern))
					}
					if List.contains($names, name) {
						return Err(DuplicateParameter(name))
					}
					$names = List.append($names, name)
				}
			}
			$parts = List.append($parts, part)
		}
		Ok({ parts: $parts, names: $names })
	}

	## A decoded value a handler can join under a base directory: no NUL, and
	## once split on `/`, no `.` or `..` segment and no empty segment except a
	## trailing one. A leading `/` (from `%2F`) would make the value an absolute
	## path, which many path joins put in place of the base.
	is_safe_param = |value| {
		if !Str.contains(value, "/") {
			return !Str.is_empty(value) and value != "." and value != ".." and !Str.contains(value, "\u(0)")
		}
		parts = Str.split_on(value, "/")
		!List.contains(Str.to_utf8(value), 0)
			and !List.any(parts, |part| part == "." or part == "..")
			and !List.any(List.drop_last(parts, 1), Str.is_empty)
	}
}

parse_segment = |segment|
	if Str.starts_with(segment, "{") and Str.ends_with(segment, "}") {
		bytes = Str.to_utf8(segment)
		inner_bytes = List.sublist(bytes, { start: 1, len: List.len(bytes) - 2 })
		if List.first(inner_bytes) == Ok(42) {
			name = Str.from_utf8_lossy(List.drop_first(inner_bytes, 1))
			if valid_name(name) {
				Ok(Rest(name))
			} else {
				Err(Invalid)
			}
		} else {
			name = Str.from_utf8_lossy(inner_bytes)
			if valid_name(name) {
				Ok(Param(name))
			} else {
				Err(Invalid)
			}
		}
	} else if Str.starts_with(segment, "{") or Str.ends_with(segment, "}") {
		Err(Invalid)
	} else if segment == "." or segment == ".." {
		Err(Invalid)
	} else {
		Ok(Literal(segment))
	}

valid_name = |name| {
	bytes = Str.to_utf8(name)
	match List.first(bytes) {
		Err(_) => Bool.False
		Ok(first) =>
			(is_ascii_alpha(first) or first == 95)
				and List.all(List.drop_first(bytes, 1), |byte| is_ascii_alpha(byte) or (byte >= 48 and byte <= 57) or byte == 95)
	}
}

is_ascii_alpha = |byte| (byte >= 65 and byte <= 90) or (byte >= 97 and byte <= 122)

expect !RoutePattern.is_safe_param("")
expect RoutePattern.is_safe_param("a.b")
expect RoutePattern.is_safe_param("..a/b..")
expect !RoutePattern.is_safe_param(".")
expect !RoutePattern.is_safe_param("..")
expect !RoutePattern.is_safe_param("a/../b")
expect !RoutePattern.is_safe_param("a\u(0)")
# A leading `/` or an empty segment inside; a trailing `/` is kept.
expect !RoutePattern.is_safe_param("/etc")
expect !RoutePattern.is_safe_param("a//b")
expect RoutePattern.is_safe_param("a/")
expect RoutePattern.is_safe_param("a/b")
