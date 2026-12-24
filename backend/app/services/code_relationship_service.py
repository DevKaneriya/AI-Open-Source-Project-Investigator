from collections import defaultdict

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from backend.app.models.code_call import CodeCall
from backend.app.models.code_symbol import CodeSymbol
from backend.app.models.repository_file import RepositoryFile


class CodeRelationshipService:
    def get_calls(
        self,
        db: Session,
        repository_id: int,
        symbol_name: str,
    ) -> list[dict]:
        statement = (
            select(CodeSymbol, CodeCall, RepositoryFile)
            .join(
                CodeCall,
                CodeCall.symbol_id == CodeSymbol.id,
            )
            .join(
                RepositoryFile,
                RepositoryFile.id == CodeSymbol.file_id,
            )
            .where(
                RepositoryFile.repository_id == repository_id,
                func.lower(CodeSymbol.name) == symbol_name.lower(),
            )
        )

        results = db.execute(statement).all()

        # Resolve all possible callees together, scoped to this repository.
        if not results:
            return []
        names = {call.called_name.lower() for _, call, _ in results}
        short = {name.rsplit(".", 1)[-1] for name in names}
        targets = db.execute(
            select(CodeSymbol, RepositoryFile)
            .join(RepositoryFile, RepositoryFile.id == CodeSymbol.file_id)
            .where(RepositoryFile.repository_id == repository_id,
                   or_(func.lower(CodeSymbol.name).in_(short),
                       func.lower(CodeSymbol.qualified_name).in_(names)))
            .order_by(CodeSymbol.id)
        )
        by_name = defaultdict(list)
        for target, file in targets:
            by_name[target.name.lower()].append({
                "name": target.name, "type": target.symbol_type,
                "qualified_name": target.qualified_name, "file": file.path,
                "start_line": target.start_line, "end_line": target.end_line,
            })

        relationships = []
        for symbol, call, repository_file in results:
            name = call.called_name.lower()
            owner = (symbol.qualified_name or "").rpartition(".")[0]
            if owner and name.startswith(("self.", "cls.", "this.")):
                name = owner.lower() + "." + name.rsplit(".", 1)[-1]
            possible_targets = sorted(
                by_name[name.rsplit(".", 1)[-1]],
                key=lambda t: ((t["qualified_name"] or "").lower() != name,
                               t["file"] != repository_file.path),
            )

            relationships.append(
                {
                    "caller": {
                        "name": symbol.name,
                        "type": symbol.symbol_type,
                        "file": repository_file.path,
                        "start_line": symbol.start_line,
                        "end_line": symbol.end_line,
                    },
                    "called_name": call.called_name,
                    "possible_targets": possible_targets,
                }
            )

        return relationships
