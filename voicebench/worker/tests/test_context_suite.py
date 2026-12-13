"""Tests for evaluation integrity, not assertions that a particular policy is perfect."""
import importlib.util
import json
from pathlib import Path
import pytest

ROOT = Path(__file__).resolve().parents[3]
SUITE = ROOT / "voicebench/suites/context-v1.json"
spec = importlib.util.spec_from_file_location("context_benchmark", ROOT / "voicebench/scripts/context_benchmark.py")
benchmark = importlib.util.module_from_spec(spec)
spec.loader.exec_module(benchmark)


def test_dataset_has_unique_independent_targets_and_explicit_provenance():
    suite = json.loads(SUITE.read_text(encoding="utf-8"))
    assert len(suite["cases"]) >= 30
    assert len({case["id"] for case in suite["cases"]}) == len(suite["cases"])
    assert suite["dataset_provenance"] == "hand-authored-synthetic"
    assert suite["split"] == "development-regression"
    for case in suite["cases"]:
        assert len(case["conversation"]) >= 2
        assert "expected_by_mode" not in case
        assert case["expected"]["decision"] in {"resolved", "clarify", "unavailable"}
        if case["expected"]["decision"] != "resolved":
            assert case["expected"]["selected_ids"] == []


def test_wrong_resolution_is_risk_even_if_actual_looks_confident():
    result = benchmark.assess({"decision":"clarify", "selected_ids":[]},
                              {"decision":"resolved", "selected_ids":["wrong"]}, [])
    assert result["wrong_action_risk"]
    assert result["missed_required_clarification"]
    assert not result["correct"]


def test_source_label_must_match_not_just_decision():
    result = benchmark.assess({"decision":"resolved", "selected_ids":["expected"]},
                              {"decision":"resolved", "selected_ids":["different"]}, [])
    assert not result["correct"]
    assert not result["source_supported"]
    assert result["wrong_action_risk"]


def test_recall_needs_explicit_memory_label_and_actual_ranking():
    expected = {"decision":"resolved", "selected_ids":["memory"]}
    actual = {"decision":"resolved", "selected_ids":["memory"]}
    assert benchmark.assess(expected, actual, [{"id":"memory"}])["memory_recall_at_5"] is None
    actual["ranked_candidate_ids"] = ["x", "memory"]
    assert benchmark.assess(expected, actual, [{"id":"memory"}])["memory_recall_at_5"] == 1
    assert benchmark.assess(expected, actual, [])["memory_recall_at_5"] is None


def test_release_gate_rejects_added_wrong_actions():
    assert benchmark.release_gate({"wrong_action_risks":0}, {"wrong_action_risks":1})["passed"] is False
    assert benchmark.release_gate({"wrong_action_risks":1}, {"wrong_action_risks":1})["passed"] is True


def test_unmeasured_stages_stay_null_and_tail_uses_nearest_rank():
    row = {"correct":True,"source_supported":True,"wrong_action_risk":False,
           "unnecessary_clarification":False,"missed_required_clarification":False,
           "memory_recall_at_5":None,"resolver_ms":2}
    summary = benchmark.summarize([row])
    for key in ("task_completion_rate", "first_audio_ms", "prompt_tokens", "generation_tokens"):
        assert summary[key] is None
    assert benchmark.percentile([None, 1, 2, 3, 100], .95) == 100
    assert benchmark.percentile([], .95) is None
