from __future__ import annotations

from dataclasses import dataclass

from company_assistant.config import Settings
from company_assistant.models import SearchResult
from company_assistant.repositories.links import LinkRepository
from company_assistant.repositories.tasks import TaskRepository
from company_assistant.services.tasks import ValidationError

MAX_QUERY_LEN = 100


class SearchError(ValidationError):
    """Raised when a search query or page parameter is invalid."""


@dataclass(frozen=True, slots=True)
class SearchPageResult:
    query: str
    items: list[SearchResult]
    total: int
    page: int
    total_pages: int


def escape_like_literal(query: str) -> str:
    """Casefold and escape SQLite LIKE metacharacters (\\, %, _) for literal substring search."""
    folded = query.casefold()
    escaped = folded.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


class SearchService:
    def __init__(
        self,
        tasks: TaskRepository,
        links: LinkRepository,
        settings: Settings,
    ) -> None:
        self._tasks = tasks
        self._links = links
        self._settings = settings

    async def search(self, chat_id: int, raw_query: str, *, page: int = 1) -> SearchPageResult:
        query = raw_query.strip()
        if not query:
            raise SearchError("Please provide a search term. Usage: /search Grabbit")
        if len(query) > MAX_QUERY_LEN:
            raise SearchError(
                f"Search query is too long ({len(query)} characters; maximum is {MAX_QUERY_LEN})."
            )
        if page < 1:
            raise SearchError("Page number must be a positive integer (1 or greater).")

        pattern = escape_like_literal(query)
        matched_tasks = await self._tasks.search_tasks(chat_id, pattern)
        matched_links = await self._links.search_links(chat_id, pattern)

        combined: list[SearchResult] = [
            SearchResult(kind="task", id=t.id, title=t.title, task=t) for t in matched_tasks
        ] + [SearchResult(kind="link", id=lk.id, title=lk.title, link=lk) for lk in matched_links]

        total = len(combined)
        page_size = self._settings.page_size
        total_pages = max(1, (total + page_size - 1) // page_size)
        if page > total_pages:
            page = total_pages
        start = (page - 1) * page_size
        return SearchPageResult(
            query=query,
            items=combined[start : start + page_size],
            total=total,
            page=page,
            total_pages=total_pages,
        )
