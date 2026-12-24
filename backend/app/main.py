import logging
import os
import uuid

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, field_validator

from fastapi import Depends, HTTPException
from datetime import datetime, timezone
from sqlalchemy import text
from sqlalchemy.orm import Session

from backend.app.core.config import settings

# Import database utilities - DO NOT create tables automatically
# Tables should be managed via Alembic migrations
from backend.app.core.database import get_db

from backend.app.services.github_service import GitHubService
from backend.app.services.repository_scanner import RepositoryScanner
from backend.app.services.code_indexer import CodeIndexer
from backend.app.services.code_search_service import CodeSearchService
from backend.app.services.repository_service import RepositoryService
from backend.app.services.code_retrieval_service import CodeRetrievalService
from backend.app.services.repository_search_service import RepositorySearchService
from backend.app.services.code_relationship_service import CodeRelationshipService
from backend.app.services.repository_investigation_service import RepositoryInvestigationService
from backend.app.services.embedding_service import EmbeddingService
from backend.app.services.vector_service import create_vector_service
from backend.app.services.vector_indexing_service import VectorIndexingService
from backend.app.services.code_chunk_service import CodeChunkService
from backend.app.services.semantic_search_service import SemanticSearchService
from backend.app.services.retrieval_service import RetrievalService
from backend.app.services.llm_service import LLMService
from backend.app.services.query_analyzer_service import QueryAnalyzerService
from backend.app.services.answer_generation_service import AnswerGenerationService
from backend.app.services.evidence_evaluation_service import EvidenceEvaluationService
from backend.app.services.citation_validation_service import CitationValidationService
from backend.app.services.investigation_graph import InvestigationGraphService

from backend.app.models.repository import Repository
from backend.app.models.repository_file import RepositoryFile
from backend.app.models.code_symbol import CodeSymbol
from backend.app.models.code_import import CodeImport
from backend.app.models.code_chunk import CodeChunk
from backend.app.models.investigation_answer import InvestigationResponse
from backend.app.services.repository_workspace import ensure_local_copy

# NOTE: Table creation is now managed via Alembic migrations
# Run migrations with: alembic upgrade head
# See backend/alembic/README or MIGRATIONS.md for details

app = FastAPI(
    title=settings.app_name,
    description="Agentic AI platform for investigating open-source software repositories.",
    version="0.1.0",
)


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    """Turn any unhandled error into JSON the UI can show, with an ID that matches the log."""
    error_id = uuid.uuid4().hex[:8]
    logging.getLogger("backend.errors").error(
        "[API error %s] %s %s failed: %s", error_id, request.method, request.url.path, exc, exc_info=exc
    )
    return JSONResponse(
        status_code=500,
        content={
            "detail": f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__,
            "error_type": type(exc).__name__,
            "error_id": error_id,
            "path": request.url.path,
        },
    )


github_service = GitHubService()
repository_scanner = RepositoryScanner()
code_indexer = CodeIndexer()
code_search_service = CodeSearchService()
repository_service = RepositoryService()
code_retrieval_service = CodeRetrievalService()
repository_search_service = RepositorySearchService()
code_relationship_service = CodeRelationshipService()
repository_investigation_service = RepositoryInvestigationService()
code_chunk_service = CodeChunkService()

embedding_service = EmbeddingService()

vector_service = create_vector_service()

vector_indexing_service = VectorIndexingService(
    embedding_service=embedding_service,
    vector_service=vector_service,
)

semantic_search_service = SemanticSearchService(
    embedding_service=embedding_service,
    vector_service=vector_service,
)

llm_service = LLMService()

query_analyzer_service = QueryAnalyzerService(
    llm_service=llm_service,
)

retrieval_service = RetrievalService(
    semantic_search_service=semantic_search_service,
    query_analyzer_service=query_analyzer_service,
)

answer_generation_service = AnswerGenerationService(
    llm_service=llm_service,
)

evidence_evaluation_service = EvidenceEvaluationService(
    llm_service=llm_service,
)

citation_validation_service = CitationValidationService(
    llm_service=llm_service,
)

investigation_graph_service = InvestigationGraphService(
    retrieval_service=retrieval_service,
    query_analyzer_service=query_analyzer_service,
    answer_generation_service=answer_generation_service,
    evidence_evaluation_service=evidence_evaluation_service,
    citation_validation_service=citation_validation_service,
)


class RepositoryRequest(BaseModel):
    repository_url: str

    @field_validator("repository_url")
    @classmethod
    def validate_url(cls, value: str) -> str:
        return GitHubService.normalize_url(value)



@app.get("/health", tags=["Health"])
async def health_check():
    return {
        "status": "healthy",
        "instance": os.environ.get("INVESTIGATOR_INSTANCE"),
        "service": "AI Open-Source Project Investigator",
        "timestamp": datetime.now(timezone.utc).isoformat(),
            }

@app.get("/ready", tags=["Health"])
def readiness(db: Session = Depends(get_db)):
    """Check the configured stores; /health remains a cheap process liveness probe."""
    try:
        db.execute(text("SELECT 1 FROM repositories LIMIT 1"))
    except Exception as exc:
        logging.getLogger(__name__).warning("Database readiness failed: %s", type(exc).__name__)
        raise HTTPException(503, "Database unavailable. Check DATABASE_URL and migrations.") from exc
    try:
        vector_service.count_repository(-1)
    except Exception as exc:
        raise HTTPException(503, "Vector storage unavailable.") from exc
    return {"status": "ready", "vector_backend": settings.vector_backend}


@app.post("/repositories/scan")
def scan_repository(request: RepositoryRequest):
    repository_path = github_service.clone_repository(
        request.repository_url
    )

    scan_result = repository_scanner.scan(
        repository_path
    )

    return scan_result

@app.post("/repositories/{repository_id}/index")
def index_repository(
    repository_id: int,
    db: Session = Depends(get_db),
):
    repository = db.get(Repository, repository_id)

    if not repository:
        raise HTTPException(
            status_code=404,
            detail="Repository not found.",
        )

    ensure_local_copy(db, repository)

    if not repository.local_path:
        raise HTTPException(
            status_code=400,
            detail="Repository has not been cloned.",
        )

    result = code_indexer.index_repository(
        db,
        repository.id,
        repository.local_path,
    )
    if not result["indexed_files"]:
        repository_service.set_status(db, repository.id, "cloned")
        raise HTTPException(422, "No supported source files were found in the checkout.")
    repository_service.set_status(db, repository.id, "parsed")
    return result


@app.get("/repositories/{repository_id}/search")
def search_repository(
    repository_id: int,
    query: str,
    db: Session = Depends(get_db),
):
    repository = db.get(Repository, repository_id)

    if not repository:
        raise HTTPException(
            status_code=404,
            detail="Repository not found.",
        )

    return {
        "query": query,
        "results": code_search_service.search(
            db,
            repository_id,
            query,
        ),
    }
    
    
@app.get("/repositories", tags=["Repositories"])
def list_repositories(db: Session = Depends(get_db)):
    return repository_service.list_repositories(db, vector_service)


@app.post("/repositories")
def add_repository(
    request: RepositoryRequest,
    db: Session = Depends(get_db),
):
    return repository_service.add_repository(
        db,
        request.repository_url,
    )


@app.delete("/repositories/{repository_id}", tags=["Repositories"])
def delete_repository(
    repository_id: int,
    db: Session = Depends(get_db),
):
    # Vectors are deleted first; if Qdrant fails, PostgreSQL is left intact
    # so the delete can be retried instead of orphaning vectors behind a 404.
    outcome = repository_service.delete_repository_everywhere(
        db,
        repository_id,
        vector_service,
    )
    if outcome == "not_found":
        raise HTTPException(
            status_code=404,
            detail="Repository not found.",
        )
    if outcome == "vector_delete_failed":
        raise HTTPException(
            status_code=503,
            detail=(
                "Could not delete this repository's vectors from the vector database. "
                "Nothing was deleted; please retry."
            ),
        )
    return {"message": "Repository deleted successfully.", "repository_id": repository_id}
    
    
@app.get("/repositories/{repository_id}/source")
def get_source(
    repository_id: int,
    file_path: str,
    start_line: int,
    end_line: int,
    db: Session = Depends(get_db),
):
    repository = db.get(Repository, repository_id)

    if not repository:
        raise HTTPException(
            status_code=404,
            detail="Repository not found.",
        )

    ensure_local_copy(db, repository)

    if not repository.local_path:
        raise HTTPException(
            status_code=400,
            detail="Repository has not been cloned.",
        )

    if start_line < 1 or end_line < start_line:
        raise HTTPException(400, "Invalid source line range.")
    try:
        return code_retrieval_service.get_source(
            repository_path=repository.local_path,
            file_path=file_path,
            start_line=start_line,
            end_line=end_line,
        )

    except FileNotFoundError:
        raise HTTPException(
            status_code=404,
            detail="Source file not found.",
        )

    except ValueError:
        raise HTTPException(
            status_code=400,
            detail="Invalid source path or line range.",
        )
        
        
@app.get("/repositories/{repository_id}/search-text")
def search_repository_text(
    repository_id: int,
    query: str,
    db: Session = Depends(get_db),
):
    repository = db.get(Repository, repository_id)

    if not repository:
        raise HTTPException(
            status_code=404,
            detail="Repository not found.",
        )

    ensure_local_copy(db, repository)

    if not repository.local_path:
        raise HTTPException(
            status_code=400,
            detail="Repository has not been cloned.",
        )

    return {
        "query": query,
        "results": repository_search_service.search_text(
            repository.local_path,
            query,
        ),
    }
    
    
@app.get("/repositories/{repository_id}/relationships/calls")
def get_symbol_calls(
    repository_id: int,
    symbol_name: str,
    db: Session = Depends(get_db),
):
    repository = db.get(Repository, repository_id)

    if not repository:
        raise HTTPException(
            status_code=404,
            detail="Repository not found.",
        )

    return {
        "symbol": symbol_name,
        "calls": code_relationship_service.get_calls(
            db,
            repository_id,
            symbol_name,
        ),
    }
    
    
@app.get("/repositories/{repository_id}/investigate")
def investigate_repository(
    repository_id: int,
    query: str,
    db: Session = Depends(get_db),
) -> InvestigationResponse:
    """
    Generate evidence-grounded technical answer to a repository question using LangGraph.
    
    This endpoint:
    1. Orchestrates multi-node investigation workflow with LangGraph StateGraph
    2. Performs bounded iterative retrieval with sufficiency evaluation
    3. Generates grounded answer with validated citations and audit metadata
    
    Args:
        repository_id: Repository database ID
        query: Natural language question about the repository
        db: Database session
        
    Returns:
        InvestigationResponse with answer, citations, and evidence summary
        
    Raises:
        404: Repository not found
        400: Invalid query or retrieval failed
        500: LLM service error or unexpected failure
    """
    if not query or not query.strip():
        raise HTTPException(status_code=400, detail="Query cannot be empty.")
    
    try:
        response = investigation_graph_service.run(
            db=db,
            repository_id=repository_id,
            query=query,
            max_additional_rounds=2,
        )
        return response

    except ValueError as exc:
        raise HTTPException(
            status_code=404 if "not found" in str(exc).lower() else 400,
            detail=str(exc),
        )
    
    except RuntimeError as exc:
        # LLM service errors
        error_msg = str(exc)
        if "GROQ_API_KEY" in error_msg or "not configured" in error_msg:
            raise HTTPException(
                status_code=400,
                detail=f"Configuration error: {error_msg}",
            )
        raise HTTPException(
            status_code=500,
            detail=f"Service error: {error_msg}",
        )
    
    except Exception as exc:
        import logging
        logging.error(f"Unexpected error in investigate endpoint: {exc}", exc_info=True)
        raise HTTPException(
            status_code=500,
            detail=f"An unexpected error occurred: {str(exc)}",
        )
        
        
@app.post("/repositories/{repository_id}/investigate/bulk")
def investigate_repository_bulk(
    repository_id: int,
    queries: list[str],
    delay_between_queries: float = 2.0,
    db: Session = Depends(get_db),
) -> dict:
    """
    Generate evidence-grounded answers for multiple queries in one request.

    Processes queries sequentially to avoid triggering provider rate limits.
    Returns per-stage timing (query_analysis, retrieval, answer_generation) so
    callers can identify which stage dominates latency.

    One query's failure never corrupts the results of the others; each entry
    carries its own status, error_type, and timing independently.

    Args:
        repository_id: Repository database ID
        queries: JSON array of natural-language questions (max 10)
        delay_between_queries: Seconds to pause between queries (default: 2.0)
        db: Database session

    Returns:
        Dict with repository, results (one per query), and summary.

    Raises:
        404: Repository not found
        400: Empty queries list or more than 10 queries
        500: Unhandled service error
    """
    import time
    import logging
    import re

    log = logging.getLogger(__name__)
    start_time = time.time()

    repository = db.get(Repository, repository_id)
    if not repository:
        raise HTTPException(status_code=404, detail="Repository not found.")

    if not queries:
        raise HTTPException(status_code=400, detail="No queries provided.")

    if len(queries) > 10:
        raise HTTPException(
            status_code=400,
            detail=f"Too many queries ({len(queries)}). Maximum 10 allowed.",
        )

    if delay_between_queries < 0:
        raise HTTPException(status_code=400, detail="delay_between_queries must be >= 0.")

    results: list[dict] = []
    rate_limit_hit = False

    for idx, query in enumerate(queries, 1):
        if idx > 1 and delay_between_queries > 0:
            time.sleep(delay_between_queries)

        t_query_start = time.time()
        response = None
        error_msg = error_type = None
        try:
            response = investigation_graph_service.run(db=db, repository_id=repository_id, query=query)
            generation_error = response.metadata.get("generation_error")
            if generation_error and not response.metadata.get("definition_fallback"):
                error_type = generation_error
                rate_limit_hit = generation_error == "rate_limit"
                error_msg = response.investigation.answer
        except Exception as exc:
            error_msg = str(exc)
            is_rate_limit = "rate limit" in error_msg.lower() or "429" in error_msg

            if is_rate_limit:
                rate_limit_hit = True
                wait_match = re.search(
                    r"try again in ([0-9a-z.]+)", error_msg, re.IGNORECASE
                )
                wait_str = wait_match.group(1) if wait_match else "unknown"
                error_msg = (
                    f"Rate limit exceeded. Try again in {wait_str}. "
                    "Increase delay_between_queries or reduce batch size."
                )
                error_type = "rate_limit"
            elif "query analysis" in error_msg.lower() or "truncated" in error_msg.lower():
                error_type = "query_analysis_failure"
            else:
                error_type = "other"

            log.error("Bulk query %d/%d failed: %s", idx, len(queries), error_msg)

        t_query_end = time.time()
        total_query_time = round(t_query_end - t_query_start, 3)

        # ── Build per-query result ──
        if response is not None and not error_type:
            retrieval_summary = response.evidence_summary
            timings = retrieval_summary.get("stage_times", {})
            retrieval_stage_seconds = round(sum(
                value for key, value in timings.items()
                if key.startswith(("query_analysis", "plan_retrieval", "retrieve_", "collect_rank", "evaluate_"))
            ), 3)
            answer_stage_seconds = timings.get("answer_generation_seconds", 0.0)
            investigation_answer = response.investigation
            investigation_answer.execution_time_seconds = total_query_time
            question_type = response.question_type

            results.append({
                "query_index": idx,
                "query": query,
                "question_type": question_type,
                "status": "success",
                "investigation": investigation_answer.model_dump(),
                "evidence_summary": retrieval_summary,
                "metadata": response.metadata,
                "execution_time_seconds": total_query_time,
                "stage_times": {
                    # retrieval includes query-analysis + all search stages
                    "retrieval_seconds": retrieval_stage_seconds,
                    "answer_generation_seconds": answer_stage_seconds,
                },
            })
        else:
            results.append({
                "query_index": idx,
                "query": query,
                "status": "error",
                "error": error_msg,
                "error_type": error_type,
                "execution_time_seconds": total_query_time,
            })

            # Stop immediately on rate limit; mark remaining as skipped
            if rate_limit_hit:
                for skip_idx in range(idx + 1, len(queries) + 1):
                    results.append({
                        "query_index": skip_idx,
                        "query": queries[skip_idx - 1],
                        "status": "skipped",
                        "error": "Skipped: rate limit hit on a previous query.",
                        "error_type": "rate_limit",
                        "execution_time_seconds": 0.0,
                    })
                break

    total_time = round(time.time() - start_time, 3)

    # Aggregate stage-time statistics across successful queries
    successful_results = [r for r in results if r.get("status") == "success"]
    avg_retrieval = (
        round(
            sum(r["stage_times"]["retrieval_seconds"] for r in successful_results)
            / len(successful_results),
            3,
        )
        if successful_results
        else 0.0
    )
    avg_answer = (
        round(
            sum(r["stage_times"]["answer_generation_seconds"] for r in successful_results)
            / len(successful_results),
            3,
        )
        if successful_results
        else 0.0
    )

    return {
        "repository": {
            "id": repository.id,
            "name": repository.name,
            "url": repository.url,
        },
        "results": results,
        "summary": {
            "total_queries": len(queries),
            "successful": len(successful_results),
            "failed": len([r for r in results if r.get("status") == "error"]),
            "skipped": len([r for r in results if r.get("status") == "skipped"]),
            "rate_limit_hit": rate_limit_hit,
            "total_execution_time_seconds": total_time,
            "avg_stage_times": {
                "retrieval_seconds": avg_retrieval,
                "answer_generation_seconds": avg_answer,
            },
        },
        "metadata": {
            "version": "1.1",
            "timestamp": time.time(),
            "endpoint": "bulk_investigate",
            "delay_between_queries": delay_between_queries,
        },
    }
        
        
@app.post(
    "/repositories/{repository_id}/vector-index"
)
def index_repository_vectors(
    repository_id: int,
    time_budget_seconds: float = 60.0,
    db: Session = Depends(get_db),
):
    """Embed chunks that have no vector yet, for about ``time_budget_seconds``.

    Resumable: call again until the response says ``done: true``. Each call
    stays short, so large repositories never hit HTTP timeouts.
    """
    if db.get(Repository, repository_id) is None:
        raise HTTPException(404, "Repository not found.")
    try:
        result = vector_indexing_service.index_chunks(
            db=db,
            repository_id=repository_id,
            time_budget_seconds=min(max(time_budget_seconds, 5.0), 600.0),
        )
        if not result["chunks_total"]:
            raise HTTPException(409, "No chunks available. Parse and chunk the repository first.")
        if result["done"]:
            repository_service.set_status(db, repository_id, "indexed")
        return result

    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail=str(exc),
        )
        
        
@app.post(
    "/repositories/{repository_id}/chunks"
)
def create_repository_chunks(
    repository_id: int,
    db: Session = Depends(get_db),
):
    repository = db.get(
        Repository,
        repository_id,
    )

    if not repository:
        raise HTTPException(
            status_code=404,
            detail="Repository not found.",
        )

    ensure_local_copy(db, repository)

    if not repository.local_path:
        raise HTTPException(
            status_code=400,
            detail="Repository has not been cloned.",
        )

    try:
        chunks = code_chunk_service.create_chunks(
            db=db,
            repository_id=repository_id,
            repository_path=repository.local_path,
        )
        if not chunks:
            raise HTTPException(409, "No searchable chunks were created. Check the source files and run parsing first.")
        repository_service.set_status(db, repository_id, "chunked")

        return {
            "repository_id": repository_id,
            "chunks_created": len(chunks),
        }

    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail=str(exc),
        )
        
        
@app.get(
    "/repositories/{repository_id}/semantic-search"
)
def semantic_search(
    repository_id: int,
    query: str,
    limit: int = 10,
    db: Session = Depends(get_db),
):
    repository = db.get(
        Repository,
        repository_id,
    )

    if not repository:
        raise HTTPException(
            status_code=404,
            detail="Repository not found.",
        )

    if not query.strip():
        raise HTTPException(
            status_code=400,
            detail="Search query cannot be empty.",
        )

    if limit < 1 or limit > 50:
        raise HTTPException(
            status_code=400,
            detail="Limit must be between 1 and 50.",
        )

    results = semantic_search_service.search(
        db=db,
        repository_id=repository_id,
        query=query,
        limit=limit,
    )

    return {
        "repository_id": repository_id,
        "query": query,
        "results": results,
        "count": len(results),
    }
    
    
@app.get(
    "/repositories/{repository_id}/retrieve"
)
def retrieve_repository(
    repository_id: int,
    query: str,
    limit: int = 10,
    db: Session = Depends(get_db),
):
    if not query.strip():
        raise HTTPException(
            status_code=400,
            detail="Retrieval query cannot be empty.",
        )

    if limit < 1 or limit > 50:
        raise HTTPException(
            status_code=400,
            detail="Limit must be between 1 and 50.",
        )

    try:
        result = retrieval_service.retrieve(
            db=db,
            repository_id=repository_id,
            query=query,
            semantic_limit=limit,
        )

        return result

    except ValueError as exc:
        raise HTTPException(
            status_code=404,
            detail=str(exc),
        )
    
    except RuntimeError as exc:
        # LLM service configuration errors
        error_msg = str(exc)
        if "GROQ_API_KEY" in error_msg or "not configured" in error_msg:
            raise HTTPException(
                status_code=400,
                detail=f"Configuration error: {error_msg}",
            )
        raise HTTPException(
            status_code=500,
            detail=f"Service error: {error_msg}",
        )
    
    except OSError as exc:
        # File system errors
        raise HTTPException(
            status_code=500,
            detail=f"File system error: {str(exc)}",
        )
    
    except Exception as exc:
        # Catch all other errors to prevent unhandled 500s
        import logging
        logging.error(f"Unexpected error in retrieve endpoint: {exc}", exc_info=True)
        raise HTTPException(
            status_code=500,
            detail=f"An unexpected error occurred during retrieval: {str(exc)}",
        )
        
        
        
@app.get("/query-analyze")
def analyze_query(query: str):
    if not query.strip():
        raise HTTPException(
            status_code=400,
            detail="Query cannot be empty."
        )

    try:
        result = query_analyzer_service.analyze(query)

        return result.model_dump()

    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail=str(exc)
        )

    except Exception as exc:
        raise HTTPException(
            status_code=500,
            detail=str(exc)
        )