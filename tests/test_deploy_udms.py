"""The deploy guards that keep hourly history and other people's pending releases safe."""

import pytest

from scripts import deploy_udms as d

CODE = 'oso.Column(name="a", type="double")'


def _live(code=CODE, kind="INCREMENTAL_BY_UNIQUE_KEY"):
    revision = {"code": code, "kind": kind}
    return {
        "id": "m1",
        "latestRevision": {"revisionNumber": 3},
        "latestRelease": {"revision": revision},
    }


def _model(code=CODE):
    return d.Model("pgf_monitor", "pgf_m__a__x", code, incremental=True)


def test_unchanged_code_is_left_alone():
    assert d.plan([_model()], {"pgf_m__a__x": _live()}) == []


def test_an_unreleased_revision_counts_as_changed():
    node = {"id": "m1", "latestRevision": {"revisionNumber": 1}, "latestRelease": None}
    assert d.plan([_model()], {"pgf_m__a__x": node}) == [_model()]


@pytest.mark.parametrize(
    "live", [_live('oso.Column(name="b", type="double")'), _live("old", kind="FULL")]
)
def test_a_change_that_would_rebuild_history_is_refused(live):
    with pytest.raises(SystemExit):
        d.plan([_model()], {"pgf_m__a__x": live})


def test_retired_metrics_stay_in_the_union():
    models = {m.name: m for m in d.discover({"pgf_m__gone__metric", "pgf_kernel_metrics"})}
    assert "pgf_m__gone__metric WHERE" in models[d.READINGS_ALL].code
    assert "pgf_m__gone__metric" not in models
    assert d.TEMPLATE_NAME not in models


class _Api:
    """Answers the release mutations; `blockers` is what each check poll reports."""

    def __init__(self, blockers, pending=None):
        self.blockers, self.pending, self.sent = list(blockers), pending, []

    def mutate(self, name, input_type, value, fields):
        self.sent.append((name, value))
        return {
            "createDataModel": {"dataModel": {"id": "new"}},
            "createDataModelRevision": {"dataModelRevision": {"id": "r"}},
            "stageDatasetRelease": {"candidate": {"id": "c"}},
        }.get(name, {})

    def candidate(self, dataset_id, where):
        if "status" in where:
            return self.pending
        return {"commitBlockers": self.blockers.pop(0)}

    def names(self):
        return [n for n, _ in self.sent]


@pytest.fixture
def api(monkeypatch):
    def install(blockers=(), pending=None):
        fake = _Api(blockers, pending)
        monkeypatch.setattr(d, "_mutate", fake.mutate)
        monkeypatch.setattr(d, "_candidate", fake.candidate)
        monkeypatch.setattr(d.time, "sleep", lambda _: None)
        return fake

    return install


def test_changing_a_released_hourly_model_keeps_its_rows(api):
    fake = api([["CHECK_RUNNING"], []])
    d.release("org", "pgf_monitor", [_model(CODE + "  # new")], {"pgf_m__a__x": _live()})
    staged = dict(fake.sent)["stageDatasetRelease"]["revisions"][0]
    assert staged["forwardsOnly"] is True
    revision = dict(fake.sent)["createDataModelRevision"]
    assert revision["expectedRevisionNumber"] == 3
    assert revision["kindOptions"] == {"uniqueKeyColumns": d.READING_KEY}
    assert fake.names()[-1] == "commitDatasetRelease"


def test_a_failed_check_releases_nothing_and_leaves_nothing_open(api):
    fake = api([["CHECK_FAILED"]])
    with pytest.raises(SystemExit, match="nothing was released"):
        d.release("org", "pgf_monitor", [_model()], {})
    assert "commitDatasetRelease" not in fake.names()
    assert fake.names()[-1] == "closeDatasetReleaseCandidate"


def test_somebody_elses_pending_release_is_not_replaced(api):
    fake = api(pending={"id": "theirs", "createdBy": {"email": "k@example.com"}})
    with pytest.raises(SystemExit, match="already open"):
        d.release("org", "pgf_monitor", [_model()], {})
    assert fake.sent == []
