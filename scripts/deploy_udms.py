"""Deploy every model this repo owns to Artio, so what runs on the platform is what is in git.

  uv run python -m scripts.deploy_udms --oso-org UUID [--dataset NAME] [--run] [--dry-run]

Sources: each `udms/<dataset>/<model>.{py,sql}`, plus the per-metric models rendered from
`registry/` by `scripts/generate_models.py`. Only models whose code differs from the RELEASED
revision are touched, so a deploy with no change does nothing. `--dry-run` reads the platform and
prints what would change without writing.

Three rules protect the hourly history, which cannot be fetched again:

- A change to an already-released incremental model ships `forwardsOnly`, so existing rows stay.
  A change to its columns is refused outright: do that one by hand, new columns last.
- A model whose function has left the registry is kept, never deleted, and stays in the union
  table, because the daily series is rebuilt from that union.
- A dataset has ONE pending release. If somebody else's is open, staging would silently replace
  its contents, so the deploy stops instead.

The organization has versioning on, so releases go through stage -> check -> commit
(`createDataModelRelease` is rejected). `.github/workflows/deploy-udms.yml` runs this on merge to
main. Do not edit these models on the platform: the next deploy overwrites the edit.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path

import requests

from scripts.generate_models import (
    PREFIX,
    READINGS_ALL,
    TEMPLATE,
    TEMPLATE_NAME,
    render_functions,
    render_union,
)

API = "https://api.oso.xyz/v1/graphql"
UDM_ROOT = Path("udms")
READING_KEY = ["poll_slot", "team", "function_id"]


@dataclass(frozen=True)
class Dataset:
    """A dataset this script may write to. Pinned by id: adopting one by name could publish, or
    overwrite, an unrelated dataset that happened to share it."""

    id: str
    cron: str
    public: bool


DATASETS = {
    # The upstream is a public page, so the landed table is public-read too.
    "probelab": Dataset("fa60a4d7-c558-4e05-a4ad-bfdb84f61778", "41 3 * * *", True),
    # Private: consumers read filpgf_public, which is built from this.
    "pgf_monitor": Dataset("08a2ed80-b58a-4b2b-8db4-c42f7538ccd0", "0 * * * *", False),
}


@dataclass(frozen=True)
class Model:
    dataset: str
    name: str
    code: str
    language: str = "python"
    incremental: bool = False


_COLUMN = re.compile(r'oso\.Column\(\s*name="([^"]+)",\s*type="([^"]+)"')
_TERMINAL = {"SUCCESS", "FAILED", "CANCELED"}


def _gql(query: str, variables: dict) -> dict:
    r = requests.post(
        API,
        json={"query": query, "variables": variables},
        headers={
            "Authorization": f"Bearer {os.environ['OSO_API_KEY']}",
            # api.oso.xyz 403s python's default user agents
            "User-Agent": "curl/8.5.0",
        },
        timeout=60,
    )
    if r.status_code == 400:  # a schema change arrives as a bare 400; the body names the field
        raise RuntimeError(f"400 from {API}: {r.text[:1000]}")
    r.raise_for_status()
    body = r.json()
    if body.get("errors"):
        raise RuntimeError(f"GraphQL errors: {body['errors']}")
    return body["data"]


def _mutate(name: str, input_type: str, value: dict, fields: str) -> dict:
    payload = _gql(
        f"mutation($i:{input_type}!){{ {name}(input:$i){{ success message {fields} }} }}",
        {"i": value},
    )[name]
    # _gql only raises on HTTP or GraphQL errors; a mutation can still answer success=false.
    if not payload.get("success"):
        raise SystemExit(f"{name} failed: {payload.get('message')!r}")
    return payload


def schema_of(model: Model) -> list[dict]:
    """Declared columns. A SQL model declares none: the release check resolves them."""
    if model.language == "sql":
        return []
    cols = [{"name": n, "type": t} for n, t in _COLUMN.findall(model.code)]
    if not cols:
        raise SystemExit(f"{model.name}: no oso.Column(...) declarations found")
    return cols


def discover(live_names: set[str], root: Path = UDM_ROOT) -> list[Model]:
    """Every model the repo declares. `live_names` are the platform's pgf_monitor models, needed so
    the union keeps the ones whose function has since left the registry."""
    out: list[Model] = []
    for path in sorted([*root.glob("*/*.py"), *root.glob("*/*.sql")]):
        if path.stem == TEMPLATE_NAME:
            continue  # the template; its own table is retired, holds pre-cutover history
        language = "sql" if path.suffix == ".sql" else "python"
        out.append(Model(path.parent.name, path.stem, path.read_text(), language))
    metrics = render_functions()
    out += [Model("pgf_monitor", n, code, incremental=True) for n, code in metrics.items()]
    kept = sorted(set(metrics) | {n for n in live_names if n.startswith(PREFIX)})
    union = render_union(TEMPLATE.read_text(), kept)
    out.append(Model("pgf_monitor", READINGS_ALL, union, "sql"))
    unknown = {m.dataset for m in out} - set(DATASETS)
    if unknown:
        raise SystemExit(f"udms/ folder(s) not pinned in DATASETS: {sorted(unknown)}")
    return out


def live_models(name: str) -> dict[str, dict]:
    """{model name: node} for a pinned dataset, after checking it is still the one we pinned."""
    pinned = DATASETS[name]
    d = _gql(
        "query($w:JSON){ datasets(first:1, where:$w){ edges{ node{ id name type } } } }",
        {"w": {"id": {"eq": pinned.id}}},
    )["datasets"]["edges"]
    if not d or d[0]["node"]["name"] != name or d[0]["node"]["type"] != "USER_MODEL":
        raise SystemExit(f"pinned dataset {name} {pinned.id} is missing or no longer matches")
    models: dict[str, dict] = {}
    after = None
    while True:
        page = _gql(
            "query($w:JSON,$a:String){ dataModels(first:100, after:$a, where:$w){ "
            "pageInfo{ hasNextPage endCursor } edges{ node{ id name "
            "latestRevision{ revisionNumber } "
            "latestRelease{ revision{ kind code } } } } } }",
            {"w": {"dataset_id": {"eq": pinned.id}}, "a": after},
        )["dataModels"]
        models.update({e["node"]["name"]: e["node"] for e in page["edges"]})
        if not page["pageInfo"]["hasNextPage"]:
            return models
        after = page["pageInfo"]["endCursor"]


def _released(node: dict | None) -> dict:
    return ((node or {}).get("latestRelease") or {}).get("revision") or {}


def plan(models: list[Model], live: dict[str, dict]) -> list[Model]:
    """The models whose code is not what is released, refusing any that would lose history."""
    changed = []
    for m in models:
        released = _released(live.get(m.name))
        # Against what is RELEASED, not the latest revision: a revision whose release failed would
        # otherwise read as unchanged forever while the platform kept running the old code.
        if released.get("code") == m.code:
            continue
        if released and m.incremental:
            if released["kind"] != "INCREMENTAL_BY_UNIQUE_KEY":
                raise SystemExit(f"{m.name}: released as {released['kind']}, expected incremental")
            if _COLUMN.findall(released["code"]) != _COLUMN.findall(m.code):
                raise SystemExit(
                    f"{m.name}: columns changed on an append-only table; release it by hand"
                )
        changed.append(m)
    return changed


def _candidate(dataset_id: str, where: dict) -> dict | None:
    d = _gql(
        "query($w:JSON,$c:JSON){ datasets(first:1, where:$w){ edges{ node{ "
        "releaseCandidates(first:1, where:$c){ edges{ node{ id status commitBlockers "
        "createdBy{ email } latestCheckFindings{ check message dataModel{ name } } "
        "} } } } } } }",
        {"w": {"id": {"eq": dataset_id}}, "c": where},
    )
    edges = d["datasets"]["edges"][0]["node"]["releaseCandidates"]["edges"]
    return edges[0]["node"] if edges else None


def refuse_foreign_candidate(dataset_id: str) -> None:
    pending = _candidate(dataset_id, {"status": {"eq": "open"}})
    if pending:
        who = (pending.get("createdBy") or {}).get("email", "unknown")
        raise SystemExit(
            f"a pending release {pending['id']} (by {who}) is already open on this dataset; "
            "commit or close it first, staging now would replace its contents"
        )


def release(
    org_id: str, dataset: str, changed: list[Model], live: dict[str, dict], polls: int = 90
) -> list[str]:
    """Create the revisions, stage them as one release, wait for its check, commit. Returns ids."""
    dataset_id = DATASETS[dataset].id
    refuse_foreign_candidate(dataset_id)
    staged = []
    for m in changed:
        node = live.get(m.name)
        if node is None:
            created = _mutate(
                "createDataModel",
                "CreateDataModelInput",
                {"orgId": org_id, "datasetId": dataset_id, "name": m.name, "isEnabled": True},
                "dataModel{ id }",
            )["dataModel"]
            node = {"id": created["id"]}
            print(f"{m.name}: created model")
        revision = {
            "dataModelId": node["id"],
            "name": m.name,
            "language": m.language,
            "code": m.code,
            "schema": schema_of(m),
            "kind": "INCREMENTAL_BY_UNIQUE_KEY" if m.incremental else "FULL",
            "description": f"Deployed from filecoin-project/pgf-monitor {_sha()}",
            "cron": "",
            "expectedRevisionNumber": (node.get("latestRevision") or {}).get("revisionNumber", 0),
        }
        if m.incremental:
            revision["kindOptions"] = {"uniqueKeyColumns": READING_KEY}
        rev = _mutate(
            "createDataModelRevision",
            "CreateDataModelRevisionInput",
            revision,
            "dataModelRevision{ id }",
        )["dataModelRevision"]
        entry = {"dataModelId": node["id"], "dataModelRevisionId": rev["id"]}
        if m.incremental and _released(node):
            entry |= {"forwardsOnly": True, "forwardsOnlyDefaults": []}
        staged.append(entry)

    candidate = _mutate(
        "stageDatasetRelease",
        "StageDatasetReleaseInput",
        {"datasetId": dataset_id, "revisions": staged, "description": f"pgf-monitor {_sha()}"},
        "candidate{ id }",
    )["candidate"]["id"]
    for _ in range(polls):
        time.sleep(10)
        state = _candidate(dataset_id, {"id": {"eq": candidate}}) or {}
        blockers = set(state.get("commitBlockers") or [])
        if not blockers:
            break
        if not blockers <= {"CHECK_NOT_RUN", "CHECK_RUNNING"}:
            for f in state.get("latestCheckFindings") or []:
                where = (f.get("dataModel") or {}).get("name", "release")
                print(f"FINDING {where} [{f['check']}]: {f['message']}")
            _close(candidate)
            raise SystemExit(f"release check refused: {sorted(blockers)}; nothing was released")
    else:
        _close(candidate)
        raise SystemExit("release check did not finish; nothing was released")
    _mutate("commitDatasetRelease", "CommitDatasetReleaseInput", {"candidateId": candidate}, "")
    print(f"{dataset}: released {', '.join(m.name for m in changed)}")
    return [e["dataModelId"] for e in staged]


def _close(candidate_id: str) -> None:
    """Never leave our own candidate open: it would block every later deploy."""
    _mutate(
        "closeDatasetReleaseCandidate",
        "CloseDatasetReleaseCandidateInput",
        {"candidateId": candidate_id},
        "",
    )


def _sha() -> str:
    return os.environ.get("GITHUB_SHA", "local")[:7]


def run_and_wait(dataset_id: str, model_ids: list[str], polls: int = 90) -> None:
    d = _mutate(
        "createUserModelRunRequest",
        "CreateUserModelRunRequestInput",
        {"datasetId": dataset_id, "selectedModels": model_ids},
        "runGroup{ runs(first:100){ edges{ node{ id } } } }",
    )
    # Run requests return a run GROUP since OSO's 2026-08 migration; the runs are inside it.
    edges = (((d.get("runGroup") or {}).get("runs") or {}).get("edges")) or []
    if not edges:
        raise SystemExit(f"run request returned no run: {d.get('message')!r}")
    ids = [e["node"]["id"] for e in edges]
    for _ in range(polls):
        time.sleep(10)
        runs = _gql(
            "query($w:JSON){ runs(first:100, where:$w){ edges{ node{ id status logsUrl } } } }",
            {"w": {"id": {"in": ids}}},
        )["runs"]["edges"]
        if len(runs) == len(ids) and all(r["node"]["status"] in _TERMINAL for r in runs):
            bad = [r["node"] for r in runs if r["node"]["status"] != "SUCCESS"]
            if bad:
                raise SystemExit("\n".join(f"run {b['status']}: {b.get('logsUrl')}" for b in bad))
            print(f"{len(ids)} run(s) succeeded")
            return
    raise SystemExit(f"runs not finished after {polls * 10}s: {ids}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="deploy_udms")
    ap.add_argument("--oso-org", required=True)
    ap.add_argument("--dataset", choices=sorted(DATASETS), help="default: all of them")
    ap.add_argument("--run", action="store_true", help="run what was released and wait for it")
    ap.add_argument("--dry-run", action="store_true", help="report the changes, write nothing")
    args = ap.parse_args(argv)
    if not os.environ.get("OSO_API_KEY"):
        print("OSO_API_KEY is not set", file=sys.stderr)
        return 1
    live = {name: live_models(name) for name in DATASETS}
    models = discover(set(live["pgf_monitor"]))
    for m in models:
        schema_of(m)  # fail before touching the platform
    declared = {m.name for m in models}
    for gone in sorted(
        n for n in live["pgf_monitor"] if n.startswith(PREFIX) and n not in declared
    ):
        print(f"{gone}: not in the registry any more; kept for its history")
    for dataset in [args.dataset] if args.dataset else list(DATASETS):
        mine = [m for m in models if m.dataset == dataset]
        changed = plan(mine, live[dataset])
        print(f"{dataset}: {len(mine)} models, {len(changed)} changed")
        for m in changed:
            verb = "change" if _released(live[dataset].get(m.name)) else "create"
            print(f"  {verb} {m.name}")
        if args.dry_run or not changed:
            continue
        ids = release(args.oso_org, dataset, changed, live[dataset])
        if args.run:
            run_and_wait(DATASETS[dataset].id, ids)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
