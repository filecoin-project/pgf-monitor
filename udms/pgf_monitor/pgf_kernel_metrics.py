import csv
import io

import oso
import pyarrow as pa

URL = "https://raw.githubusercontent.com/filecoin-project/pgf-monitor/main/data/kernel_metrics.csv"
COLUMNS = [
    "team", "function_id", "metric", "kernel_id", "state", "origin", "grant_ref", "oso_project_slug",
    "karma_project_id", "karma_project_slug", "funded_project_name", "source_host", "repos", "cadence",
    "sla_statement",
]


@oso.model(
    external_origins=["https://raw.githubusercontent.com"],
    capabilities=oso.Capabilities(fetch=True),
    columns=[
        oso.Column(name="team", type="varchar"),
        oso.Column(name="function_id", type="varchar"),
        oso.Column(name="metric", type="varchar"),
        oso.Column(name="kernel_id", type="varchar"),
        oso.Column(name="state", type="varchar"),
        oso.Column(name="origin", type="varchar"),
        oso.Column(name="grant_ref", type="varchar"),
        oso.Column(name="oso_project_slug", type="varchar"),
        oso.Column(name="karma_project_id", type="varchar"),
        oso.Column(name="karma_project_slug", type="varchar"),
        oso.Column(name="funded_project_name", type="varchar"),
        oso.Column(name="source_host", type="varchar"),
        oso.Column(name="repos", type="varchar"),
        oso.Column(name="cadence", type="varchar"),
        oso.Column(name="sla_statement", type="varchar"),
    ],
)
async def pgf_kernel_metrics(context: oso.AsyncContext) -> oso.DataFrame:
    res = await context.fetch(URL, headers={"user-agent": "oso-pgf-monitor"}, timeout=60)
    if res.status != 200:
        raise RuntimeError("kernel_metrics.csv: HTTP " + str(res.status))
    reader = csv.DictReader(io.StringIO(str(res.text())))
    if reader.fieldnames != COLUMNS:
        raise RuntimeError("kernel_metrics.csv: unexpected header " + str(reader.fieldnames))
    rows = [{name: (row[name] if row[name] != "" else None) for name in COLUMNS} for row in reader]
    if not rows:
        raise RuntimeError("kernel_metrics.csv has no rows")
    return pa.Table.from_pylist(rows, schema=pa.schema([(name, pa.string()) for name in COLUMNS]))
