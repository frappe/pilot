from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Generator

from quart import Response

from pilot.internal.streams import Pause

Source = Generator["str | Pause", None, None]


def event_stream(events: Source) -> Response:
    """A server-sent event response from a blocking source."""
    return Response(
        play(events),
        mimetype="text/event-stream",
        headers={"X-Accel-Buffering": "no", "Cache-Control": "no-cache"},
    )


async def play(source: Source) -> AsyncIterator[str]:
    """The chunks of a blocking source. Each step runs on a thread and a pause holds none, so a
    waiting stream costs no thread. The source is closed on a thread when the client goes."""
    step: asyncio.Future | None = None
    try:
        while True:
            step = asyncio.ensure_future(asyncio.to_thread(next, source, StopIteration))
            # A cancel waits for the running step, as a generator cannot close while it runs.
            chunk = await asyncio.shield(step)
            if chunk is StopIteration:
                return
            if isinstance(chunk, Pause):
                await asyncio.sleep(chunk.seconds)
            else:
                yield chunk
    finally:
        if step is not None and not step.done():
            await asyncio.wait([step])
        await asyncio.to_thread(source.close)
