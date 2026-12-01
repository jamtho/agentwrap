"""Stream copying shared by the host proxy and the sandbox loopback listener."""

import asyncio


async def relay(left, right):
    async def copy(reader, writer):
        while chunk := await reader.read(65536):
            writer.write(chunk)
            await writer.drain()
        if writer.can_write_eof():
            writer.write_eof()

    async with asyncio.TaskGroup() as group:
        group.create_task(copy(left[0], right[1]))
        group.create_task(copy(right[0], left[1]))
