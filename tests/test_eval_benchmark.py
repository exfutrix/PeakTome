"""评测指标与报告生成单测：全程 Mock，不连 Qdrant、不下载模型。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def test_hit_at_k_and_mrr_formulas():
    from eval.benchmark_rag import hit_at_k, mean_reciprocal_rank

    ranked = ["a", "b", "c", "d"]
    relevant = {"c"}
    assert hit_at_k(ranked, relevant, k=3) == 1.0
    assert hit_at_k(ranked, relevant, k=2) == 0.0
    assert mean_reciprocal_rank(ranked, relevant) == pytest.approx(1.0 / 3.0)

    # 无答案查询：相关集为空 → Hit=1 当且仅当召回为空；否则 0；MRR=1 仅当空召回
    assert hit_at_k([], set(), k=3) == 1.0
    assert mean_reciprocal_rank([], set()) == 1.0
    assert hit_at_k(["a"], set(), k=3) == 0.0
    assert mean_reciprocal_rank(["a"], set()) == 0.0


def test_aggregate_mode_metrics_averages():
    from eval.benchmark_rag import ModeMetrics, aggregate_mode_metrics

    rows = [
        ModeMetrics(
            hit_at_3=1.0, mrr=1.0, retrieve_ms=10.0, rerank_ms=2.0, llm_ms=0.0, ttft_ms=0.0, token_cost=0.0
        ),
        ModeMetrics(
            hit_at_3=0.0,
            mrr=0.5,
            retrieve_ms=30.0,
            rerank_ms=4.0,
            llm_ms=100.0,
            ttft_ms=40.0,
            token_cost=0.002,
        ),
    ]
    agg = aggregate_mode_metrics(rows)
    assert agg.hit_at_3 == pytest.approx(0.5)
    assert agg.mrr == pytest.approx(0.75)
    assert agg.retrieve_ms == pytest.approx(20.0)
    assert agg.rerank_ms == pytest.approx(3.0)
    assert agg.llm_ms == pytest.approx(50.0)
    assert agg.ttft_ms == pytest.approx(20.0)
    assert agg.token_cost == pytest.approx(0.001)


def test_render_markdown_report_contains_header_and_table():
    from eval.benchmark_rag import ModeMetrics, render_markdown_report

    comparison = {
        "keyword": ModeMetrics(hit_at_3=0.4, mrr=0.35, retrieve_ms=1.2, rerank_ms=0.0, llm_ms=0.0),
        "vector": ModeMetrics(hit_at_3=0.6, mrr=0.55, retrieve_ms=5.0, rerank_ms=0.0, llm_ms=0.0),
        "hybrid+rerank": ModeMetrics(
            hit_at_3=0.8,
            mrr=0.72,
            retrieve_ms=6.0,
            rerank_ms=3.5,
            llm_ms=120.0,
            ttft_ms=45.0,
            token_cost=0.0012,
        ),
    }
    md = render_markdown_report(
        comparison,
        dataset_path="eval/eval_queries.json",
        query_count=50,
        run_mode="offline-memory",
        embed_backend="mock",
        qdrant_url=":memory:",
        notes="unit-test fixture",
        llm_sample={
            "n": 3,
            "avg_ttft_ms": 45.0,
            "avg_token_cost": 0.0012,
            "avg_total_tokens": 320,
            "corpus_source": "eval_queries synthetic",
        },
    )
    assert "eval/eval_queries.json" in md
    assert "offline-memory" in md
    assert "Hit@3" in md
    assert "MRR" in md
    assert "hybrid+rerank" in md
    assert "检索" in md or "retrieve" in md.lower()
    assert "重排" in md or "rerank" in md.lower()
    assert "TTFT" in md
    assert "Token" in md or "token" in md
    # 禁止看起来像写死假表却不标注来源
    assert "运行模式" in md or "run_mode" in md.lower() or "模式" in md


def test_eval_queries_json_has_fifty_labeled_queries():
    path = ROOT / "eval" / "eval_queries.json"
    assert path.is_file(), "missing eval/eval_queries.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    queries = data["queries"]
    assert len(queries) == 50
    cats = {q["category"] for q in queries}
    assert {"semantic", "term", "timestamp", "no_answer"} <= cats
    corpus_ids = {d["video_id"] for d in data["corpus"]}
    for q in queries:
        assert "query" in q and "relevant_ids" in q
        if q["category"] == "no_answer":
            assert q["relevant_ids"] == []
        else:
            assert q["relevant_ids"], q
            assert set(q["relevant_ids"]) <= corpus_ids


def test_benchmark_offline_runs_three_modes_without_network(tmp_path):
    """离线内存 Qdrant：真实检索/打分逻辑，但 Mock 嵌入，不外网。"""
    from eval.benchmark_rag import run_benchmark

    out = tmp_path / "report.md"
    summary = run_benchmark(
        live=False,
        embed_backend="mock",
        report_path=out,
        top_k=3,
    )
    assert set(summary["modes"]) == {"keyword", "vector", "hybrid+rerank"}
    for mode, metrics in summary["modes"].items():
        assert 0.0 <= metrics["hit_at_3"] <= 1.0
        assert 0.0 <= metrics["mrr"] <= 1.0
        assert metrics["retrieve_ms"] >= 0.0
    assert out.is_file()
    text = out.read_text(encoding="utf-8")
    assert "offline" in text.lower() or "内存" in text
    assert summary["query_count"] == 50


def test_docker_compose_and_dockerfile_static_guards():
    """静态校验：无硬编码密钥、编排 peaktome-api + qdrant、字段对齐 .env.example。"""
    from eval.docker_guards import validate_deploy_files

    issues = validate_deploy_files(ROOT)
    assert issues == [], issues


def test_docker_compose_qdrant_healthcheck_not_fake_exit_zero():
    from eval.docker_guards import qdrant_healthcheck_issues

    issues = qdrant_healthcheck_issues(ROOT / "docker-compose.yml")
    assert issues == [], issues
