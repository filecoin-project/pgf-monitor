import copy
from datetime import datetime, timezone

import pytest

from fpm.domain import window_for
from fpm.manifest import load_manifest
from fpm.provision import (
    config_shape_fingerprint,
    EgressError,
    assert_egress_allowed,
    build_ingestion_config,
    config_fingerprint,
    dataset_name,
    resource_name,
)

AS_OF = datetime(2026, 7, 1, tzinfo=timezone.utc)


def _fn():
    return load_manifest("tests/fixtures/chainsafe_oso.yaml").functions[0]


def test_names_are_deterministic_and_safe():
    assert dataset_name("chainsafe", "filecoin-tvl") == dataset_name("chainsafe", "filecoin-tvl")
    assert "-" not in dataset_name("chainsafe", "filecoin-tvl")
    assert resource_name("chainsafe", "filecoin-tvl").startswith("fpm_")


def test_build_config_shape():
    fn = _fn()
    cfg = build_ingestion_config(fn, window_for(fn.sla.cadence, AS_OF), "chainsafe")
    assert cfg["client"]["base_url"] == "https://api.llama.fi"
    res = cfg["resources"][0]
    assert res["write_disposition"] == "replace"
    assert res["endpoint"]["path"] == "/v2/historicalChainTvl/Filecoin"
    assert "data_selector" not in res["endpoint"]  # path == "$" -> top-level array


def test_max_table_nesting_passed_when_set():
    # max_table_nesting is passed through to the resource when a function declares it.
    m = load_manifest("tests/fixtures/kernel_demo.yaml")
    explorer = next(f for f in m.functions if f.function_id == "mainnet-block-explorer")
    explorer = explorer.model_copy(deep=True)
    explorer.source.max_table_nesting = 2
    cfg = build_ingestion_config(explorer, window_for(explorer.sla.cadence, AS_OF), "kernel-demo")
    assert cfg["resources"][0]["max_table_nesting"] == 2
    # a function with no nesting cap -> key absent
    drand = next(f for f in m.functions if f.function_id == "randomness-beacon")
    cfg2 = build_ingestion_config(drand, window_for(drand.sla.cadence, AS_OF), "kernel-demo")
    assert "max_table_nesting" not in cfg2["resources"][0]


def test_egress_allows_declared_host():
    fn = _fn()
    assert_egress_allowed(fn, {"api.llama.fi"})  # no raise


def test_egress_refuses_unlisted_host():
    fn = _fn()
    with pytest.raises(EgressError):
        assert_egress_allowed(fn, {"example.com"})


def test_fingerprint_stable_and_window_sensitive():
    fn = _fn()
    w1 = window_for(fn.sla.cadence, AS_OF)
    assert config_fingerprint(fn, w1) == config_fingerprint(fn, w1)
    w2 = window_for(fn.sla.cadence, datetime(2026, 6, 1, tzinfo=timezone.utc))
    assert config_fingerprint(fn, w1) != config_fingerprint(fn, w2)


def test_post_params_become_json_body():
    # dlt's rest_api sends `params` as URL query params; a JSON-RPC POST needs the
    # payload in `json`. Found live 2026-07-15: Filecoin.ChainHead arrived as
    # ?id=1&method=... -> 400. POST params must translate to a request body.
    fn = _fn()
    fn = fn.model_copy(
        update={
            "source": fn.source.model_copy(
                update={
                    "method": "POST",
                    "params": {"jsonrpc": "2.0", "method": "Filecoin.ChainHead", "id": 1},
                }
            )
        }
    )
    cfg = build_ingestion_config(fn, window_for(fn.sla.cadence, AS_OF), "t")
    ep = cfg["resources"][0]["endpoint"]
    assert ep["method"] == "POST"
    assert ep["json"] == {"jsonrpc": "2.0", "method": "Filecoin.ChainHead", "id": 1}
    assert "params" not in ep


def test_auth_references_the_oso_environment_secret_by_name(monkeypatch):
    """OSO refuses an inline value on create (2026-12) and resolves `{"$type": "secret", "env":
    NAME}` against its own environment at run time. The plaintext must never be sent, even when
    the provisioning host happens to hold it."""
    monkeypatch.setenv("GH_API_TOKEN", "s3cret-value")
    fn = _fn()
    fn.source.auth_secret_ref = "GH_API_TOKEN"
    config = build_ingestion_config(fn, window_for(fn.sla.cadence, AS_OF), "chainsafe")
    assert config["client"]["auth"] == {
        "type": "bearer",
        "token": {"$type": "secret", "env": "GH_API_TOKEN"},
    }
    assert "s3cret-value" not in str(config)


def test_shape_matches_a_dataset_attached_under_the_old_marker():
    """Datasets attached before the change carry OSO's lifted-value marker. If the fingerprint
    told the two apart, every such dataset would be dropped and rebuilt on the next night."""
    fn = _fn()
    fn.source.auth_secret_ref = "GH_API_TOKEN"
    ours = build_ingestion_config(fn, window_for(fn.sla.cadence, AS_OF), "chainsafe")
    legacy = copy.deepcopy(ours)
    legacy["client"]["auth"]["token"] = {"name": "client.auth.token", "$type": "secret"}
    assert config_shape_fingerprint(ours) == config_shape_fingerprint(legacy)


def test_no_auth_block_when_none_declared():
    assert (
        "auth"
        not in build_ingestion_config(_fn(), window_for("daily", AS_OF), "chainsafe")["client"]
    )


def test_config_declares_the_paginator():
    """dlt auto-detects a paginator when none is given: GitHub's Link headers then make a
    `commits?per_page=30` fetch walk the entire history, exhausting the unauthenticated
    60 req/hour budget on one metric and failing every later GitHub metric with a 403."""
    fn = _fn()
    config = build_ingestion_config(fn, window_for(fn.sla.cadence, AS_OF), "chainsafe")
    assert config["resources"][0]["endpoint"]["paginator"] == "single_page"


def test_config_honors_a_declared_paginator():
    fn = _fn()
    fn.source.paginator = "header_link"
    config = build_ingestion_config(fn, window_for(fn.sla.cadence, AS_OF), "chainsafe")
    assert config["resources"][0]["endpoint"]["paginator"] == "header_link"
