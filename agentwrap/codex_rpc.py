"""The supervisor's subscribed WebSocket connection to Codex app-server."""

import asyncio
import json


class RpcError(ValueError):
    pass


class CodexRPC:
    def __init__(self, process, socket, notify):
        self.socket = socket
        self.process = process
        self.notify = notify
        self.requests = {}
        self.sequence = 0

    async def send(self, message):
        await self.socket.send(json.dumps(message))

    async def call(self, method, params):
        self.sequence += 1
        key = self.sequence
        future = asyncio.get_running_loop().create_future()
        self.requests[key] = future
        try:
            await self.send({"id": key, "method": method, "params": params})
            return await asyncio.wait_for(future, 30)
        except TimeoutError:
            raise RpcError(f"Codex timed out during {method}") from None
        finally:
            self.requests.pop(key, None)

    async def read(self):
        try:
            async for line in self.socket:
                message = json.loads(line)
                if "id" not in message:
                    self.notify(message.get("method"), message.get("params", {}))
                elif "method" in message:
                    await self.send({"id": message["id"], "error": {"code": -32601, "message": "Unsupported request"}})
                else:
                    future = self.requests.get(message["id"])
                    if future is None or future.done():
                        continue
                    if "error" in message:
                        future.set_exception(RpcError(message["error"]["message"]))
                    else:
                        future.set_result(message["result"])
        finally:
            for future in self.requests.values():
                if not future.done():
                    future.set_exception(RpcError("Codex control connection closed"))
        raise RpcError("Codex control connection closed")

    async def initialize(self):
        await self.call("initialize", {"clientInfo": {"name": "agentwrap", "version": "1"},
                                       "capabilities": {"experimentalApi": True}})
        await self.send({"method": "initialized"})
        # Test both lookups against the running binary before registering any worker.
        for method, params, reason in (
            ("environment/info", {"environmentId": "local"}, "unknown environment id"),
            ("command/exec", {"command": ["/bin/true"]}, "local environment is not configured"),
        ):
            try:
                await self.call(method, params)
            except RpcError as exc:
                if reason in str(exc):
                    continue
                raise
            raise RpcError("Codex coordinator has a local executor; refusing to serve")
