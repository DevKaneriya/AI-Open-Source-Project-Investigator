"""Regression checks for repository lifecycle and evidence quality."""
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from fastapi import HTTPException

from backend.app.models.investigation_answer import InvestigationAnswer
from backend.app.services.citation_validation_service import CitationValidationService
from backend.app.services.code_retrieval_service import CodeRetrievalService
from backend.app.services.evidence_evaluation_service import EvidenceEvaluationService
from backend.app.services.github_service import GitHubService
from backend.app.services.investigation_graph import InvestigationGraphService
from backend.app.services.repository_inventory_service import RepositoryInventoryService
from backend.app.services.repository_service import RepositoryService
from frontend.utils.formatting import generate_github_permalink


URL = "https://github.com/owner/project"
QUESTION = "What does add_one do?"
BODY = {"file": "simple.py", "snippet": "def add_one(number):\n    return number + 1",
        "start_line": 1, "end_line": 2, "evidence_id": "E1"}


@pytest.mark.parametrize("url", ["http://github.com/a/b", URL + "/tree/main",
                                 "https://user@github.com/a/b", URL + "?ref=x"])
def test_invalid_clone_url(url):
    with pytest.raises(ValueError):
        GitHubService.normalize_url(url)


def test_failed_clone_can_resume_without_duplicate():
    db = Mock()
    repo = SimpleNamespace(id=5, url=URL, name="project", status="failed", local_path=None)
    db.scalar.return_value = repo
    service = RepositoryService()
    service.github_service.clone_repository = Mock(return_value="checkout")
    assert service.add_repository(db, URL + ".git/")["status"] == "cloned"
    assert service.add_repository(db, URL)["id"] == 5
    service.github_service.clone_repository.assert_called_once_with(URL)
    db.add.assert_called_once_with(repo)


@pytest.mark.parametrize("status", ["indexed", "cloned"])
def test_only_complete_vector_counts_are_ready(status):
    repo = SimpleNamespace(status=status, local_path="checkout")
    for count in (0, 1, 11):
        assert RepositoryService._derive_stage(repo, 3, 10, count) == "chunked"
    assert RepositoryService._derive_stage(repo, 3, 10, 10) == "indexed"


def test_store_failure_and_empty_index_never_report_ready():
    with patch("backend.app.services.vector_service.create_vector_service"), patch(
        "backend.app.services.llm_service.LLMService"
    ):
        from backend.app import main

    db = Mock()
    db.execute.side_effect = RuntimeError("private detail")
    with pytest.raises(HTTPException) as failure:
        main.readiness(db)
    assert failure.value.status_code == 503 and "private detail" not in failure.value.detail
    with patch.object(main.vector_indexing_service, "index_chunks", return_value={"chunks_total": 0}):
        with pytest.raises(HTTPException) as failure:
            main.index_repository_vectors(1, db=db)
        assert failure.value.status_code == 409


def test_source_boundaries_and_permalink(tmp_path):
    (tmp_path / "simple.py").write_text(BODY["snippet"])
    with pytest.raises(ValueError):
        CodeRetrievalService().get_source(str(tmp_path), "simple.py", 3, 5)
    assert generate_github_permalink(URL, "src/a #b.py", 2, 3, "abc") == (
        URL + "/blob/abc/src/a%20%23b.py#L2-L3"
    )
    assert generate_github_permalink(URL, "C:/src/a.py") is None


def test_self_contained_function_vs_trace():
    evaluator = EvidenceEvaluationService(Mock())
    assert evaluator.evaluate(QUESTION, [BODY], "symbol_trace").sufficiency == "sufficient"
    assert evaluator.evaluate("Trace add_one", [BODY], "symbol_trace").sufficiency != "sufficient"


def test_library_overview_does_not_require_server(tmp_path):
    files = {"pyproject.toml": '[project]\nname = "demo"', "src/demo/__init__.py": BODY["snippet"]}
    evidence = []
    for i, (name, source) in enumerate(files.items(), 1):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source)
        evidence.append(dict(BODY, file=name, snippet=source, evidence_id=f"E{i}"))
    inventory = RepositoryInventoryService().scan(str(tmp_path))
    result = EvidenceEvaluationService(Mock()).evaluate(
        "Explain the architecture", evidence, "architectural_overview",
        search_coverage={"inventory": inventory.to_coverage()},
    )
    assert result.sufficiency == "sufficient"


def test_backend_models_are_not_the_backend_itself():
    scan = {"complete": True, "has_backend": True, "has_persistence": False}
    check = CitationValidationService._inventory_backs_absence
    assert check("No persistent/backend data models are present.", scan)
    assert not check("No backend or database exists.", scan)
    assert not check("No backend data models exist.", dict(scan, has_persistence=True))


def test_standalone_php_request_script(tmp_path):
    (tmp_path / "submit.php").write_text("<?php\n$email = $_POST['email'];\necho json_encode(['ok' => true]);")
    (tmp_path / "helper.php").write_text("<?php\n// $_GET['id']\necho json_encode([]);")
    inv = RepositoryInventoryService().scan(str(tmp_path))
    assert len(inv.get("backend_entry")) == 1
    assert [s.kind for s in inv.app_endpoints] == ["php-script"]


def test_model_question_retrieves_citable_client_types(tmp_path):
    (tmp_path / "job.ts").write_text("export interface Job {\n  title: string;\n}")
    graph = InvestigationGraphService.__new__(InvestigationGraphService)
    graph.evidence_evaluation_service = EvidenceEvaluationService(Mock())
    windows, _ = graph._inventory_retrieval(str(tmp_path), "Which data models exist?", "symbol_lookup", {})
    assert any("interface Job" in w["content"] for w in windows)


def test_citation_only_repair_resolves_missing_citation():
    llm = Mock()
    service = CitationValidationService(llm)
    original = InvestigationAnswer(question=QUESTION, confidence="high", answer="`add_one` returns `number + 1`.")
    validation = service.validate_answer_citations(original, [BODY])
    assert validation.unsupported_claims
    llm.generate_structured.return_value = {"answer": "`add_one` returns `number + 1` [E1].", "confidence": "high"}
    result = service.repair_answer(original, [BODY], validation)
    assert result.confidence == "high" and not result.limitations


def test_short_cited_repair_beats_long_uncited_prose():
    llm = Mock()
    service = CitationValidationService(llm)
    original = InvestigationAnswer(
        question=QUESTION, confidence="high",
        answer="`add_one` takes a number. `add_one` returns the number plus one.",
    )
    validation = service.validate_answer_citations(original, [BODY])
    llm.generate_structured.return_value = {"answer": "`add_one` returns `number + 1` [E1]."}
    result = service.repair_answer(original, [BODY], validation)
    assert "[E1]" in result.answer and result.citations[0].file == "simple.py"
    llm.generate_structured.return_value = {"answer": "This completely unrelated result is uncited."}
    result = service.repair_answer(original, [BODY], validation)
    assert "unrelated" not in result.answer
