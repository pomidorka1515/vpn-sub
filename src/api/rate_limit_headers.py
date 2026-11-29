from __future__ import annotations

from typing import TYPE_CHECKING

from quart import after_this_request

if TYPE_CHECKING:
    from quart import Response

    from app_runtime.rate_limit import RateLimitSnapshot

__all__ = ["add_rate_limit_headers"]


def add_rate_limit_headers(snapshot: RateLimitSnapshot, scope: str) -> None:
    """Add an advisory local snapshot to the eventual response."""

    @after_this_request  # type: ignore[arg-type]  # Quart types this hook more broadly than the response it receives.
    async def add_headers(response: Response) -> Response:
        response.headers["X-RateLimit-Limit"] = str(snapshot.limit)
        response.headers["X-RateLimit-Remaining"] = str(snapshot.remaining)
        response.headers["X-RateLimit-Reset"] = str(snapshot.reset)
        response.headers["X-RateLimit-Scope"] = scope
        return response
