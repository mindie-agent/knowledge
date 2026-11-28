"""Local corpus reads preserve graded retrieval across checkout line endings."""
from pathlib import Path

import pytest
from graded_fixture import OBSERVED, unit
from mindie_knowledge.graded.index import RoutingIndex
from mindie_knowledge.graded.maintenance import build_routing_index, lint_corpus


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_local_corpus_retrieves_child_and_inherited_rules(tmp_path, newline):
    parent = unit("unit-parent")
    child = unit("unit-child", parents=[parent.id])
    for value in (parent, child):
        path = tmp_path / value.path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(value.render().replace("\n", newline).encode("utf-8"))

    index = RoutingIndex.from_root(tmp_path)
    result = index.query("graph", conditions=OBSERVED)
    assert child.id in {row["id"] for row in result["results"]}
    assert index.closure[child.id] == [parent.id]
    assert index.units[child.id].body == child.body


def test_vllm_ascend_pd_disaggregation_graded_units_top1_recall_and_closure():
    corpus_root = Path(__file__).resolve().parents[2] / "knowledge-vllm-ascend"
    if not (corpus_root / "index" / "routing-manifest.json").is_file():
        pytest.skip("sibling knowledge-vllm-ascend checkout not present")

    check_report = build_routing_index(corpus_root, check=True)
    assert check_report["ok"] is True, check_report["errors"]
    lint_report = lint_corpus(corpus_root)
    assert lint_report["valid"] is True, lint_report["errors"]

    index = RoutingIndex.from_root(corpus_root)
    conditions = {"repository": "vllm-ascend", "npu_model": "Ascend910B"}

    queries_and_expected = [
        (
            "KVConnectorBase_V1 wait_for_layer_load start_load_kv MooncakeConnector block_stride N-1",
            "unit-vllm-ascend-pd-kv-connector-layout-and-handoff-invariants",
        ),
        (
            "CircularBufferSpec MambaSpec KVCacheTensor layer_stride DCP cp_kv_cache_interleave_size mooncake_hybrid_connector",
            "unit-vllm-ascend-pd-connector-layout-compatibility-audit-sop",
        ),
        (
            "load_balance_proxy_server_example kv_transfer_params WAITING_FOR_REMOTE_KVS kv_producer kv_consumer",
            "unit-vllm-ascend-pd-serving-launch-and-transfer-acceptance-sop",
        ),
        (
            "PD accuracy debug gibberish repeated_ngram punctuation_run sentinel fill 2x2 ablation matrix step-0 logits",
            "unit-vllm-ascend-pd-accuracy-topdown-bottomup-diagnosis-workflow",
        ),
    ]

    for query_text, expected_id in queries_and_expected:
        response = index.query(query_text, conditions=conditions, limit=5, token_budget=1600)
        assert response["results"], f"No results for {query_text!r}"
        assert response["results"][0]["id"] == expected_id
        assert response["cards"][0]["id"] == expected_id
        assert response["cards"][0]["ready_to_apply"] is True
        closure = index.explain_closure([expected_id], conditions=conditions, token_budget=4096)
        assert closure["unresolved"] == []
        assert any(item["id"] == expected_id and item["ready_to_apply"] is True for item in closure["units"])


def test_minimax_h3_omni_can_read_mindie_sd_recipe_as_reference():
    recipe_id = "unit-mindie-sd-hunyuanvideo-cogvideox-and-minimax-h3-optimization-recipe-sop"
    parent = unit("unit-mindie-sd-runtime", conditions={"framework": "mindie-sd"})
    recipe = unit(
        recipe_id, parents=[parent.id], revision=1,
        conditions={"framework": "mindie-sd", "hardware": ["Ascend 950PR/DT"]},
        domain_path="mindie-sd/models/recipes", title="MiniMax-H3 diffusion tuning",
        body="MiniMax-H3 multi-rank communication and distributed-layerwise-offload tuning.\n",
    )
    index = RoutingIndex([recipe, parent])
    observed = {"framework": "vllm-omni", "hardware": "Ascend 950PR/DT"}
    query = "MiniMax-H3 distributed-layerwise-offload"
    ref = f"mindie://mindie-sd/units/{recipe_id}@1"

    strict = index.query(query, conditions=observed, include_unknown=True)
    assert recipe_id not in {row["id"] for row in strict["results"]}
    assert index.explain_closure([ref], conditions=observed)["units"] == []

    found = index.query(query, conditions=observed, intent="reference")
    candidate, = found["reference_cards"]
    assert candidate["id"] == recipe_id
    assert candidate["match_status"] == "mismatched"
    assert candidate["ready_to_apply"] is False
    assert "content" not in candidate

    loaded = index.explain_closure([ref], conditions=observed, domain="mindie-sd", intent="reference")
    read, = loaded["units"]
    assert read["content"] == recipe.body
    assert read["conditions"]["framework"] == "mindie-sd"
    assert read["ready_to_apply"] is False
    assert loaded["requires"][0]["id"] == parent.id
    assert {item["id"] for item in loaded["unresolved"] if item["status"] == "condition_mismatch"} == {parent.id, recipe_id}
    for invalid in (ref.replace("@1", "@2"), ref.replace("://mindie-sd/", "://other/"), recipe_id):
        assert index.explain_closure([invalid], conditions=observed, domain="mindie-sd", intent="reference")["units"] == []

    native = {**observed, "framework": "mindie-sd"}
    assert index.explain_closure([ref], conditions=native)["units"][0]["ready_to_apply"] is True



def test_consult_reads_original_minimax_h3_recipe(tmp_path):
    from contextlib import closing
    import os

    from mindie_knowledge.loop.store import Store

    default_root = Path(__file__).resolve().parents[2] / "knowledge-mindie-sd"
    corpus_root = Path(os.environ.get("MINDIE_SD_CORPUS_ROOT", default_root))
    if not (corpus_root / "index" / "routing-manifest.json").is_file():
        if "MINDIE_SD_CORPUS_ROOT" in os.environ:
            pytest.fail(f"MindIE-SD corpus not found at {corpus_root}")
        pytest.skip("sibling knowledge-mindie-sd checkout not present")

    recipe_id = "unit-mindie-sd-hunyuanvideo-cogvideox-and-minimax-h3-optimization-recipe-sop"
    corpus = RoutingIndex.from_root(corpus_root)
    recipe = corpus.units[recipe_id]
    observed = {"framework": "vllm-omni", "hardware": "Ascend 950PR/DT"}
    with closing(Store(tmp_path, "mindie-sd")) as store:
        store.graded.install_feed(corpus.units.values(), feed_ident="fixture", source_revision="fixture")
        query = "MiniMax-H3 distributed-layerwise-offload"
        result = store.query(query, conditions=observed, intent="reference")
        card = next(card for card in result["reference_cards"] if card["id"] == recipe_id)
        assert card["ref"] == f"mindie://mindie-sd/units/{recipe_id}@{recipe.revision}"
        assert recipe_id not in {hit["id"] for hit in result["results"]}

        reference = store.explain(ref=card["ref"], conditions=observed, intent="reference")
        read, = reference["units"]
        assert read["content"] == recipe.body
        assert read["ref"] == card["ref"]
        assert read["ready_to_apply"] is False
        assert {unit["id"] for unit in reference["requires"]} == set(corpus.closure[recipe_id])
        assert all(not item["ready_to_apply"] for item in reference["requires"])

        strict = store.explain(ref=card["ref"], conditions=observed)
        assert strict["units"] == []
        assert any(item["id"] == recipe_id and item["status"] == "condition_mismatch"
                   for item in strict["unresolved"])
