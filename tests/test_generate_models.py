"""The generated hourly models. Their tables cannot be refetched, so names and columns are frozen."""

import hashlib

import pytest

from scripts import generate_models as gen

MODELS = gen.render_functions()


def test_every_model_compiles_and_names_its_own_function():
    for name, code in MODELS.items():
        compile(code, name, "exec")
        assert f"async def {name}(" in code
        assert len(name) <= gen.MAX_NAME


def test_names_match_the_tables_already_on_artio():
    assert (
        gen.model_name("ankr", "chain-sync-rpc-mainnet-head-lag")
        == "pgf_m__ankr__chain_sync_rpc_mainnet_head_lag"
    )
    assert (
        gen.model_name("filecoin-data-portal", "network-data-portal-pipeline-freshness")
        == "pgf_m__filecoin_data_portal__network_data_portal_pipelin_84bc86"
    )


def test_rendering_matches_the_released_code():
    """Digest of a model as released on 2026-12-15. A mismatch means the next deploy re-releases
    ALL the hourly models; update it only when a template change is meant to do that."""
    code = MODELS["pgf_m__zondax__zondax_node_rpc_archival_depth"]
    assert (
        hashlib.sha256(code.encode()).hexdigest()
        == "ec27d9b3b4a7569e22d640f9626217c4c8f886e62f98727e6fd27e6ed399ee7e"
    )


def test_a_model_declares_only_what_its_function_uses():
    beryx = MODELS["pgf_m__zondax__beryx_traces_indexing_freshness"]
    assert 'secrets=["GH_API_TOKEN", "BERYX_API_TOKEN"]' in beryx
    warehouse = MODELS["pgf_m__filoz__curio_porep_miner_power_share"]
    assert 'depends_on=["filecoin.probelab.miner_power_by_agent"]' in warehouse
    assert 'external_origins=["https://api.github.com"]' in warehouse


def test_a_moved_template_anchor_fails_instead_of_rendering_a_broken_model():
    with pytest.raises(ValueError, match="anchor"):
        gen._sub("a = 1\n", "b = 1\n", "")


def test_union_reads_old_history_and_every_named_model():
    sql = gen.render_union(gen.TEMPLATE.read_text(), ["pgf_m__a__x", "pgf_m__gone__y"])
    assert sql.count("UNION ALL") == 2
    assert "pgf_monitor_readings WHERE poll_slot <" in sql
    assert "pgf_m__gone__y WHERE poll_slot >=" in sql
    assert "SELECT poll_slot, observed_at, team" in sql
