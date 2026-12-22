"""Committee-labeled live dry-run over CHANGED functions only.

Runs the very model a merge would deploy: `generate_models` renders it from the PR's manifest, and
this script executes it here, with a stand-in for the platform SDK that fetches over HTTP and
queries the warehouse read-only. So what the gate proves is what the hourly run will do, and
nothing is created on the platform.

Hosts and warehouse tables are checked against the BASE allowlists, so a label cannot smuggle in an
endpoint or a table the same PR added. The SQL is re-validated structurally here because the
sandbox's own backstop (a model can read only its declared tables) does not exist on this runner,
whose key can read private tables.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
import types
from pathlib import Path

import pandas as pd
import requests

from fpm.governance.allowlist import host_allowed
from fpm.governance.diff import manifest_diff
from fpm.governance.fields import bucket_for
from fpm.manifest import FunctionSpec, Manifest
from fpm.oso.client import WarehouseClient
from fpm.transform.validate import validate_transform_sql, validate_warehouse_sql
from scripts.generate_models import TEMPLATE, model_name, render_function


def changed_function_ids(base: Manifest | None, head: Manifest) -> set[str]:
    """Which functions this PR needs live proof for, derived from the semantic diff.

    A manifest-level change (a `team` rename) carries no function_id and would otherwise select
    nothing — but `team` names the model's table and keys every reading and threshold row, so it
    re-points every measurement the manifest makes. Those changes select ALL functions.
    """
    if base is None:
        return {f.function_id for f in head.functions}
    changes = manifest_diff(base, head)
    if any(not c.function_id and bucket_for(c.field_path) == "material" for c in changes):
        return {f.function_id for f in head.functions}
    return {c.function_id for c in changes if c.function_id}


class _Response:
    def __init__(self, response: requests.Response) -> None:
        self.status = response.status_code
        self._text = response.text

    def text(self) -> str:
        return self._text


class _Frame:
    def __init__(self, rows: list[dict]) -> None:
        self._rows = rows

    async def as_pd(self) -> pd.DataFrame:
        return pd.DataFrame(self._rows)


class LocalContext:
    """The three `oso.AsyncContext` calls the template makes, on this machine."""

    def __init__(self, client: WarehouseClient, needed_secret: str | None) -> None:
        self._client = client
        self._needed = needed_secret

    async def fetch(self, url, method="GET", headers=None, body=None, timeout=60) -> _Response:
        # Redirects are refused, not followed: the allowlist vouches for the declared host only.
        response = await asyncio.to_thread(
            requests.request,
            method,
            url,
            headers=headers,
            data=body,
            timeout=timeout,
            allow_redirects=False,
        )
        return _Response(response)

    async def query(self, sql: str) -> _Frame:
        return _Frame(await asyncio.to_thread(self._client.query, sql))

    async def secret(self, name: str) -> str:
        value = os.environ.get(name, "")
        if not value and name == self._needed:
            raise RuntimeError(f"secret {name} is not available to this runner")
        return value


def load_model(code: str, name: str) -> types.ModuleType:
    """Execute a rendered model against stubs: `oso` exists only inside the platform sandbox, and
    pyarrow is used only to shape the returned table, so rows come back as plain dicts."""
    oso = types.ModuleType("oso")
    oso.model = lambda **_: lambda fn: fn
    oso.Capabilities = lambda **kw: kw
    oso.Column = lambda **kw: kw
    oso.Context = oso.AsyncContext = oso.DataFrame = object
    pa = types.ModuleType("pyarrow")
    pa.schema = lambda fields: fields
    for kind in ("string", "float64", "int64", "date32"):
        setattr(pa, kind, lambda: None)
    pa.timestamp = lambda unit: None
    pa.Table = types.SimpleNamespace(from_pylist=lambda rows, schema=None: rows)
    saved = {k: sys.modules.get(k) for k in ("oso", "pyarrow")}
    sys.modules.update(oso=oso, pyarrow=pa)
    try:
        module = types.ModuleType(name)
        exec(compile(code, name, "exec"), module.__dict__)  # noqa: S102 — our own template
    finally:
        for key, value in saved.items():
            if value is None:
                sys.modules.pop(key, None)
            else:
                sys.modules[key] = value
    return module


def measure_once(
    fn: FunctionSpec,
    team: str,
    manifest_text: str,
    client: WarehouseClient,
    allowlist: set[str],
    sql_allowlist: set[str],
) -> dict:
    """One reading, exactly as the deployed model would record it."""
    if fn.source.kind == "oso-sql":
        validate_warehouse_sql(fn.source.sql, sql_allowlist)
    elif not host_allowed(fn.source.base_url, allowlist):
        raise ValueError(f"egress not allowed: {fn.source.base_url} is not on the allowlist")
    if fn.transform is not None:
        validate_transform_sql(fn.transform.sql)
    name = model_name(team, fn.function_id)
    code = render_function(TEMPLATE.read_text(), "head.yaml", team, fn, sql_allowlist)
    module = load_model(code, name)
    files = {
        "head.yaml": manifest_text,
        "_allowlist.txt": "\n".join(sorted(allowlist)),
        "_sql_allowlist.txt": "\n".join(sorted(sql_allowlist)),
    }

    async def registry(context, token):
        return "pull-request", files

    module._registry = registry
    rows = asyncio.run(getattr(module, name)(LocalContext(client, fn.source.auth_secret_ref)))
    if len(rows) != 1:
        raise ValueError(f"expected one reading, got {len(rows)}: {rows}")
    return rows[0]


def dry_run(
    head: Manifest,
    manifest_text: str,
    changed: set[str],
    client: WarehouseClient,
    allowlist: set[str],
    sql_allowlist: set[str],
) -> tuple[bool, str]:
    lines, ok = [], True
    for fn in head.functions:
        if fn.function_id not in changed or fn.source.kind == "fixture":
            continue
        try:
            row = measure_once(fn, head.team, manifest_text, client, allowlist, sql_allowlist)
            passed = row["status"] == "ok"
            detail = f"observed {row['value']}" if passed else str(row["error"])
        except Exception as exc:  # noqa: BLE001 — one function must not abort the whole gate
            passed, detail = False, f"{type(exc).__name__}: {exc}"
        ok = ok and passed
        lines.append(f"{'PASS' if passed else 'FAIL'} {fn.function_id}: {detail}")
    md = "### Live dry-run\n\n" + (
        "\n".join(f"- {ln}" for ln in lines) or "- no changed live sources"
    )
    return ok, md


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="dry_run_pr")
    ap.add_argument("head", help="path to the head (PR) manifest")
    ap.add_argument("--base", default="", help="path to the base manifest (empty for a new file)")
    ap.add_argument("--allowlist", default="registry/_allowlist.txt")
    ap.add_argument("--sql-allowlist", default="registry/_sql_allowlist.txt")
    ap.add_argument("--summary", default="", help="append the markdown summary to this file")
    args = ap.parse_args(argv)

    from fpm.governance.allowlist import load_allowlist, load_sql_allowlist
    from fpm.manifest import load_manifest
    from fpm.oso.client import PyosoClient

    # Absent means EMPTY, not permissive: on a base that predates the file, every warehouse table
    # is refused and an oso-sql metric reports that it cannot be proven — never a silent pass.
    sql_path = Path(args.sql_allowlist)
    sql_allowlist = load_sql_allowlist(sql_path) if sql_path.exists() else set()
    head = load_manifest(args.head)
    base = load_manifest(args.base) if args.base else None
    ok, md = dry_run(
        head,
        Path(args.head).read_text(),
        changed_function_ids(base, head),
        PyosoClient(),
        load_allowlist(args.allowlist),
        sql_allowlist,
    )
    if args.summary:
        with Path(args.summary).open("a") as f:
            f.write(md + "\n")
    print(md)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
