from __future__ import annotations

from functools import wraps
from typing import TYPE_CHECKING, cast

from quart import request

from api.rate_limit_headers import add_rate_limit_headers
from loggers import Logger
from util import err

from ._common import DecoratedReturn

if TYPE_CHECKING:
    from collections.abc import Callable

    from api.common import AsyncBaseApi

    from ._common import Decorated, WrappedReturn

log = Logger("rate_limit")


def rate_limit[API_T: AsyncBaseApi, **P, R](
    max_requests: int,
) -> Callable[[Decorated[API_T, P, R]], DecoratedReturn[API_T, P, R]]:
    if max_requests <= 0:
        raise ValueError("max_requests must be positive") from None

    def decorator(f: Decorated[API_T, P, R]) -> DecoratedReturn[API_T, P, R]:
        scope = f"{f.__module__}.{f.__qualname__}:{max_requests}"

        @wraps(f)
        async def wrapper(self: API_T, *args: P.args, **kwargs: P.kwargs) -> WrappedReturn[R]:
            key = request.remote_addr or "<unknown>"
            try:
                retry_after = await self.limiter.retry_after(
                    scope,
                    key,
                    max_requests,
                )
            except Exception:
                log.error("rate limit store failed")  # ruff: ignore[error-instead-of-exception] credentials may occur in exception text
                retry_after = 0
            else:
                try:
                    snapshot = self.limiter.snapshot(scope, key, max_requests, retry_after)
                    if snapshot is not None:
                        add_rate_limit_headers(snapshot, "route")
                except Exception:
                    log.error("rate limit headers failed")  # ruff: ignore[error-instead-of-exception] credentials may occur in exception text
            if retry_after:
                response, status = err("Too many requests.", 429)
                response.headers["Retry-After"] = str(retry_after)
                return response, status
            return await f(self, *args, **kwargs)

        return cast(DecoratedReturn[API_T, P, R], wrapper)

    return decorator
