"""Real-backend adapter over Meilisearch for documentation search."""

from __future__ import annotations

from typing import Any

import httpx
from pydantic import BaseModel

from ..registry import EngineeringTool
from .documentation import SearchDocumentationInput, SearchDocumentationTool
from .upstream import UpstreamError, post_json


class MeiliDocumentationTool(EngineeringTool):
    name = SearchDocumentationTool.name
    description = SearchDocumentationTool.description
    input_model = SearchDocumentationInput

    def __init__(self, client: httpx.Client, index: str) -> None:
        self._client = client
        self._path = f"/indexes/{index}/search"

    def execute(self, data: BaseModel) -> dict[str, Any]:
        assert isinstance(data, SearchDocumentationInput)
        body = post_json(
            self._client,
            self._path,
            {
                "q": data.query,
                "limit": data.limit,
                "attributesToRetrieve": ["id", "title", "summary", "tags"],
            },
            # A missing index is a deployment fault, not "no documents", so it must not 404.
            not_found=None,
        )
        hits = body.get("hits") if isinstance(body, dict) else None
        if not isinstance(hits, list):
            raise UpstreamError("upstream search did not return a hit list")
        results = [
            {
                "id": hit["id"],
                "title": hit["title"],
                "summary": hit.get("summary", ""),
                "tags": list(hit.get("tags") or []),
            }
            for hit in hits
        ]
        # Same shape as the sample backend; no matches is an empty result, not an error.
        return {
            "query": data.query,
            "total_matches": int(body.get("estimatedTotalHits", len(results))),
            "results": results,
        }
