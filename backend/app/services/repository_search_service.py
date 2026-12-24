import heapq
import re
from itertools import zip_longest
from pathlib import Path

from backend.app.services import evidence_signals
from backend.app.services.file_filter_service import iter_source_files
from backend.app.services.search_normalizer import SearchNormalizer


class RepositorySearchService:
    def search_text(self, repository_path: str, query: str, max_results: int = 50) -> list[dict]:
        """Public literal search retains the original response shape."""
        hits = self.search_many(repository_path, [query], max_results, variants=False)
        return [{k: v for k, v in hit.items() if k != "search_query"} for hit in hits]

    def search_many(self, repository_path: str, queries: list[str], max_results: int = 50,
                    *, variants: bool = True) -> list[dict]:
        """One disk pass, bounded top hits per term, then fair interleaving."""
        root = Path(repository_path).resolve()
        terms = {}
        for query in queries:
            if not query.strip():
                continue
            forms = {query.casefold()}
            tokens = SearchNormalizer.tokens(query)
            if variants and len(tokens) > 1 and all(t.isalnum() for t in tokens):
                forms.update(sep.join(tokens) for sep in ("", "_", "-", " "))
            terms.setdefault(query, forms)
        if not terms or max_results <= 0:
            return []

        buckets = {q: [] for q in terms}
        serial = 0
        for path in iter_source_files(root):
            try:
                content = path.read_text(encoding="utf-8")
            except (UnicodeError, OSError):
                continue
            if "\x00" in content:
                continue
            file = str(path.relative_to(root))
            relative = file.replace("\\", "/").casefold()
            if variants and content.strip():
                for q in terms:
                    if "." in q and (relative == q.casefold() or relative.endswith("/" + q.casefold())):
                        serial += 1
                        lines = content.splitlines()
                        first = next(i for i, line in enumerate(lines, 1) if line.strip())
                        hit = ((True, len(terms) + 1, True, True, -serial),
                               dict(file=file, start_line=first, end_line=min(first + 65, len(lines)),
                                    text="\n".join(lines[first - 1:first + 65]), search_query=q))
                        heapq.heappush(buckets[q], hit)
                        if len(buckets[q]) > max_results:
                            heapq.heappop(buckets[q])
            lower = content.casefold()
            active = {q: [f for f in forms if f in lower] for q, forms in terms.items()}
            active = {q: forms for q, forms in active.items() if forms}
            if not active:
                continue
            direct = not evidence_signals.is_indirect(file)
            for number, line in enumerate(content.splitlines(), 1):
                folded = line.casefold()
                matched = [q for q, forms in active.items() if any(f in folded for f in forms)]
                if not matched:
                    continue
                serial += 1
                definition = bool(re.match(r"\s*(?:export\s+)?(?:async\s+)?(?:class|def|function|const|interface|func)\s+", folded))
                for q in matched:
                    score = (direct, len(matched), definition, q.casefold() in folded, -serial)
                    bucket = buckets[q]
                    if len(bucket) >= max_results and score <= bucket[0][0]:
                        continue
                    hit = (score, dict(file=file, line=number, text=line.strip(), search_query=q))
                    if len(bucket) < max_results:
                        heapq.heappush(bucket, hit)
                    else:
                        heapq.heapreplace(bucket, hit)

        results = []
        seen = set()
        for row in zip_longest(*(sorted(bucket, reverse=True) for bucket in buckets.values())):
            for entry in row:
                if entry:
                    hit = entry[1]
                    location = hit["file"], hit.get("line", hit.get("start_line"))
                    if location not in seen:
                        seen.add(location)
                        results.append(hit)
        return results
