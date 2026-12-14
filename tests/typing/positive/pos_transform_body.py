"""Positive fixture: transform_body accepts async stream transformers."""

from collections.abc import AsyncIterator

from lettia.core import BodyTransform, Context, Handler, Response, transform_body


async def upper(chunks: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
    async for chunk in chunks:
        yield chunk.upper()


def upper_middleware(next_: Handler) -> Handler:
    fn: BodyTransform = upper

    async def run(c: Context) -> Response:
        return transform_body(await next_(c), fn)

    return run
