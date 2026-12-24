"""Offline pipeline regressions: real files, rankings, graph and citation checks."""
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from backend.app.services.answer_generation_service import AnswerGenerationService
from backend.app.services.citation_validation_service import CitationValidationService
from backend.app.services.evidence_collector_service import EvidenceCollectorService
from backend.app.services.evidence_evaluation_service import EvidenceEvaluationService
from backend.app.services.investigation_graph import InvestigationGraphService
from backend.app.services.query_analyzer_service import QueryAnalyzerService
from backend.app.services.repository_inventory_service import RepositoryInventoryService
from backend.app.services.repository_search_service import RepositorySearchService
from backend.app.services.retrieval_service import RetrievalService


def test_one_read_per_file_and_runtime_before_early_noise(tmp_path, monkeypatch):
    (tmp_path / "README.md").write_text("checkout session\n" * 100)
    (tmp_path / "payment-service.js").write_text("function checkoutSession() {}\nconst other = 2;")
    (tmp_path / "main-HIOYHFQA.js").write_text("checkout session")
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "x.js").write_text("checkout session")
    original = Path.read_text
    reads = []

    def counted(path, **kwargs):
        reads.append(path.name)
        return original(path, **kwargs)

    monkeypatch.setattr(Path, "read_text", counted)
    hits = RepositorySearchService().search_many(str(tmp_path), ["checkout session", "other"], 1)
    assert [hit["line"] for hit in hits] == [1, 2]
    assert {hit["file"] for hit in hits} == {"payment-service.js"}
    assert sorted(reads) == ["README.md", "payment-service.js"]


def test_file_path_can_retrieve_code_without_matching_file_contents(tmp_path):
    (tmp_path / "worker.py").write_text("def run():\n    return 7")
    hits = RetrievalService._search_text(str(tmp_path), ["worker.py"])
    assert hits[0]["text"] == "def run():\n    return 7"
    assert hits[0]["end_line"] == 2
    assert not RepositorySearchService().search_text(str(tmp_path), "worker.py")


def test_metadata_cannot_displace_source():
    results = {"symbols": [{"name": "loadCart", "file": f"{i}.ts", "start_line": 1,
                            "end_line": 5} for i in range(25)],
               "source_context": [{"file": "cart.ts", "start_line": 1, "end_line": 1,
                                   "source": "function loadCart() {}"}]}
    evidence = EvidenceCollectorService().collect(
        {"query": "Find loadCart", "results": results}, max_evidence=1, require_source=True
    )["evidence"]
    assert evidence[0]["file"] == "cart.ts"


def test_empty_analyzer_plan_keeps_user_identifiers():
    graph = InvestigationGraphService.__new__(InvestigationGraphService)
    plan = graph._plan_retrieval_node({"query": "How does loadCart call sync_cart?", "query_analysis": {}})
    assert plan["planned_queries"]["symbol_queries"] == ["loadCart", "sync_cart"]
    assert "How" not in plan["planned_queries"]["text_queries"]


def test_late_matching_body_is_not_truncated_away():
    snippet = "def pay():\n" + "    log()\n" * 300 + "    verify_signature()"
    excerpt = AnswerGenerationService._focused_excerpt(snippet, "How does verify_signature work?")
    assert "def pay" in excerpt and "verify_signature" in excerpt
    assert len(excerpt) <= AnswerGenerationService.MAX_SNIPPET_LENGTH


def test_inventory_detects_rename_with_unchanged_mtime(tmp_path):
    source = tmp_path / "a.py"
    source.write_text("def hello(): pass")
    inventory = RepositoryInventoryService()
    assert "a.py" in inventory.scan(str(tmp_path)).file_paths
    source.rename(tmp_path / "b.py")
    assert inventory.scan(str(tmp_path)).file_paths == ["b.py"]


@pytest.mark.parametrize("name, expected", [("loadCart", "high"), ("absentCart", "insufficient")])
def test_full_graph_with_failed_model_and_no_vector_or_symbol_hits(tmp_path, name, expected):
    (tmp_path / "cart.js").write_text("function loadCart() {\n  return [];\n}")
    repo = SimpleNamespace(id=9, local_path=str(tmp_path), name="sample", url="https://example.com")
    db = Mock()
    db.get.return_value = repo
    analyzer = Mock()
    analyzer.analyze_with_fallback.side_effect = QueryAnalyzerService._deterministic_fallback
    semantic = Mock()
    semantic.search.return_value = []
    retrieval = RetrievalService(semantic, analyzer)
    retrieval._search_symbols = Mock(return_value=[])
    retrieval._search_imports = Mock(return_value=[])
    llm = Mock()
    llm.generate_structured.side_effect = RuntimeError("429 rate limit")
    graph = InvestigationGraphService(retrieval, analyzer, AnswerGenerationService(llm),
                                      EvidenceEvaluationService(llm), CitationValidationService())
    with patch("backend.app.services.investigation_graph.ensure_local_copy"):
        response = graph.run(db, 9, f"Where is {name} defined?")
    assert response.investigation.confidence == expected
    if expected == "high":
        semantic.search.assert_not_called()
        llm.generate_structured.assert_not_called()
        analyzer.analyze_with_fallback.assert_not_called()
        assert response.evidence_summary["citation_validation"]["validation_status"] == "verified"
        assert response.investigation.citations[0].file == "cart.js"
        assert "loadCart" in response.investigation.answer
    else:
        assert not response.investigation.citations
        assert not response.evidence_summary["source_leads"]

def test_fallback_requires_real_declaration_and_matching_disk_content(tmp_path):
    graph = InvestigationGraphService.__new__(InvestigationGraphService)
    graph.citation_validation_service = CitationValidationService()
    source = tmp_path / "jobs.py"
    item = dict(file="jobs.py", start_line=1, end_line=3, repository_id=1, evidence_id="E1")
    state = dict(query="Explain run_job", repository_path=str(tmp_path), repository_id=1,
                 accumulated_evidence=[item], evidence_evaluation={
                     "flow_stages": [{"present": True, "evidence_ids": ["E1"]}]})
    item["snippet"] = '"""Example:\ndef run_job(): pass\n"""'
    source.write_text(item["snippet"])
    assert not graph._definition_answer(state, graph._source_leads(state))
    source.write_text("def run_job():\n    value = 1\n    return value")
    assert not graph._source_leads(state)
    item["snippet"] = source.read_text()
    answer, validation = graph._definition_answer(state, graph._source_leads(state))
    assert answer.confidence == "partial"
    assert validation["validation_status"] == "verified"

def test_named_file_needs_its_own_evidence():
    evaluator = EvidenceEvaluationService(Mock())
    question = "Explain src/worker.tsx"
    evidence = [{"file": "other/worker.tsx", "snippet": "export function worker() {}"}]
    assert evaluator.evaluate(question, evidence, "file_explanation").sufficiency == "insufficient"
    evidence[0]["file"] = "src/worker.tsx"
    assert evaluator.evaluate(question, evidence, "file_explanation").sufficiency == "sufficient"
    assert not QueryAnalyzerService.requested_files("How is Node.js used?")


def test_rate_limit_is_not_retried_by_analyzer():
    llm = Mock()
    llm.generate_structured.side_effect = RuntimeError("429 rate limit")
    result = QueryAnalyzerService(llm).analyze_with_fallback("Explain loadCart")
    assert result.symbol_queries == ["loadCart"]
    assert llm.generate_structured.call_count == 1


def test_bulk_uses_graph_and_keeps_rate_limit_stop():
    from backend.app.models.investigation_answer import InvestigationAnswer, InvestigationResponse
    with patch("backend.app.services.vector_service.create_vector_service"), patch(
        "backend.app.services.llm_service.LLMService"
    ):
        from backend.app import main

    db = Mock()
    db.get.return_value = SimpleNamespace(id=1, name="repo", url="example")
    response = InvestigationResponse(
        repository={}, query="one", investigation=InvestigationAnswer(
            question="one", answer="Found", confidence="partial"),
        evidence_summary={"citation_validation": {"validation_status": "verified"},
                          "stage_times": {"retrieve_round_0_seconds": 0.5}},
    )
    limited = response.model_copy(update={"metadata": {"generation_error": "rate_limit"}})
    with patch.object(main.investigation_graph_service, "run", side_effect=[response, limited]) as run:
        result = main.investigate_repository_bulk(1, ["one", "two", "three"], 0, db)
    assert run.call_count == 2
    assert [r["status"] for r in result["results"]] == ["success", "error", "skipped"]
    assert result["results"][0]["evidence_summary"]["citation_validation"]["validation_status"] == "verified"
    assert result["results"][0]["stage_times"]["retrieval_seconds"] == 0.5


def test_real_index_call_traversal_reindex_and_vectors(tmp_path):
    from sqlalchemy import create_engine, select
    from sqlalchemy.orm import Session
    from backend.app.core.database import Base
    from backend.app.models.repository import Repository
    from backend.app.models.repository_file import RepositoryFile
    from backend.app.services.code_indexer import CodeIndexer
    from backend.app.services.code_chunk_service import CodeChunkService
    from backend.app.services.code_search_service import CodeSearchService
    from backend.app.services.vector_indexing_service import VectorIndexingService

    (tmp_path / "billing.py").write_text(
        "class Billing:\n"
        "    def calculateTotal(self):\n"
        "        def nested():\n"
        "            audit()\n"
        "        return self.tax_rate()\n"
        "    def tax_rate(self):\n"
        "        return 0.05\n"
    )
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add_all([Repository(id=i, name=str(i), url=str(i)) for i in (1, 2)])
        db.commit()
        indexer = CodeIndexer()
        for repo_id in (2, 1, 1):
            stats = indexer.index_repository(db, repo_id, str(tmp_path))
            assert stats["indexed_symbols"] == 4
            assert stats["indexed_calls"] == 2
        assert len(db.scalars(select(RepositoryFile)).all()) == 2
        retrieval = RetrievalService(Mock(), Mock())
        hits = CodeSearchService().search(db, 1, "calculateTotal")
        assert len(hits) == 1
        calls = retrieval.code_relationship_service.get_calls(db, 1, "calculateTotal")
        assert [call["called_name"] for call in calls] == ["self.tax_rate"]
        assert len(calls[0]["possible_targets"]) == 1
        extra = retrieval._targeted_flow_retrieval(db, 1, str(tmp_path), hits, [])
        assert "return 0.05" in extra[0]["source"]
        chunks = CodeChunkService().create_chunks(db, 1, str(tmp_path))
        store, embed = Mock(), Mock()
        store.existing_ids.return_value = set()
        embed.embed_many.side_effect = lambda texts: [[0.1] for text in texts]
        vectors = VectorIndexingService(embed, store)
        result = vectors.index_chunks(db, 1)
        assert result["done"] and result["chunks_indexed"] == len(chunks) > 0
        texts = embed.embed_many.call_args.args[0]
        assert any("calculate total" in t and "billing.py" in t for t in texts)
        store.existing_ids.return_value = {c.id for c in chunks}
        assert vectors.index_chunks(db, 1)["chunks_indexed"] == 0
        assert embed.embed_many.call_count == 1


def test_chunking_includes_module_code_and_long_function_tail(tmp_path):
    from backend.app.services.code_chunk_service import CodeChunkService
    path = tmp_path / "example.py"
    lines = ["register_route()", "def handle():"] + ["    step()"] * 100 + [
        "    persist_result()", "start_server()"]
    path.write_text("\n".join(lines))
    symbol = SimpleNamespace(id=8, start_line=2, end_line=103, symbol_type="function")
    chunks = CodeChunkService()._create_symbol_chunks(1, 1, path, [symbol])
    assert any("register_route" in c.content and c.symbol_id is None for c in chunks)
    assert any("persist_result" in c.content and c.symbol_id == 8 for c in chunks)
    assert any("start_server" in c.content and c.symbol_id is None for c in chunks)
    for chunk in chunks:
        assert chunk.content == "\n".join(lines[chunk.start_line - 1:chunk.end_line])
        assert chunk.end_line - chunk.start_line < 44


def test_model_outage_is_not_displayed_as_missing_evidence():
    from frontend.components.investigation_view import _result_status

    result = {"investigation": {"confidence": "insufficient"}, "metadata": {}}
    assert _result_status(result) == "insufficient"
    result["metadata"]["generation_error"] = "rate_limit"
    assert _result_status(result) == "model rate limited"
    result["investigation"]["confidence"] = "partial"
    assert _result_status(result) == "partial"
