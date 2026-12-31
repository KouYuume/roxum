# roxum-postgres

A PostgreSQL client written in Roc over roxum's `Tcp`: the host keeps the connections in a pool, and the protocol
(login, queries, transactions) is Roc. Waiting for the server suspends only the request; its thread serves other
requests meanwhile.

```roc
app [program] {
	pf: platform "../../../platform/main.roc",
	pg: "../package/main.roc",
}

import pg.Postgres
import pf.Tcp

# In init!: one pool per database, kept in the model.
db = Postgres.pool!(Postgres.Config.{
	host: "db.internal",
	user: "app",
	database: "app",
	password: Postgres.Password.Secret(password),   # a pf.Secret, from Secret.from_file!
	tls: Tcp.Tls.On,
}).map_err(|_| StartupErr("cannot create database pool"))?

# In a handler:
User : { id : I64, name : Str, email : Try(Str, [Missing]) }

users : List(User)
users = Postgres.query!(model.db, "SELECT id, name, email FROM users WHERE age > $1", [Postgres.Param.Int(20)])?

changed = Postgres.execute!(model.db, "UPDATE users SET email = $1 WHERE id = $2", [Postgres.Param.Text(email), Postgres.Param.Int(id)])?
```

## Queries

Column names are checked for each returned row, including NULL columns.
An empty result returns an empty list without checking the column names.

- `query!` decodes the rows into the type the caller asks for: a list of records whose fields match the columns by
  name. A column the record has no field for is an error, so a misspelt alias is caught. A NULL column is a missing
  field: a field that may be NULL is `Try(T, [Missing])`
- Supported field types: `Str`, `Bool`, the integer types, `Dec` (for `numeric`), `F32` / `F64`, `List(U8)` (for
  `bytea`), and tags without payloads written in snake_case (`'read_only'` for `ReadOnly`). Other types, such as
  timestamps, decode as `Str`
- Parameters (`Postgres.Param.Int`, `Text`, `Float`, `Bool`, `Bytes`, `Null`) travel apart from the SQL in the
  extended query protocol, so values never become SQL text
- `execute!` returns the number of rows a statement changed
- Row decoding errors identify the row and column when available. A missing or NULL required field
  reports only the column name. The client discards server login and query messages, including DETAIL,
  because they can contain values. A failed statement is
  `PostgresQueryFailed({ code, message, constraint })`, where `message` is `statement failed` and `code` is the SQLSTATE (`23505` for a unique
  violation)

`query!` and `execute!` accept up to 65,535 parameters per statement. More return
`PostgresTooManyParameters` before encoding or sending the statement.

Both hex and escape output for PostgreSQL `bytea` decode to `List(U8)`.

Each returned row must have unique column names, including NULL columns.
Use distinct SQL aliases for joins. Decoding a finite value as F32 fails if
rounding would produce infinity. Explicit infinities remain valid.

## Transactions

Use the callback result to end a managed transaction. On a `Tx`, `query!` and
`execute!` reject COMMIT, END, ROLLBACK (including ROLLBACK TO), ABORT,
SAVEPOINT, RELEASE and PREPARE TRANSACTION with `PostgresTransactionControl` before sending SQL.
Use a nested callback for a savepoint. Propagate client errors with `?` to roll back.
For example, if INSERT ... RETURNING succeeds but decoding fails, ignoring
the decode error and returning Ok commits the insert.

Set the isolation level on the outer transaction. A nested `transaction!` inherits it.
A nested `transaction_with!` checks both the original and current database levels. A mismatch returns `PostgresIsolationMismatch`
before running the callback. A failed callback rolls back to the savepoint and releases it.
If either cleanup statement fails, its error takes precedence over the callback error.
If a nested callback ignores a SQL error and returns Ok, roxum rolls back to
the savepoint and releases it. The inner call returns `PostgresTransactionRolledBack`.
The outer transaction can continue after successful cleanup.

```roc
order = Postgres.transaction!(model.db, |tx| {
	_ = Postgres.execute!(tx, "UPDATE stock SET count = count - 1 WHERE sku = $1", [Postgres.Param.Text(sku)])?
	rows : List({ id : I64 })
	rows = Postgres.query!(tx, "INSERT INTO orders (sku) VALUES ($1) RETURNING id", [Postgres.Param.Text(sku)])?
	Ok(rows)
})?
```

- `Ok` commits and `Err` rolls back, however the function ends. The transaction keeps one connection
- `query!`, `execute!`, and `transaction!` take the pool or a transaction alike, so a repository function can run
  on either
- A transaction inside a transaction is a savepoint: an `Err` inside rolls back only the inner part
- Using a transaction after its function returned is `PostgresTransactionEnded`
- `transaction_with!` takes `Postgres.TxOptions.{ isolation: Postgres.Isolation.Serializable }`. A serialization
  failure (`40001`) is returned, not retried; the caller decides whether to run the transaction again
- A server SQL error that the function swallows instead of returning leaves PostgreSQL's transaction
  failed: every later statement in it fails (`25P02`) until the function returns. If its callback returns `Ok`,
  PostgreSQL rolls back instead of committing, and `transaction!` returns `PostgresTransactionRolledBack`
- A nested transaction's `Tx` expires when its callback returns, even while its outer transaction is still active

## Connections

- The pool logs in on new connections: SCRAM-SHA-256 or a plain-text password, computed by the host with the
  password secret (it never reaches Roc). MD5 passwords are not supported. Every failed login discards its
  connection; the next request opens a new one and logs in again
- `tls: Tcp.Tls.On` (or `OnWithCaFile`) asks the server for TLS before logging in (SSLRequest) and fails when it
  refuses; it never falls back to plain text. The certificate must name `host`. Direct TLS (PostgreSQL 17's
  `sslnegotiation=direct`) is not supported yet
- Each statement has `statement_timeout_milliseconds` (30 s by default): PostgreSQL's `statement_timeout`, and the
  host waits a second longer for the answer. The host uses one monotonic budget for the whole exchange;
  additional messages, notices, and partial reads do not restart it. The pool rejects values above
  2,147,483,647 ms with `PostgresInvalidConfig`. Zero disables the server timeout and leaves a one-second host budget.
- A connection goes back to the pool as it is. Settings changed with `SET` stay for the next request; use
  `SET LOCAL` inside a transaction instead. A connection left inside a transaction is closed rather than returned
- Migrations in `init!` run in every process (and again when one restarts), so make them idempotent (`CREATE TABLE IF NOT EXISTS`)

## Tests

`zig build test-postgres` runs `example/` against a throwaway PostgreSQL on every backend and allocator: the
local PostgreSQL binaries when `initdb` is installed, otherwise Docker's `postgres:17`.
It also runs local protocol fixtures for failed-login cleanup and responses delivered across multiple reads.
