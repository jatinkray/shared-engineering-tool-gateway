"""Simulated technical documentation search."""

from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from ..registry import EngineeringTool


class SearchDocumentationInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    query: str = Field(min_length=2, max_length=200, description="Terms to search for")
    limit: int = Field(default=5, ge=1, le=10, description="Maximum number of entries to return")


class SearchDocumentationTool(EngineeringTool):
    name = "search_documentation"
    description = (
        "Search fictional technical documentation by words in title, summary, content, or tags."
    )
    input_model = SearchDocumentationInput

    def __init__(self, data: dict[str, Any]) -> None:
        self._documents = data["documentation"]

    def execute(self, data: BaseModel) -> dict[str, Any]:
        assert isinstance(data, SearchDocumentationInput)
        terms = [term for term in data.query.lower().split() if term]
        ranked: list[tuple[int, dict[str, Any]]] = []
        for document in self._documents:
            searchable = " ".join(
                [
                    document["title"],
                    document["summary"],
                    document["content"],
                    " ".join(document["tags"]),
                ]
            ).lower()
            score = sum(searchable.count(term) for term in terms)
            if score:
                ranked.append((score, document))

        ranked.sort(key=lambda row: (-row[0], row[1]["id"]))
        results = [
            {
                "id": document["id"],
                "title": document["title"],
                "summary": document["summary"],
                "tags": list(document["tags"]),
            }
            for _, document in ranked[: data.limit]
        ]
        return {"query": data.query, "total_matches": len(ranked), "results": results}
