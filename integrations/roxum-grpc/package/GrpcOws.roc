GrpcOws := [].{
	trim : List(U8) -> List(U8)
	trim = |bytes| {
		var $out = bytes
		while !$out.is_empty() and ($out.first() == Ok(' ') or $out.first() == Ok('\t')) {
			$out = $out.drop_first(1)
		}
		while !$out.is_empty() and ($out.last() == Ok(' ') or $out.last() == Ok('\t')) {
			$out = $out.drop_last(1)
		}
		$out
	}
}
