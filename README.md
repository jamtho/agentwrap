# agentwrap

Run a coding agent in a foreground Bubblewrap sandbox with a private, persistent home. Select a workspace, run the usual agent command, and reopen the same files and native conversation history later. An existing host tmux pane works as the terminal.

## Quick start

The first target is merged-/usr Ubuntu Linux with Python 3.11+, Bubblewrap 0.9+, iproute2, util-linux and the system CA bundle. The host must permit unprivileged Bubblewrap sandboxes. From this checkout, install the CLI with `uv tool install .`, or run `python3 -m agentwrap` directly.

```sh
agentwrap new scratch -- bash
# Inside the sandbox:
git clone https://github.com/pypa/sampleproject.git
exit

agentwrap resume scratch -- ls /workspace
agentwrap list
agentwrap show scratch
```

For a real checkout and a user-installed Codex binary, grant the project and the directory containing the tool executables explicitly. Substitute the path to your checkout.

```sh
tools=$(dirname "$(readlink -f "$(command -v codex)")")
agentwrap new fix-tests --rw ~/src/my-project --tool-dir "$tools" -- codex
agentwrap resume fix-tests -- codex resume
```

`new` and `resume` open Bash when you omit the command. Pass command arguments after `--`. The process exit status passes through to the caller. Interactive mode gets a fresh controlling PTY, with terminal resizing and job control. Pipe or SDK callers keep their original stdio streams.

## Network access

**Public is the default.** Each session has a private network namespace with loopback. A proxy inside that namespace relays to one per-launch Unix socket. The host end accepts HTTP, HTTPS CONNECT and SOCKS5 CONNECT for TCP ports. Git over HTTPS, curl, pip and proxy-aware model clients can use public destinations without a domain allowlist. Command-line clients receive the usual proxy environment variables, including `ALL_PROXY` with remote DNS. Loopback remains usable for a session's own dev server.

The host proxy resolves absolute names with the host resolver and checks numeric addresses before connecting. It denies private, loopback, shared (including Tailscale IPv4), link-local, multicast and IPv6 transition addresses. On this first Linux backend a public connection requires a physical interface and a gateway on the main default route. A more-specific route in any routing table, including local interface addresses, connected networks and Tailscale routes, disqualifies the destination. The proxy also excludes gateway addresses, binds the outbound socket to the checked interface, connects to the checked IP, and rechecks the route before forwarding application data. Unsupported host routing configurations fail closed.

Use `--deny-net CIDR` on creation for site-specific protected ranges, including publicly numbered services behind upstream NAT or a router that the host sees only through its default gateway. Internet peers see the host's public source IP. A public service that trusts that IP needs an explicit deny or a separate egress identity. The address and route checks describe the first hop the proxy dials.

- **Offline** creates a namespace with just the session's loopback and no proxy. Use `agentwrap new review --network offline --ro ~/src/project -- bash`.
- **One internal service** can be granted by exact DNS name, numeric destination and TCP port. For example, `--service model.internal 127.0.0.1 8080` lets a proxy-aware client use `http://model.internal:8080`. Use the service's real DNS name for HTTPS certificate verification. Each such grant is saved in the session policy.
- **Protocol coverage** is proxy-aware TCP. A client using SOCKS5 should ask the proxy to resolve names (`socks5h`). Programs that ignore proxies cannot directly dial the public internet. UDP, QUIC, raw IP, inbound port publishing and transparent networking are outside this first implementation.

## Files and credentials

| Option | Effect |
| --- | --- |
| `--rw DIR` or `--ro DIR` | Bind an existing directory at `/workspace`. By default each session owns a new writable workspace. |
| `--mount-ro SOURCE NAME` or `--mount-rw SOURCE NAME` | Mount a file or directory at `/mnt/NAME`. Repeat for more resources. |
| `--tool-dir DIR` | Add a read-only `/opt/tools` at the front of the sandbox PATH. |
| `--env NAME` | Pass one host environment variable for this invocation. |
| `--secret NAME FILE` | Supply a read-only file at `/run/secrets/NAME` for this invocation. |

`~/agents/NAME/` holds the host-side `session.json`, private `home/`, `work/` and `artifacts/`. Set `AGENTWRAP_STATE_DIR` to change the session root. The home appears at `/home/agent` and artifacts at `/artifacts`. Each launch gets a fresh `/tmp`. The manifest and the parent session directory stay on the host. A failed command leaves the durable session available for inspection and resume.

Resume reuses the saved grants. External mount sources are pinned with file descriptors during launch and checked against the saved device and inode on resume. Create a new session to change the policy or use a replaced source. Check the contents of every granted directory. A checkout can include credentials, nested mounts or live filesystem sockets. Such a socket can confer access to its host service even through a read-only mount. A writable checkout can also change scripts or hooks that you later run on the host.

Supply credentials again on each invocation. The launcher passes them by file descriptor into the sandbox and keeps their values out of the manifest and launcher command line. The agent can use and save any credential you grant. Service-side scopes and expiry still apply.

## Harness checks

On Ubuntu 24.04 with Bubblewrap 0.9, Codex 0.172.0 retained a native conversation across two launches against a local test provider. Its app-server also completed the stdio initialization and thread-list requests. Its default nested Bubblewrap tool executor encountered a namespace permission error on this host. In a separate fixture run, explicitly selecting Codex's `-s danger-full-access` inside the outer agentwrap sandbox allowed the edit and resume to complete. That setting delegates filesystem isolation to agentwrap for the run and gives the harness access to all of the session's grants. The launcher passes the harness arguments you supply. OpenCode and native remote-control workflows still need end-to-end testing.

## Verification

```sh
python3 -m unittest discover -s tests -v
AGENTWRAP_LIVE_TESTS=1 AGENTWRAP_CODEX_TESTS=1 python3 -m unittest discover -s tests -v
```

The live test clones a small public GitHub repository, installs a pinned PyPI package, and checks both after resume. Local tests cover private state, mount grants, credential lifetime, concurrent creation, network policy, an explicit service grant, plain stdio and tmux terminal behavior.

The Codex test requires the standalone CLI on PATH. It uses a disposable checkout, a private Codex home, and a scripted local model endpoint. It verifies a real tool edit on disk and compares the native thread ID across two launches. No model account is required.

The proposed CLI and peer-home view have a separate acceptance suite.

```sh
python3 -m unittest discover -s tests/acceptance -v
```

These tests currently fail because the prototype lacks `run` and the peer-home mount. One runs a host-side project script twice, removes its writable grant, and checks that the agent was never started a third time. The other starts a reader between the creation of two disposable peer sockets. It requires the peer note to be readable, the note to reject writes, and both sockets to be excluded.
