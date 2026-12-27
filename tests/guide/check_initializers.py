"""Type-check the documented initializers with the platform's startup error type."""
import os
from pathlib import Path
import subprocess
import tempfile


def initializer(package, start):
    text = Path(f"integrations/roxum-{package}/README.md").read_text()
    example = text[text.index("\n" + start) + 1:]
    return example.split("\n\n", 1)[0].split("\n```", 1)[0]


rate = initializer("rate-limit", "per_minute = ")
limiter = initializer("concurrency-limit", "limiter = ")
middleware = Path("docs/guides/middleware.md").read_text()
for snippet in (rate, limiter):
    if snippet not in middleware:
        raise RuntimeError(f"Middleware guide and package example disagree: {snippet}")

client = initializer("http-client", "client = ")
database = initializer("postgres", "db = ")
source = f'''app [program] {{
    pf: platform "../../platform/main.roc",
    hc: "../../integrations/roxum-http-client/package/main.roc",
    pg: "../../integrations/roxum-postgres/package/main.roc",
}}

import hc.HttpClient
import pg.Postgres
import pf.Concurrency
import pf.RateCounter
import pf.IpAddr
import pf.Router
import pf.Secret
import pf.Server
import pf.Tcp

Model := {{ per_minute : RateCounter, limiter : Concurrency, client : HttpClient.Client, db : Postgres.Pool }}
program = {{ init!, routes: Router.build(Router.new, {{}}) }}

init! : {{}} => Try({{ model : Model, listen : Server.ListenOptions }}, [StartupErr(Str)])
init! = |{{}}| {{
    {rate}
    {limiter}
    {client}
    password = Secret.from_file!("password").map_err(|_| StartupErr("password"))?
    {database}
    Ok({{ model: {{ per_minute, limiter, client, db }}, listen: {{
        endpoint: Server.Endpoint.Tcp({{ address: IpAddr.V4((127, 0, 0, 1)), port: 0 }}),
        limits: Server.Limits.defaults,
        timeouts: Server.Timeouts.defaults,
    }} }})
}}
'''
with tempfile.TemporaryDirectory(dir="zig-out") as folder:
    app = Path(folder) / "app.roc"
    app.write_text(source)
    subprocess.run([os.environ.get("ROC_BIN", "roc"), "check", "--no-cache", app], check=True)
