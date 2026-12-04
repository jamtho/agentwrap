"""Stream a published artifact to a paired Desktop client. Runs only inside the coordinator."""

import json
import socket
import sys


def main(path):
    request = json.dumps({"method": "export_stream", "params": {"path": path}}).encode()
    with socket.socket(socket.AF_UNIX) as sock:
        sock.connect("/run/agentwrap/attachments.sock")
        sock.sendall(len(request).to_bytes(4, "big") + request)
        with sock.makefile("rb") as src:
            length = int.from_bytes(src.read(4), "big")
            if not 0 < length <= 4096:
                raise ValueError("invalid artifact response")
            reply = json.loads(src.read(length))
            if "error" in reply:
                raise ValueError(reply["error"])
            remaining = reply["result"]["size"]
            while remaining:
                chunk = src.read(min(remaining, 64 * 1024))
                if not chunk:
                    raise OSError("artifact transfer interrupted")
                sys.stdout.buffer.write(chunk)
                remaining -= len(chunk)


if __name__ == "__main__":
    try:
        main(sys.argv[1])
    except (OSError, ValueError) as error:
        sys.exit(str(error))
