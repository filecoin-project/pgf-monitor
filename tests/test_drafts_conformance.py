"""Every checked-in draft stays promotable-shaped: schema-valid after the x_draft strip,
catalogued kernel triples, valid transform SQL, renderable hourly models.
Allowlist membership is deliberately NOT enforced here (drafts declare their additions)."""

from pathlib import Path

import pytest

from fpm.drafts import promotion_problems, split_draft
from fpm.kernel import load_kernel
from scripts.generate_models import TEMPLATE, render_function

DRAFTS = sorted(Path("registry/drafts").glob("*.yaml"))


@pytest.mark.parametrize("path", DRAFTS, ids=lambda p: p.stem)
def test_draft_is_promotable_shaped(path):
    manifest, _x_draft = split_draft(path)  # raises ManifestError on schema breakage
    problems = promotion_problems(manifest, load_kernel(), allowlist=set())
    hard = [p for p in problems if "allowlist" not in p]
    assert hard == []
    # host allowlisting is validate_draft's job at promotion time, not this test's (see docstring)
    template = TEMPLATE.read_text()
    for fn in manifest.functions:
        if fn.source.kind == "http-json":
            compile(
                render_function(template, path.name, manifest.team, fn, set()), path.name, "exec"
            )


# NOTE: the 2026-07-15 pre-populated drafts were all promoted into registry/ proper;
# the drafts dir may legitimately be empty until the next batch of proposals.
