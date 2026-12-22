import csv
import io

import oso
import pyarrow as pa

URL = "https://raw.githubusercontent.com/filecoin-project/pgf-monitor/main/data/kernel_functions.csv"
COLUMNS = ["kernel_id", "tier", "category", "sub_category", "function", "value"]


@oso.model(
    external_origins=["https://raw.githubusercontent.com"],
    capabilities=oso.Capabilities(fetch=True),
    columns=[
        oso.Column(name="kernel_id", type="varchar"),
        oso.Column(name="tier", type="varchar"),
        oso.Column(name="category", type="varchar"),
        oso.Column(name="sub_category", type="varchar"),
        oso.Column(name="function", type="varchar"),
        oso.Column(name="value", type="varchar"),
    ],
)
async def pgf_kernel_functions(context: oso.AsyncContext) -> oso.DataFrame:
    res = await context.fetch(URL, headers={"user-agent": "oso-pgf-monitor"}, timeout=60)
    if res.status != 200:
        raise RuntimeError("kernel_functions.csv: HTTP " + str(res.status))
    reader = csv.DictReader(io.StringIO(str(res.text())))
    if reader.fieldnames != COLUMNS:
        raise RuntimeError("kernel_functions.csv: unexpected header " + str(reader.fieldnames))
    rows = [{name: (row[name] if row[name] != "" else None) for name in COLUMNS} for row in reader]
    if not rows:
        raise RuntimeError("kernel_functions.csv has no rows")
    return pa.Table.from_pylist(rows, schema=pa.schema([(name, pa.string()) for name in COLUMNS]))
