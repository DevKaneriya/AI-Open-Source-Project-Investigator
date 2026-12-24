import os
import re
from pathlib import Path

# Pattern for build artifact filenames (e.g., main-HIOYHFQA.js, chunk.3a4f5b.js)
BUILD_ARTIFACT_PATTERN = re.compile(
    r"(?:[\w.-]+[.-](?:[A-Z0-9]{6,}|[a-f0-9]{8,})|(?:polyfills|runtime|vendor))\.js$"
)

EXCLUDED_DIRS = {
    ".git",
    ".venv",
    "venv",
    "env",
    "node_modules",
    "__pycache__",
    ".angular",
    ".next",
    ".nuxt",
    "dist",
    "build",
    "coverage",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "site-packages",
    "public",  # Exclude frontend build output directories
    ".output",  # Nuxt output
    "out",  # Next.js output
}

EXCLUDED_NAMES = {
    ".env",
    ".env.local",
    ".env.production",
    "database_backup.json",
    # Lock files are enormous and add noise without useful content for investigation.
    # The declared-dependency versions in package.json / requirements.txt are sufficient.
    "package-lock.json",
    "yarn.lock",
    "pnpm-lock.yaml",
    "poetry.lock",
    "Pipfile.lock",
    "Cargo.lock",
    "go.sum",
    # Note: .env.example is NOT excluded - it contains configuration documentation
}

EXCLUDED_SUFFIXES = {
    ".pyc",
    ".pyo",
    ".map",
    ".min.js",
    ".min.css",
    ".log",
    ".sqlite",
    ".db",
    ".dump",
    ".bak",
    ".zip",
    ".gz",
    ".pdf",
    ".png",
    ".jpg",
    ".jpeg",
    ".webp",
    ".gif",
    ".ico",
    ".woff",
    ".woff2",
    ".ttf",
    ".eot",
}

EXCLUDED_FILENAMES_CONTAINS = {
    "database_backup",
    "backup_",
}

MAX_SOURCE_FILE_BYTES = 1_000_000


_EXCLUDED_NAMES_LOWER = {name.casefold() for name in EXCLUDED_NAMES}


def should_include_file(root: str | Path, file_path: str | Path) -> bool:
    root = Path(root).resolve()
    path = Path(file_path).resolve()

    # Never allow a path outside the repository root.
    try:
        relative = path.relative_to(root)
    except ValueError:
        return False

    parts = {part.casefold() for part in relative.parts}
    name = path.name.casefold()
    suffixes = path.suffixes
    compound_suffix = "".join(suffixes[-2:]).casefold()

    if parts & EXCLUDED_DIRS:
        return False

    if name in _EXCLUDED_NAMES_LOWER:
        return False

    if any(token in name for token in EXCLUDED_FILENAMES_CONTAINS):
        return False

    if path.suffix.casefold() in EXCLUDED_SUFFIXES:
        return False

    if compound_suffix in EXCLUDED_SUFFIXES:
        return False

    # Exclude build artifact files with hash patterns
    if BUILD_ARTIFACT_PATTERN.fullmatch(path.name):
        return False

    try:
        if not path.is_file():
            return False
        if path.stat().st_size > MAX_SOURCE_FILE_BYTES:
            return False
    except OSError:
        return False

    return True

def iter_source_files(repository_path: str | Path):
    """Walk only eligible subtrees. Keep the same containment checks as indexing."""
    root = Path(repository_path).resolve()
    for directory, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d.casefold() not in EXCLUDED_DIRS)
        for name in sorted(files):
            path = Path(directory) / name
            if should_include_file(root, path):
                yield path
