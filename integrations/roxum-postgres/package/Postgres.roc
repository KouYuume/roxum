import Base64
import PgProtocol
import PgRows
import PgScram
import pf.Instant
import pf.Random
import pf.Secret
import pf.Tcp

## A PostgreSQL client over roxum's `Tcp` (D13): the protocol is Roc, the
## host keeps the connections. Make a pool in `init!` and keep it in the
## model.
##
## ```roc
## User : { id : I64, name : Str, email : Try(Str, [Missing]) }
##
## users : List(User)
## users = Postgres.query!(model.db, "SELECT id, name, email FROM users WHERE age > $1", [Postgres.Param.Int(20)])?
## ```
##
## Results decode into the type the caller asks for: a list of records
## whose fields match the columns by name. A NULL column is a missing field,
## so a field that may be NULL is `Try(T, [Missing])`. Parameters travel
## apart from the SQL, so values never become SQL text.
##
## Each `query!` and `execute!` borrows a connection for that statement.
## `transaction!` keeps one for its function: `Ok` commits, `Err` rolls
## back, and a transaction inside one is a savepoint. `query!`, `execute!`,
## and `transaction!` take the pool or a transaction alike.
##
## A connection goes back to the pool as it is: settings changed with `SET`
## stay for the next request, so prefer `SET LOCAL` inside a transaction.
## A connection left inside a transaction is closed instead.
Postgres := [].{
	Password := [None, Secret(Secret)]

	Config := {
		host : Str,
		port : U16 ?? 5432,
		user : Str,
		database : Str,
		password : Postgres.Password ?? Postgres.Password.None,

		## `On` asks the server for TLS before logging in, and fails when it
		## refuses: it never falls back to plain text.
		tls : Tcp.Tls ?? Tcp.Tls.Off,
		maximum_connections : U64 ?? 10,
		connect_timeout_milliseconds : U64 ?? 10_000,
		acquire_timeout_milliseconds : U64 ?? 10_000,

		## For each statement, both the server's `statement_timeout` and the
		## wait for its answer.
		statement_timeout_milliseconds : U64 ?? 30_000,
		application_name : Str ?? "roxum",
	}

	## A value for `$1`, `$2`, ... in the SQL.
	Param := [Null, Bool(Bool), Int(I64), Float(F64), Text(Str), Bytes(List(U8))]

	Isolation := [ReadCommitted, RepeatableRead, Serializable].{ is_eq : _ }

	TxOptions := {
		isolation : Postgres.Isolation ?? Postgres.Isolation.ReadCommitted,
	}

	## What a statement runs on: a connection, how long it may take, and how
	## deep in transactions it is (0 outside one).
	Session : { connection : Tcp.Connection, timeout : U64, depth : U64 }

	Login : {
		user : Str,
		database : Str,
		password : Postgres.Password,
		tls : Bool,
		timeout : U64,
		application_name : Str,
	}

	Pool :: { tcp : Tcp.Pool, login : Postgres.Login }.{

		## Runs `run!` on a connection from the pool, logging in first when
		## the connection is new.
		use! = |Postgres.Pool.({ tcp, login }), run!|
			Tcp.with!(
				tcp,
				|connection| {
					if Tcp.is_new!(connection) {
						match log_in!(connection, login) {
							Ok({}) => {}
							Err(problem) => {
								Tcp.discard!(connection)
								return Err(problem)
							}
						}
					}
					run!({ connection, timeout: wait_limit(login), depth: 0 })
				},
			)

		begin_default! = |pool, run!| pool.begin!(Postgres.TxOptions.{}, run!)

		begin! = |pool, options, run!| pool.use!(|session| transact!(session, options, run!))
	}

	## A transaction in progress, valid only inside its `transaction!`.
	Tx :: { session : Postgres.Session, scope : Tcp.Scope, isolation : Postgres.Isolation }.{
		use! = |Postgres.Tx.({ session, scope, .. }), run!| {
			if !Tcp.scope_active!(scope) {
				return Err(PostgresTransactionEnded)
			}
			run!(session)
		}

		begin_default! = |Postgres.Tx.({ session, scope, isolation }), run!| {
			if !Tcp.scope_active!(scope) { return Err(PostgresTransactionEnded) }
			savepoint!(session, isolation, run!)
		}

		begin! = |Postgres.Tx.({ session, scope, isolation }), Postgres.TxOptions.({ isolation: requested }), run!| {
			if !Tcp.scope_active!(scope) { return Err(PostgresTransactionEnded) }
			if requested != isolation { return Err(PostgresIsolationMismatch) }
			# SQL can change the level after BEGIN. SHOW does not acquire a data snapshot.
			actual = exchange!(session, PgProtocol.simple_query("SHOW transaction_isolation"), Bool.False)?
			if actual.rows != [[PgProtocol.Text.Value(isolation_sql(isolation).with_ascii_lowercased().to_utf8())]] {
				return Err(PostgresIsolationMismatch)
			}
			savepoint!(session, isolation, run!)
		}
	}

	## Makes a pool for one database. Call it in `init!`; with TLS it fails
	## when no CA certificates can be loaded.
	pool! : Postgres.Config => Try(Postgres.Pool, [PostgresCaUnavailable, PostgresInvalidConfig, PostgresTooManyPools])
	pool! = |config| {
		if !valid_timeout(config.statement_timeout_milliseconds) { return Err(PostgresInvalidConfig) }
		made = Tcp.pool!(
			Tcp.PoolOptions.{
				host: config.host,
				port: config.port,
				# PostgreSQL asks for TLS in plain text first (SSLRequest).
				tls_later: config.tls,
				maximum_connections: config.maximum_connections,
				connect_timeout_milliseconds: config.connect_timeout_milliseconds,
				acquire_timeout_milliseconds: config.acquire_timeout_milliseconds,
			},
		)
		tcp = match made {
			Ok(pool) => pool
			Err(TcpCaUnavailable) => return Err(PostgresCaUnavailable)
			Err(TcpInvalidPool) => return Err(PostgresInvalidConfig)
			Err(TcpTooManyPools) => return Err(PostgresTooManyPools)
		}
		tls = match config.tls {
			Off => Bool.False
			_ => Bool.True
		}
		Ok(
			Postgres.Pool.(
				{
					tcp,
					login: {
						user: config.user,
						database: config.database,
						password: config.password,
						tls,
						timeout: config.statement_timeout_milliseconds,
						application_name: config.application_name,
					},
				},
			),
		)
	}

	## Runs one statement and decodes its rows into the type the caller asks
	## for. `db` is the pool or a transaction.
	query! = |db, sql, params|
		db.use!(
			|session| {
				result = statement!(session, sql, params)?
				PgRows.decode(PgRows.typed_rows(result.columns, result.rows))
			},
		)

	## Runs one statement and returns how many rows it changed, as
	## PostgreSQL reports for INSERT, UPDATE, DELETE, and similar statements.
	execute! = |db, sql, params|
		db.use!(
			|session| {
				result = statement!(session, sql, params)?
				Ok(result.affected)
			},
		)

	## Runs `run!` in a transaction: `Ok` commits, `Err` rolls back. Inside
	## another transaction, it is a savepoint.
	transaction! = |db, run!| db.begin_default!(run!)

	## A savepoint inherits the outer isolation level. A different explicit
	## level returns `PostgresIsolationMismatch` before the callback runs.
	## Serializable and RepeatableRead transactions may fail with SQLSTATE `40001`
	## (serialization failure); the caller decides whether to run it again.
	transaction_with! = |db, options, run!| db.begin!(options, run!)
}

## ---- statements ---------------------------------------------------------

# Extended query accepts one statement. Skip PostgreSQL whitespace, line
# comments and nested block comments before inspecting its leading keyword.
sql_keyword = |bytes| {
	var $pos = 0.U64
	var $depth = 0.U64
	while $pos < bytes.len() {
		current = bytes.get($pos) ?? 0
		next = bytes.get($pos + 1) ?? 0
		if current == '/' and next == '*' {
			$depth = $depth + 1
			$pos = $pos + 2
		} else if $depth > 0 {
			if current == '*' and next == '/' {
				$depth = $depth - 1
				$pos = $pos + 2
			} else { $pos = $pos + 1 }
		} else if current == '-' and next == '-' {
			while $pos < bytes.len() and bytes.get($pos) != Ok('\n') and bytes.get($pos) != Ok('\r') {
				$pos = $pos + 1
			}
		} else if current == ';' or current == ' ' or (current >= 9 and current <= 13) {
			$pos = $pos + 1
		} else { break }
	}
	word = bytes.drop_first($pos)
	end = word.find_first_index(|b| !identifier_byte(b)) ?? word.len()
	(Str.from_utf8_lossy(word.take_first(end)).with_ascii_lowercased(), word.drop_first(end))
}

identifier_byte : U8 -> Bool
identifier_byte = |b|
	(b >= 'a' and b <= 'z') or (b >= 'A' and b <= 'Z') or (b >= '0' and b <= '9') or b == '_' or b == '$' or b >= 128

managed_control = |sql| match sql_keyword(sql.to_utf8()) {
	("commit", _) | ("end", _) | ("rollback", _) | ("abort", _) | ("savepoint", _) | ("release", _) => Bool.True
	("prepare", rest) => {
		(keyword, tail) = sql_keyword(rest)
		if keyword != "transaction" { return Bool.False }
		# A prepared statement named transaction takes AS or a parameter list.
		(next, remaining) = sql_keyword(tail)
		!(next == "as" or (next.is_empty() and remaining.first() == Ok('(')))
	}
	_ => Bool.False
}

# The Bind message carries an unsigned 16-bit parameter count.
check_parameter_count : U64 -> Try({}, [PostgresTooManyParameters])
check_parameter_count = |count| if count > 65_535 { Err(PostgresTooManyParameters) } else { Ok({}) }

expect check_parameter_count(65_534) == Ok({})
expect check_parameter_count(65_535) == Ok({})
expect check_parameter_count(65_536) == Err(PostgresTooManyParameters)

statement! = |session, sql, params| {
	if session.depth != 0 and managed_control(sql) { return Err(PostgresTransactionControl) }
	check_parameter_count(params.len())?
	exchange!(session, PgProtocol.extended_query(sql, params.map(encode)), session.depth == 0)
}

expect managed_control(" ; -- comment\n /* outer /* nested */ */ RoLLBACK;")
expect managed_control("PREPARE /* two phase */ TRANSACTION 'x'") and !managed_control("PREPARE query AS SELECT 1")
expect managed_control("PREPARE TRANSACTION /* id */ E'x'") and managed_control("PREPARE TRANSACTION $$x$$")
expect !managed_control("PREPARE transaction_1 AS SELECT 1") and !managed_control("PREPARE transaction2 AS SELECT 2")
expect !managed_control("PREPARE transaction$1 AS SELECT 1") and !managed_control("PREPARE transactioné AS SELECT 1")
expect !managed_control("PREPARE transaction /* name */ AS SELECT 1") and !managed_control("PREPARE transaction(int) AS SELECT $1")
expect managed_control("END WORK") and managed_control("abort") and managed_control("COMMIT AND CHAIN")
expect managed_control("SAVEPOINT application") and managed_control("/* control */ ReLeAsE application")
expect managed_control("RELEASE SAVEPOINT application") and !managed_control("SELECT savepoint_name FROM audit")
expect !managed_control("SELECT 'rollback'") and !managed_control("UPDATE t SET n = 1")

encode : Postgres.Param -> PgProtocol.Text
encode = |param|
	match param {
		Null => PgProtocol.Text.Null
		Bool(value) => PgProtocol.Text.Value(
			if value {
				['t']
			} else {
				['f']
			},
		)
		Int(value) => PgProtocol.Text.Value(value.to_str().to_utf8())
		Float(value) => PgProtocol.Text.Value(float_text(value).to_utf8())
		Text(value) => PgProtocol.Text.Value(value.to_utf8())
		Bytes(value) => PgProtocol.Text.Value(['\\', 'x'].concat(hex(value)))
	}

float_text : F64 -> Str
float_text = |value|
	if value.is_nan() {
		"NaN"
	} else if value == F64.infinity {
		"Infinity"
	} else if value == -F64.infinity {
		"-Infinity"
	} else {
		value.to_str()
	}

hex : List(U8) -> List(U8)
hex = |bytes| {
	digits = "0123456789abcdef".to_utf8()
	var $out = List.with_capacity(bytes.len() * 2)
	for byte in bytes {
		$out = $out.append(digits.get(byte.shr_zf_wrap(4).to_u64()) ?? '0')
		$out = $out.append(digits.get(byte.bitwise_and(0x0f).to_u64()) ?? '0')
	}
	$out
}

# Both the primary message and DETAIL can contain parameter values.
query_failure = |body| {
	code: PgProtocol.error_field(body, 'C'),
	message: "statement failed",
	constraint: PgProtocol.error_field(body, 'n'),
}

expect query_failure("C22P02\u(0)Minvalid input sample\u(0)Dsample\u(0)nitems_id\u(0)\u(0)".to_utf8()) == { code: "22P02", message: "statement failed", constraint: "items_id" }

## Sends `bytes` and reads up to ReadyForQuery. With `expect_idle`, a
## connection the statement left inside a transaction is closed when it goes
## back to the pool.
exchange! = |untimed, bytes, expect_idle| {
	session = { connection: untimed.connection, timeout: untimed.timeout, started: Instant.now!({}) }
	send!(session, bytes)?
	var $buffer = []
	var $columns = []
	var $rows = []
	var $affected = 0
	var $command = ""
	var $failure = Err(None)
	while Bool.True {
		(kind, body, rest) = receive!(session, $buffer)?
		$buffer = rest
		match kind {
			'T' => {
				$columns = PgProtocol.row_description(body)
			}
			'D' => {
				$rows = $rows.append(PgProtocol.data_row(body))
			}
			'C' => {
				$command = PgProtocol.command_tag(body)
				$affected = PgProtocol.affected_rows($command)
			}
			'E' => {
				$failure = Ok(query_failure(body))
			}
			'Z' => {
				status = body.first() ?? 0
				# Nothing should follow ReadyForQuery; bytes that do would be
				# read as the next statement's answer.
				if !$buffer.is_empty() or (expect_idle and status != 'I') {
					Tcp.discard!(session.connection)
				}
				return match $failure {
					Ok(failure) => Err(PostgresQueryFailed(failure))
					Err(None) => Ok({ columns: $columns, rows: $rows, affected: $affected, command: $command, status })
				}
			}
			'1' | '2' | 'n' | 'I' | 's' | 'N' | 'S' | 'A' => {}
			_ => {
				Tcp.discard!(session.connection)
				return Err(PostgresProtocolFailed)
			}
		}
	}
}

isolation_sql = |level| match level {
	ReadCommitted => "READ COMMITTED"
	RepeatableRead => "REPEATABLE READ"
	Serializable => "SERIALIZABLE"
}

transact! = |session, options, run!| {
	isolation = isolation_sql(options.isolation)
	_ = exchange!(session, PgProtocol.simple_query("BEGIN ISOLATION LEVEL ${isolation}"), Bool.False)?
	result = Tcp.scoped!(session.connection, |scope| run!(Postgres.Tx.({ session: { ..session, depth: 1 }, scope, isolation: options.isolation })))
	match result {
		Ok(value) => {
			committed = exchange!(session, PgProtocol.simple_query("COMMIT"), Bool.True)?
			if committed.command == "ROLLBACK" {
				return Err(PostgresTransactionRolledBack)
			}
			if committed.command != "COMMIT" or committed.status != 'I' {
				Tcp.discard!(session.connection)
				return Err(PostgresProtocolFailed)
			}
			Ok(value)
		}
		Err(problem) => {
			when_rolled_back = exchange!(session, PgProtocol.simple_query("ROLLBACK"), Bool.True)
			match when_rolled_back {
				Ok(_) => {}
				Err(_) => Tcp.discard!(session.connection)
			}
			Err(problem)
		}
	}
}

savepoint! = |session, isolation, run!| {
	name = "roxum_savepoint_${session.depth.to_str()}"
	_ = exchange!(session, PgProtocol.simple_query("SAVEPOINT ${name}"), Bool.False)?
	result = Tcp.scoped!(session.connection, |scope| run!(Postgres.Tx.({ session: { ..session, depth: session.depth + 1 }, scope, isolation })))
	# An ignored SQL error leaves the subtransaction aborted. RELEASE
	# reports 25P02 before closing it, so the savepoint is still available.
	failed = match result {
		Ok(value) =>
			match exchange!(session, PgProtocol.simple_query("RELEASE SAVEPOINT ${name}"), Bool.False) {
				Ok(_) => return Ok(value)
				Err(PostgresQueryFailed({ code: "25P02", .. })) => PostgresTransactionRolledBack
				Err(problem) => return Err(problem)
			}
		Err(problem) => problem
	}
	# ROLLBACK TO keeps the named savepoint alive.
	_ = exchange!(session, PgProtocol.simple_query("ROLLBACK TO SAVEPOINT ${name}"), Bool.False)?
	_ = exchange!(session, PgProtocol.simple_query("RELEASE SAVEPOINT ${name}"), Bool.False)?
	Err(failed)
}

## ---- reading and writing ------------------------------------------------

send! = |session, bytes| {
	remaining = remaining!(session)?
	match Tcp.write!(session.connection, bytes, remaining) {
		Ok({}) => Ok({})
		Err(problem) => Err(transport(problem))
	}
}

## One monotonic budget for the whole exchange, including fragmented
## messages and notices. Rounded up to the remaining whole millisecond.
remaining! = |session| {
	elapsed = Instant.nanoseconds_between(session.started, Instant.now!({}))
	match remaining_milliseconds(session.timeout, elapsed) {
		Ok(value) => Ok(value)
		Err(problem) => {
			Tcp.discard!(session.connection)
			Err(problem)
		}
	}
}

remaining_milliseconds : U64, U64 -> Try(U64, [PostgresTimedOut])
remaining_milliseconds = |timeout, elapsed_nanoseconds| {
	elapsed = elapsed_nanoseconds // 1_000_000
	if elapsed >= timeout {
		return Err(PostgresTimedOut)
	}
	Ok(timeout - elapsed)
}

## The next whole backend message: its kind, its body, and what follows.
receive! = |session, initial| {
	var $buffer = initial
	while Bool.True {
		remaining = remaining!(session)?
		match PgProtocol.next_message($buffer) {
			Message({ kind, body }, rest) => return Ok((kind, body, rest))
			Malformed => {
				Tcp.discard!(session.connection)
				return Err(PostgresProtocolFailed)
			}
			NeedMore => {
				chunk = match Tcp.read!(session.connection, 65_536, remaining) {
					Ok(bytes) => bytes
					Err(problem) => return Err(transport(problem))
				}
				$buffer = $buffer.concat(chunk)
			}
		}
	}
}

transport = |problem|
	match problem {
		TcpTimedOut => PostgresTimedOut
		TcpUnsent | TcpClosed => PostgresClosed
		TcpFailed => PostgresFailed
		TcpOverloaded => PostgresOverloaded
		TcpReleased => PostgresTransactionEnded
	}

## ---- logging in ---------------------------------------------------------

## How long the host waits for an answer: a second past the server's
## `statement_timeout`, so the server's own error arrives first.
wait_limit = |login| login.timeout + grace_ms

grace_ms : U64
grace_ms = 1_000

valid_timeout : U64 -> Bool
valid_timeout = |timeout| timeout <= 2_147_483_647

# PostgreSQL accepts a signed 32-bit count of milliseconds.
expect valid_timeout(0) and valid_timeout(1)
expect valid_timeout(2_147_483_646)
expect valid_timeout(2_147_483_647)
expect !valid_timeout(2_147_483_648)

# The selected authentication exchange must finish before ReadyForQuery.
LoginState : [Starting, PasswordSent, ScramStarted, ProofSent, SignatureVerified, Authenticated]

login_transition : LoginState, U32 -> Try(LoginState, [PostgresLoginFailed(Str)])
login_transition = |state, code|
	match (state, code) {
		(Starting, 0) | (PasswordSent, 0) | (SignatureVerified, 0) => Ok(Authenticated)
		(Starting, 3) => Ok(PasswordSent)
		(Starting, 10) => Ok(ScramStarted)
		(ScramStarted, 11) => Ok(ProofSent)
		(ProofSent, 12) => Ok(SignatureVerified)
		_ => Err(PostgresLoginFailed("unexpected authentication message"))
	}

log_in! = |connection, login| {
	session = { connection, timeout: wait_limit(login), depth: 0, started: Instant.now!({}) }
	if login.tls {
		send!(session, PgProtocol.ssl_request)?
		remaining = remaining!(session)?
		answer = match Tcp.read!(connection, 1, remaining) {
			Ok(bytes) => bytes
			Err(problem) => return Err(transport(problem))
		}
		if answer != ['S'] {
			Tcp.discard!(connection)
			return Err(PostgresTlsRefused)
		}
		tls_remaining = remaining!(session)?
		match Tcp.start_tls!(connection, tls_remaining) {
			Ok({}) => {}
			Err(TcpTlsFailed) => return Err(PostgresTlsFailed)
			Err(TcpTimedOut) => return Err(PostgresTimedOut)
			Err(TcpClosed) => return Err(PostgresClosed)
			Err(TcpFailed) => return Err(PostgresFailed)
			Err(TcpReleased) => return Err(PostgresTransactionEnded)
		}
	}
	send!(
		session,
		PgProtocol.startup([
			("user", login.user),
			("database", login.database),
			("application_name", login.application_name),
			("client_encoding", "UTF8"),
			("statement_timeout", login.timeout.to_str()),
		]),
	)?
	client_nonce = Base64.encode(u64_bytes(Random.u64!({})).concat(u64_bytes(Random.u64!({}))))
	first_bare = PgScram.client_first_bare(client_nonce)
	var $buffer = []
	var $expected_signature = ""
	var $auth_state = Starting
	while Bool.True {
		(kind, body, rest) = receive!(session, $buffer)?
		$buffer = rest
		match kind {
			'R' => {
				if body.len() < 4 {
					return Err(PostgresLoginFailed("truncated authentication message"))
				}
				code = PgProtocol.auth_code(body)
				next_state = login_transition($auth_state, code)?
				if code == 3 {
					secret = password_of(login)?
					# 'p', the length, the password, and NUL, all written by
					# the host.
					message = [Concat(Bytes(['p']), Concat(Be32LengthPlus(SecretValue, 5), Concat(SecretValue, Bytes([0]))))]
					remaining = remaining!(session)?
					match Tcp.write_derived!(connection, secret, message, remaining) {
						Ok({}) => {}
						Err(TcpSecretRefused) => return Err(PostgresLoginFailed("the password secret is unknown"))
						Err(TcpTimedOut) => return Err(PostgresTimedOut)
						Err(TcpUnsent) | Err(TcpClosed) => return Err(PostgresClosed)
						Err(TcpFailed) => return Err(PostgresFailed)
						Err(TcpReleased) => return Err(PostgresTransactionEnded)
					}
				} else if code == 10 {
					if !PgProtocol.sasl_mechanisms(body).contains("SCRAM-SHA-256") {
						return Err(PostgresLoginFailed("the server offers no supported SASL mechanism"))
					}
					send!(session, PgProtocol.sasl_initial("SCRAM-SHA-256", "n,,${first_bare}".to_utf8()))?
				} else if code == 11 {
					secret = password_of(login)?
					server_first = Str.from_utf8(body.drop_first(4)) ?? ""
					first = match PgScram.parse_server_first(client_nonce, server_first) {
						Ok(value) => value
						Err(_) => return Err(PostgresLoginFailed("invalid SCRAM server-first message"))
					}
					final_without_proof = PgScram.without_proof(first.nonce)
					auth = PgScram.auth_message(first_bare, server_first, final_without_proof)
					derived = match Secret.derive!(secret, PgScram.proof_and_signature(first, auth)) {
						Ok(values) => values
						Err(_) => return Err(PostgresLoginFailed("the host could not compute the SCRAM proof"))
					}
					$expected_signature = Base64.encode(derived.get(1) ?? [])
					send!(session, PgProtocol.sasl_response(PgScram.client_final(final_without_proof, derived.get(0) ?? []).to_utf8()))?
				} else if code == 12 {
					server_final = Str.from_utf8(body.drop_first(4)) ?? ""
					if server_final != "v=${$expected_signature}" {
						return Err(PostgresLoginFailed("the server's SCRAM signature does not match"))
					}
				}
				$auth_state = next_state
			}
			'E' => return Err(PostgresLoginFailed("server rejected login"))
			'Z' => {
				if $auth_state != Authenticated {
					return Err(PostgresLoginFailed("authentication did not finish"))
				}
				return Ok({})
			}
			_ => {}
		}
	}
}

password_of = |login|
	match login.password {
		Secret(secret) => Ok(secret)
		None => Err(PostgresLoginFailed("the server asks for a password"))
	}

u64_bytes : U64 -> List(U8)
u64_bytes = |value| [0, 8, 16, 24, 32, 40, 48, 56].map(|shift| value.shr_zf_wrap(shift).to_u8_wrap())

expect encode(Postgres.Param.Bytes([0, 255])) == PgProtocol.Text.Value("\\x00ff".to_utf8())
expect encode(Postgres.Param.Bool(Bool.True)) == PgProtocol.Text.Value(['t'])
expect encode(Postgres.Param.Int(-42)) == PgProtocol.Text.Value("-42".to_utf8())
expect encode(Postgres.Param.Float(-F64.infinity)) == PgProtocol.Text.Value("-Infinity".to_utf8())
expect encode(Postgres.Param.Null) == PgProtocol.Text.Null

# The monotonic clock supplies whole nanoseconds: just before, exactly at,
# and just after the deadline. A positive fraction rounds up to 1 ms.
expect remaining_milliseconds(1_100, 1_099_999_999) == Ok(1)
expect remaining_milliseconds(1_100, 1_100_000_000) == Err(PostgresTimedOut)
expect remaining_milliseconds(1_100, 1_100_000_001) == Err(PostgresTimedOut)
expect remaining_milliseconds(0, 0) == Err(PostgresTimedOut)

# Each accepted authentication path and each premature completion class.
expect login_transition(Starting, 0) == Ok(Authenticated)
expect login_transition(Starting, 3) == Ok(PasswordSent)
expect login_transition(PasswordSent, 0) == Ok(Authenticated)
expect login_transition(Starting, 10) == Ok(ScramStarted)
expect login_transition(ScramStarted, 11) == Ok(ProofSent)
expect login_transition(ProofSent, 12) == Ok(SignatureVerified)
expect login_transition(SignatureVerified, 0) == Ok(Authenticated)
expect List.all([ScramStarted, ProofSent, Authenticated], |state| login_transition(state, 0).is_err())
expect List.all([Starting, PasswordSent, ScramStarted, SignatureVerified, Authenticated], |state| login_transition(state, 12).is_err())
expect login_transition(ProofSent, 11).is_err()
expect login_transition(ScramStarted, 10).is_err()
