from collections import defaultdict
from pathlib import Path

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from backend.app.models.code_chunk import CodeChunk
from backend.app.models.code_symbol import CodeSymbol
from backend.app.models.repository_file import RepositoryFile
from backend.app.services.file_filter_service import should_include_file


class CodeChunkService:
    DOCUMENTATION_EXTENSIONS = {
        ".md",
        ".mdx",
        ".txt",
        ".rst",
    }

    FALLBACK_CHUNK_SIZE = 80

    def create_chunks(
        self,
        db: Session,
        repository_id: int,
        repository_path: str,
    ) -> list[CodeChunk]:
        self._clear_existing_chunks(
            db=db,
            repository_id=repository_id,
        )

        statement = (
            select(RepositoryFile)
            .where(
                RepositoryFile.repository_id
                == repository_id
            )
        )

        repository_files = db.scalars(
            statement
        ).all()

        # Fetch symbols once for the repository rather than once per file.
        by_file = defaultdict(list)
        symbols = db.scalars(
            select(CodeSymbol).join(RepositoryFile, RepositoryFile.id == CodeSymbol.file_id)
            .where(RepositoryFile.repository_id == repository_id)
            .order_by(CodeSymbol.file_id, CodeSymbol.start_line, CodeSymbol.end_line)
        ).all()
        for symbol in symbols:
            by_file[symbol.file_id].append(symbol)

        chunks = []

        for repository_file in repository_files:
            file_path = (
                Path(repository_path)
                / repository_file.path
            )

            if not file_path.is_file():
                continue
            
            if not should_include_file(repository_path, file_path):
                continue

            symbols = by_file[repository_file.id]

            if symbols:
                file_chunks = (
                    self._create_symbol_chunks(
                        repository_id=repository_id,
                        file_id=repository_file.id,
                        file_path=file_path,
                        symbols=symbols,
                    )
                )

            elif file_path.suffix.lower() in (
                self.DOCUMENTATION_EXTENSIONS
            ):
                file_chunks = (
                    self._create_documentation_chunks(
                        repository_id=repository_id,
                        file_id=repository_file.id,
                        file_path=file_path,
                    )
                )

            else:
                file_chunks = (
                    self._create_fallback_chunks(
                        repository_id=repository_id,
                        file_id=repository_file.id,
                        file_path=file_path,
                    )
                )

            chunks.extend(file_chunks)

        if chunks:
            db.add_all(chunks)

        db.commit()

        return chunks

    def _create_symbol_chunks(
        self,
        repository_id: int,
        file_id: int,
        file_path: Path,
        symbols: list[CodeSymbol],
    ) -> list[CodeChunk]:
        lines = self._read_lines(file_path)

        chunks = []

        def emit(start, end, symbol_id=None):
            # BGE truncates long input. Keep the tail searchable, preserve
            # complete lines and overlap adjacent windows for context.
            while start <= end:
                stop = start
                chars = 0
                while stop <= end and stop - start < 44:
                    size = len(lines[stop - 1]) + 1
                    if stop > start and chars + size > 1500:
                        break
                    chars += size
                    stop += 1
                chunk = self._build_text_chunk(repository_id, file_id, start, lines[start - 1:stop - 1])
                if chunk:
                    chunk.symbol_id = symbol_id
                    chunks.append(chunk)
                if stop > end:
                    break
                start = stop - min(4, (stop - start) // 3)

        # Retain module-level registrations, imports and configuration that
        # live outside any symbol. Methods already have their own chunks.
        cursor = 1
        for symbol in symbols:
            start, end = max(1, symbol.start_line), min(len(lines), symbol.end_line)
            if start > end:
                continue
            if cursor < start:
                emit(cursor, start - 1)
            if symbol.symbol_type == "class" and end - start > 44:
                # Index the class header and leave the remainder for methods
                # and intervening class-level code, not a second full copy.
                end = start + 15
            emit(start, end, symbol.id)
            cursor = max(cursor, end + 1)
        emit(cursor, len(lines))

        return chunks

    def _create_documentation_chunks(
        self,
        repository_id: int,
        file_id: int,
        file_path: Path,
    ) -> list[CodeChunk]:
        lines = self._read_lines(file_path)

        if not lines:
            return []

        chunks = []

        current_start = None
        current_lines = []

        for line_number, line in enumerate(
            lines,
            start=1,
        ):
            is_heading = self._is_markdown_heading(
                line
            )

            if is_heading and current_lines:
                chunk = self._build_text_chunk(
                    repository_id=repository_id,
                    file_id=file_id,
                    start_line=current_start,
                    lines=current_lines,
                )

                if chunk:
                    chunks.append(chunk)

                current_start = line_number
                current_lines = [line]

            else:
                if current_start is None:
                    current_start = line_number

                current_lines.append(line)

        if current_lines:
            chunk = self._build_text_chunk(
                repository_id=repository_id,
                file_id=file_id,
                start_line=current_start,
                lines=current_lines,
            )

            if chunk:
                chunks.append(chunk)

        return chunks

    def _create_fallback_chunks(
        self,
        repository_id: int,
        file_id: int,
        file_path: Path,
    ) -> list[CodeChunk]:
        lines = self._read_lines(file_path)

        if not lines:
            return []

        chunks = []

        for start in range(
            0,
            len(lines),
            self.FALLBACK_CHUNK_SIZE,
        ):
            chunk_lines = lines[
                start:start
                + self.FALLBACK_CHUNK_SIZE
            ]

            if not chunk_lines:
                continue

            content = "\n".join(
                chunk_lines
            )

            if not content.strip():
                continue

            chunks.append(
                CodeChunk(
                    repository_id=repository_id,
                    file_id=file_id,
                    symbol_id=None,
                    content=content,
                    start_line=start + 1,
                    end_line=(
                        start
                        + len(chunk_lines)
                    ),
                )
            )

        return chunks

    @staticmethod
    def _build_text_chunk(
        repository_id: int,
        file_id: int,
        start_line: int | None,
        lines: list[str],
    ) -> CodeChunk | None:
        if start_line is None:
            return None

        content = "\n".join(lines)

        if not content.strip():
            return None

        return CodeChunk(
            repository_id=repository_id,
            file_id=file_id,
            symbol_id=None,
            content=content,
            start_line=start_line,
            end_line=(
                start_line
                + len(lines)
                - 1
            ),
        )

    @staticmethod
    def _is_markdown_heading(
        line: str,
    ) -> bool:
        stripped = line.strip()

        return (
            stripped.startswith("#")
            and not stripped.startswith("###")
        ) or stripped.startswith(
            "##"
        )

    @staticmethod
    def _read_lines(
        file_path: Path,
    ) -> list[str]:
        try:
            return file_path.read_text(
                encoding="utf-8"
            ).splitlines()

        except (
            UnicodeDecodeError,
            OSError,
        ):
            return []

    @staticmethod
    def _clear_existing_chunks(
        db: Session,
        repository_id: int,
    ) -> None:
        db.execute(delete(CodeChunk).where(CodeChunk.repository_id == repository_id))
        db.flush()
