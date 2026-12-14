## Files under a root. Platform code only: apps use `Files` and
## `Reply.file`.
HostFiles := [].{

	## `Opened(handle)`, or why the directory could not be opened as a root.
	RootOpened := [Opened(U64), NotFound, NotDirectory, PermissionDenied, Failed]

	## Times are Unix seconds plus the fractional nanoseconds reported by
	## the open descriptor. The status change time also tracks restored mtimes.
	Entry : {
		size : U64,
		modified_seconds : I64,
		modified_nanoseconds : U32,
		changed_seconds : I64,
		changed_nanoseconds : U32,
		directory : Bool,
	}

	## A file or directory opened under a root, held by the request until
	## `close!` or its end.
	FileOpened := [
		Opened(HostFiles.Entry),
		NotFound,
		Failed,
	]

	open_root! : Str => HostFiles.RootOpened

	## Opens the path under the root, closing any file the request held.
	## A path out of the root is `NotFound`.
	open! : U64, Str => HostFiles.FileOpened

	## Writes `length` bytes of the open file from `offset` to the body
	## started with this stream token; false when the body is over or the
	## file could not be read.
	send! : U64, U64, U64 => Bool
	close! : {} => {}
}
