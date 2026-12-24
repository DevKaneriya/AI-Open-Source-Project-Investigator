from pathlib import Path

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from backend.app.models.code_call import CodeCall
from backend.app.models.code_import import CodeImport
from backend.app.models.code_symbol import CodeSymbol
from backend.app.models.repository_file import RepositoryFile
from backend.app.services.code_analyzer import CodeAnalyzer
from backend.app.services.language_service import LanguageService
from backend.app.services.tree_sitter_analyzer import TreeSitterAnalyzer
from backend.app.services.file_filter_service import iter_source_files

import logging

logger = logging.getLogger(__name__)

class CodeIndexer:
    def __init__(self):
        self.python_analyzer = CodeAnalyzer()
        self.language_service = LanguageService()
        self.tree_sitter_analyzer = TreeSitterAnalyzer()

    def index_repository(self, db: Session, repository_id: int, repository_path: str) -> dict:
        root = Path(repository_path).resolve()
        if not root.is_dir():
            raise ValueError("Repository checkout is unavailable.")
        self._clear_existing_index(db, repository_id)

        indexed_files = 0
        indexed_symbols = 0
        indexed_imports = 0
        indexed_calls = 0
        unsupported_files = 0

        for file_path in iter_source_files(root):
            language = self.language_service.detect(str(file_path))
            if not language:
                continue

            try:
                analysis = self._analyze_file(file_path, language)
                repository_file = self._create_file_record(
                    db, repository_id, root, file_path, language
                )
                db.flush()

                imports_count = self._store_imports(db, repository_file.id, analysis)
                symbols_count, calls_count = self._store_symbols(
                    db, repository_file.id, analysis
                )

                indexed_files += 1
                indexed_imports += imports_count
                indexed_symbols += symbols_count
                indexed_calls += calls_count

            except (SyntaxError, UnicodeDecodeError, OSError, ValueError) as exc:
                logger.debug("Skipping %s: %s", file_path, exc)
                unsupported_files += 1
                continue
            except Exception as exc:
                # Catch tree-sitter download/load errors and any other
                # unexpected per-file failures so they don't crash the
                # entire indexing job.
                logger.warning(
                    "Unexpected error indexing %s (%s): %s",
                    file_path, type(exc).__name__, exc,
                )
                unsupported_files += 1
                continue

        db.commit()

        return {
            "repository_id": repository_id,
            "indexed_files": indexed_files,
            "indexed_symbols": indexed_symbols,
            "indexed_imports": indexed_imports,
            "indexed_calls": indexed_calls,
            "unsupported_files": unsupported_files,
        }

    def _analyze_file(self, file_path: Path, language: str) -> dict:
        # Manifest / plain-text files have no parseable symbols.
        # Return an empty analysis so the file record is created and
        # CodeChunkService can fall through to its fallback chunker.
        _CONTENT_ONLY_LANGUAGES = {"json", "text", "toml", "yaml", "sql", "markdown"}
        if language in _CONTENT_ONLY_LANGUAGES:
            return {
                "file": str(file_path),
                "functions": [],
                "classes": [],
                "imports": [],
            }

        if language == "python":
            return self.python_analyzer.analyze_python_file(str(file_path))

        return self.tree_sitter_analyzer.analyze(str(file_path), language)

    @staticmethod
    def _create_file_record(
        db: Session,
        repository_id: int,
        root: Path,
        file_path: Path,
        language: str,
    ) -> RepositoryFile:
        repository_file = RepositoryFile(
            repository_id=repository_id,
            path=str(file_path.relative_to(root)),
            language=language,
            file_size=file_path.stat().st_size,
        )
        db.add(repository_file)
        return repository_file

    @staticmethod
    def _store_imports(db: Session, file_id: int, analysis: dict) -> int:
        count = 0
        for imported_module in analysis.get("imports", []):
            db.add(CodeImport(file_id=file_id, imported_module=imported_module))
            count += 1
        return count

    @staticmethod
    def _store_symbols(db: Session, file_id: int, analysis: dict) -> tuple[int, int]:
        # Allocate all IDs in one flush per file, not one round trip per symbol.
        pending = []

        def add_symbol(item, kind, owner=None):
            name = item["name"]
            symbol = CodeSymbol(
                file_id=file_id, name=name, symbol_type=item.get("symbol_type", kind),
                qualified_name=f"{owner}.{name}" if owner else name,
                start_line=item["line"], end_line=item["end_line"],
            )
            db.add(symbol)
            pending.append((symbol, item.get("calls", [])))

        for function in analysis.get("functions", []):
            add_symbol(function, "function")
        for cls in analysis.get("classes", []):
            add_symbol(cls, "class")
            for method in cls.get("methods", []):
                add_symbol(method, "method", cls["name"])

        db.flush()
        count = sum(CodeIndexer._store_calls(db, symbol.id, calls) for symbol, calls in pending)
        return len(pending), count

    @staticmethod
    def _store_calls(db: Session, symbol_id: int, calls: list[str]) -> int:
        count = 0
        for call_name in calls:
            db.add(CodeCall(symbol_id=symbol_id, called_name=call_name))
            count += 1
        return count

    @staticmethod
    def _clear_existing_index(db: Session, repository_id: int) -> None:
        files = select(RepositoryFile.id).where(RepositoryFile.repository_id == repository_id)
        symbols = select(CodeSymbol.id).where(CodeSymbol.file_id.in_(files))
        db.execute(delete(CodeCall).where(CodeCall.symbol_id.in_(symbols)))
        db.execute(delete(CodeImport).where(CodeImport.file_id.in_(files)))
        db.execute(delete(CodeSymbol).where(CodeSymbol.file_id.in_(files)))
        db.execute(delete(RepositoryFile).where(RepositoryFile.repository_id == repository_id))
