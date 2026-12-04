# agentwrap

Run Codex, Claude Code or OpenCode in persistent Bubblewrap sandboxes. Give the agent a private, persistent home, explicit access to files and network services, and read-only access to the files in other shared sessions.

## Install and launch

The tested host is merged-/usr Ubuntu 24.04 with Python 3.11+, Bubblewrap 0.9+, iproute2, util-linux and the system CA bundle. It must allow unprivileged Bubblewrap launches. Install the agent's standalone executable on your host PATH. OpenCode's usual `~/.opencode/bin` location also works. Managed launches use the systemd user manager. Managed Claude Code also uses tmux inside the sandbox.

```sh
uv tool install .
cd ~/src/my-project
agentwrap run codex --name audit --rw . --network public
```

In a terminal this command opens or creates a named hub chat and attaches the native Codex TUI. Run it again to return to the same conversation on the terminal and phone. An omitted name is printed on stderr as the family followed by 12 random hexadecimal characters (for example `codex-7c41e2f90a6b`). Codex receives `--yolo` inside Bubblewrap. Agentwrap mounts the family executable read-only. For a standalone Codex release it also mounts the package manifest, companion binaries and packaged resources, so Codex can start its background server inside the sandbox. A launcher installed from this checkout can also be invoked as `python3 -m agentwrap`.

Save this host-side script as `~/.local/bin/run-audit` and make it executable.

```sh
#!/bin/sh
set -eu
cd "$HOME/src/my-project"
exec agentwrap run codex --name audit --rw . --network public -- "$@"
```

Keep the script outside any directory the agent can write. For a local model, replace `--network public` with `--host-port 11434`, or grant both when the task needs them.

For a credential needed on a single foreground launch, grant it for that invocation. For example, with an exported `ANTHROPIC_API_KEY`, run `agentwrap run claude --name review --ro . --network public --env ANTHROPIC_API_KEY`. Agentwrap leaves the host's login files in place. A file passed with `--secret NAME FILE` is available to the agent at `/run/secrets/NAME`.

## Sessions and commands

Keep named projects for all agent families under the default `~/agents` root. Pick a memorable name once, then use `agentwrap resume NAME` from any directory. Use `--no-peer-read` for a worker that should have no access to shared homes. Its name stays in the same list.

| Command | Behavior |
| --- | --- |
| `agentwrap run codex` | Generate a session name, print it on stderr and start Codex in a private workspace. |
| `agentwrap run claude --name review --ro .` | Create or reopen a Claude Code session with read-only access to this checkout. |
| `agentwrap resume audit` | Use the saved family, working directory and grants. Reacquire invocation-specific credentials as needed. |
| `agentwrap grant audit --rw DIR` | Give a stopped agent write access to a directory. Resume it by name with its updated grants. |
| `agentwrap shell audit` | Inspect that session from Bash. For a noninteractive check, use e.g. `agentwrap shell audit -- pwd`. |
| `agentwrap list` / `agentwrap show audit` | List saved sessions or inspect one host-side policy, including file access, network and privacy. |

A named `run` compares the family, working directory, privacy setting and grants on every invocation. Reordering grants is fine. Adding or removing one, changing its access mode, or replacing its source inode stops the launch and reports the difference. To change grants deliberately, stop the worker and use `agentwrap grant NAME`. A subsequent `resume NAME` uses the updated policy. One sandbox owns each active session. `agentwrap shell NAME` opens Bash in that sandbox, sharing its mounts, network and temporary files. With no agent running it starts a shell under the saved policy. An attached shell uses the existing credentials and supports commands after `--`.

Interactive runs and resumes use a managed service. Noninteractive invocations, invocation-specific credentials, native arguments after `--`, and existing foreground histories use the direct launcher. Use `--foreground` to request it explicitly. To issue a command in an already running worker, use `shell NAME -- COMMAND`.

Arguments after `--` on a named run or resume go to the agent. For example, `agentwrap run codex --name audit --rw . --network public -- exec "summarize the tests"` uses Codex's noninteractive CLI. Put native subcommands first after the separator. An existing host tmux pane supplies detach/reattach. Interactive launches get a fresh controlling PTY with resize and job control. Pipeline and SDK callers keep their stdio streams and process exit status.

### Files and native state

- **Default access.** A bare run sees the read-only system runtime, family executable, private home, writable session workspace and artifacts, private temporary directory and the peer view. Host checkouts and external networking require explicit grants.
- **Host paths.** Repeat `--ro PATH` and `--rw PATH` for directories or regular files. Each appears at its canonical absolute host path. Launching from a granted directory preserves the working directory. Otherwise the agent starts in its session-owned `/workspace`. A writable checkout is the actual checkout, including any scripts or hooks later run on the host. Overlapping mount targets are rejected.
- **Alternative destinations.** `--mount-ro SOURCE NAME` and `--mount-rw SOURCE NAME` mount at `/mnt/NAME`. For example, add `--mount-ro "$HOME/.codex/sessions" earlier-codex` for read-only access to existing host conversations. Ordinary explicit directory grants include their contents, including nested mounts and filesystem sockets. The socket filtering described below applies to the automatic peer view.
- **Durable state.** `~/agents/NAME/` contains the host-owned `session.json`, private `home/`, `work/` and `artifacts/`. Set `AGENTWRAP_STATE_DIR` to choose another private root. In a family session, `$HOME` has the same absolute pathname as the host user's home, backed by that session's own `home/`. Foreground agent history persists there. Managed services have additional storage described below. `/artifacts` persists and `/tmp` is fresh each launch.
- **Source identity.** External grants are pinned by file descriptor for mount setup and checked against the saved device and inode on resume. The launcher installation, state root, control filesystems and reserved sandbox paths are protected. Install a non-editable copy of agentwrap to work on its source checkout.

### Agent families

| Family | Launch and preferences |
| --- | --- |
| Codex | Starts with `--yolo`. Reopens the latest native conversation when the private home contains a rollout. An `exec` invocation uses native `exec resume --last` on return. On creation, copies only the model, reasoning effort, reasoning summary and verbosity strings from the host Codex config. |
| Claude Code | Starts with `--dangerously-skip-permissions` and continues a prior conversation when the private home contains conversation records. Copies the model and effort settings from the host's `settings.json` on creation. |
| OpenCode | Targets OpenCode 2.x, tested with 2.4.4. A managed terminal opens the project's native session with `--auto`. Foreground TUI and `run` launches use `--standalone --auto`. The launcher imports model preferences from the host's plain `opencode.json` on creation. |

Each family has startup instructions describing peer files and host-managed credentials. Sessions own their native config after creation. Host authentication, hooks, external tool configuration and project trust settings are outside the preference import. For an agent with several native threads, use its own session selection options to choose a specific one.

### OpenCode with OpenRouter

Give the managed service a host file containing the raw OpenRouter key. Choose **Inkling 2 Mini** in the terminal's model picker, or set `"model": "openrouter/thinkingmachines/inkling-2-mini"` in the host's OpenCode config before creating the session. [OpenCode provider guide](https://opencode.ai/docs/providers)

```sh
agentwrap run opencode --name inkling --rw . --network public \
  --env-file OPENROUTER_API_KEY "$HOME/.config/credentials/openrouter"
agentwrap resume inkling
```

Each named OpenCode project runs its own native service in its own network namespace. The terminal and paired clients share its stored session. To start it without attaching a terminal, use `agentwrap hub open inkling --family opencode` with the same grants. List projects with `agentwrap hub list --family opencode`.

`--env-file NAME FILE` records the absolute path on the host. It reads the value into the worker's environment at service startup and strips trailing newlines. Use a regular file with no symlink in its path. Keep it outside writable project grants. To rotate a key, replace the file, run `agentwrap hub stop inkling` and then `agentwrap resume inkling`. The project keeps its native session ID. OpenCode keeps its service data, including its conversations and pairing credentials, under `~/agents/inkling/.provider`, outside the peer-home view.

### OpenCode and Claude on a phone

- **OpenCode.** In an interactive terminal, run `agentwrap hub pair inkling --remote` and confirm OpenCode's prompt to expose this project's service through OpenTunnel. This requires `--network public`. The link is a one-time credential. A plain `agentwrap hub pair inkling` issues a local link inside the sandbox. Android pairing and model replies worked over OpenTunnel in the phone trial. [OpenCode web client](https://opencode.ai/docs/cli/web)
- **Claude Code.** Run `agentwrap run claude --name review --rw . --private --network public`. Agentwrap starts Claude with `--remote-control review` inside a project-specific tmux server. Complete Claude's sign-in and trust prompts. Enable `/remote-control` if needed after signing in, then open the session in the Claude app using the same eligible account. Use **Ctrl-b d** to detach locally and `agentwrap resume review` to reattach. Its auth and configuration live in `~/agents/review/.provider/claude`, and project transcripts live in the session home's `.claude/projects`. We verified the native onboarding terminal. Signed-in phone delivery still needs a device test. [Claude Remote Control](https://code.claude.com/docs/en/remote-control)

Systemd starts each named service on first use and enables it for subsequent user-manager starts. `agentwrap hub stop NAME` stops one managed project. OpenCode and Claude disable its systemd unit. Codex disconnects its executor and remembers to leave it stopped across coordinator restarts. A later interactive resume starts it again. `hub list --family opencode --json` and `hub list --family claude --json` include each service's unit name for use with `journalctl --user -u UNIT`.

For the tailnet-only setup used by the AIS research chat, the worked example includes the read-only MinIO policy, DuckDB environment, systemd listener, terminal and phone shortcuts, and verification commands. [Reproduce the AIS research setup](examples/ais-research/README.md)

The experimental Amber/Blue OpenCode gateway presented two isolated workers under one phone pairing. It authenticated at one endpoint, listed both sessions, routed requests by native session ID, and combined worker event streams. Android expects the active-session response to be keyed by session ID and sends its end-of-turn wait to the session’s worker. The shipped OpenCode launcher still pairs one native service per project.

### One Codex host on your phone

The experimental `agentwrap hub` gives you one paired Codex host and one named chat per project. You can add projects while it runs. The coordinator handles ChatGPT, pairing and conversations. Each project's shell and patch tools run in a separate Bubblewrap worker with that project's grants. This mode uses experimental app-server APIs tested with the standalone Codex 0.172.0 package and its matching `codex-exec-server` executable.

Sign in once with ChatGPT. An interactive Codex run, `hub open`, or `hub pair` automatically starts the coordinator through your systemd user manager. The enabled service restarts on failure. User lingering also starts it at boot before you log in.

```sh
agentwrap hub login
```

Generate a code and enter it where you added the device during the trial. A code is short-lived. Run `hub pair` again if it expires.

```sh
agentwrap hub pair
cd ~/src/my-project
agentwrap run codex --name audit --rw . --network public
```

The command attaches your terminal to **audit**. Exit the TUI to detach. Use `hub open audit --rw . --network public` for a phone-only launch, and `hub list` to see routing status. Open **audit** under the paired **agentwrap** entry on your phone. The first open sends a brief greeting request because Codex omits empty chats from its native thread list. Use `--prompt "Review the failing tests"` to supply your own first message. Running the same command again returns the existing thread ID and sends no new message. A host-side project script can simply change directory and run that command. Use `hub open` for each chat that needs project access. A new chat created directly on the phone starts without a project assignment.

- **Access.** `hub open` accepts the same file, peer-home privacy, public network and host-service grants as `run codex`. The hub has its own public proxy connection. A worker defaults to offline even while its chat uses ChatGPT. Workers do not receive the hub's login. Per-invocation `--env` and `--secret` are available on foreground launches.
- **Authentication.** `hub login` uses Codex device authorization and stores refreshable credentials in the hub's private home. Use `agentwrap hub stop` before signing in again. The next managed launch starts it. For a short run you can also use `agentwrap hub serve --auth-file "$HOME/.codex/auth.json"` with an existing ChatGPT login. This mounts a read-only snapshot for that launch. Restart with fresh credentials if it expires.
- **Recovery.** Restart the hub with the same state root to reuse the installation, pairing and native thread IDs. The hub checks each policy and grant identity, reconnects the worker, resumes the thread, and checks Codex's acknowledgement of its selected executor and working directory. It holds a subscription and repeats the assignment if Codex unloads the thread. Recovery sends no model prompt. A missing or replaced grant leaves the chat without project tools. Restore the original directory and repeat the same `hub open` command to retry, or stop the worker and explicitly grant the replacement directory.
- **Storage and trust.** The hub stores Codex conversations and pairing in `~/agents/.hub/home/.codex`. Its host-side routing database lives at `~/agents/.hub/projects.sqlite`. Back up the entire state root to retain both the conversations and their assignments. Workers have the ordinary named-session homes and peer views. The terminal client runs in a disposable sandbox with a thread-specific connection. The coordinator has no project or peer mounts and no local/default Codex executor. Pair only devices that you trust to operate your project chats. Earlier independently paired sessions and the Amber/Blue trial each belong to the Codex installation that created them.

### Attach files from Codex on a Mac

In an existing agentwrap project chat, use **+** to attach a file or paste into the composer and send the message. Short pastes can travel as ordinary text. When Desktop stages a file or long paste, it uploads through the paired Codex connection. The project receives a read-only copy at `/run/agentwrap/attachments/PROJECT/UPLOAD-ID/FILENAME`. It can copy that file into its writable workspace to edit it. Sent files survive hub restarts. Other workers receive only their own project's attachments.

Install the matching coordinator adapter once on the Linux host. The build script targets the x86-64 standalone Codex 0.172.0 package and requires Docker, curl, patch, Python 3 and roughly 12 GB of temporary space. From the agentwrap checkout:

```sh
native/codex-0.172.0/install.sh
agentwrap hub stop
agentwrap hub list
```

The next service start picks up the adapter. Restarting interrupts running worker processes, including project preview servers. Device pairing and saved chats persist. The adapter is pinned to the upstream app-server protocol version. Check compatibility before updating the host's standalone Codex package.

The upstream file-upload request contains a path and file bytes. The target thread ID arrives with the message. Agentwrap stages uploads under `~/agents/.hub/uploads.sqlite` and publishes sent files under `~/agents/.hub/attachments/PROJECT/`. Include both in your state-root backups. The Mac's paste registry stays private to the coordinator. The coordinator keeps its local executor disabled. To exercise the attachment flow in the native hub tests, set `AGENTWRAP_CODEX_TESTS=1` and run the hub tests with the adapter installed, or set `AGENTWRAP_TEST_ATTACHMENT_SERVER` to a test build.

### Show images and download files in a paired Mac chat

Save the output under `/artifacts` in the project worker and link it in an assistant reply. With the coordinator adapter installed, Codex on Mac can display the image inline and open or save the linked file. Use a project-specific directory so links in different chats have distinct paths.

```markdown
![Banner preview](/artifacts/channel-banner/desktop.jpg)
[Download the editable project](/artifacts/channel-banner/editable-project.zip)
```

The hub records which project shared each path and restores links from saved assistant replies when it starts. It serves regular files under that project's artifact directory over the paired connection. It rejects symlinks, unshared paths, and paths claimed by multiple projects. Desktop can stream downloads, and the separate base64 file-read API accepts up to 32 MiB per file.

## Network access

| Grant | What the agent can reach |
| --- | --- |
| No network flags | Its own loopback. A dev server started inside belongs to that session. |
| `--host-port 11434` | Connecting directly to sandbox `localhost:11434` reaches host loopback port 11434. Works with raw TCP clients and requires no proxy support. |
| `--host-port 18001:801` | Sandbox localhost port 18001 forwards to host loopback port 801. Use this form when the kernel restricts binding the desired port inside the sandbox. |
| `--service model.internal 127.0.0.1 8080` | A proxy-aware client may use `http://model.internal:8080`. The host proxy dials that one numeric address and port. Use the real DNS name for HTTPS certificate validation. |
| `--network public` | Public HTTP, HTTPS CONNECT and SOCKS5 TCP through the filtered proxy. Git over HTTPS, curl, pip and proxy-aware API clients work. |

Port and named service grants are repeatable and work independently of public internet access. A grant covers the service on that port, including any administrative API it exposes. Port forwarding reserves the specified sandbox port before launching the agent. Listeners bind to sandbox IPv4 loopback and to IPv6 loopback when available. The host relay tries IPv4 loopback first, then IPv6 on connection refusal. No listener is published on the host network. This host restricts new sandbox listeners below port 1024, so use the explicit high-to-low mapping there.

Public mode sets the usual HTTP and HTTPS proxy variables and `ALL_PROXY` with remote DNS. The host proxy resolves absolute names with the host resolver and checks numeric addresses before connecting. It excludes private, loopback, shared (including Tailscale IPv4), link-local, multicast and IPv6 transition addresses. It requires a physical interface and a gateway on the main default route. A more-specific route in any routing table disqualifies the destination, including local interface addresses, connected networks and Tailscale routes. The proxy also excludes gateway addresses, binds to the checked interface, connects to the checked numeric address, and rechecks the route before forwarding application data. Unsupported host routing configurations fail closed.

Add `--deny-net CIDR` for site-specific protected ranges behind upstream NAT or a router that the host sees only through its default gateway. Internet peers see the host's public source IP. Publicly reachable services that trust that IP need an explicit deny or a separate egress identity. Public access covers proxy-aware TCP. UDP, QUIC and transparent public routing are unsupported.

## Peer homes and credentials

### Give an agent a repository

From the checkout, grant direct Git access when you create the chat. The first grant for each repository registers a write-enabled SSH deploy key using a host-side `GH_TOKEN` or `GITHUB_TOKEN` with **Administration: write** for that repository. Supply that token through your host credential manager. Subsequent launches and sessions reuse the registered key. GitHub enforces the repository boundary and its branch rules. Git access includes fetch and push. [GitHub deploy key permissions](https://docs.github.com/en/rest/deploy-keys/deploy-keys#create-a-deploy-key)

```sh
agentwrap run codex --name atlas --rw . --network public --github my-account/atlas
```

Inside the agent, an ordinary `git push origin main` works with a lowercase `https://github.com/my-account/atlas.git` or `git@github.com:my-account/atlas.git` remote. Repeat `--github` to grant additional repositories. Git uses a fixed SSH connection to `ssh.github.com:443` even with general internet access off. This requires OpenSSH and OpenBSD netcat on the host. The worker verifies GitHub's published Ed25519 host key. [GitHub SSH fingerprints](https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/githubs-ssh-key-fingerprints)

The host keeps each private key in `~/.config/agentwrap/github/OWNER/REPO`. The worker gets a read-only copy in `/run/agentwrap/github` for the duration of its launch. The worker can read that key. The host registration token and personal SSH agent stay on the host. To revoke the credential for every session using it, delete the deploy key in the repository's settings. To provision a replacement, move the corresponding host key directory aside and repeat the grant.

### Update an existing chat

```sh
agentwrap hub stop atlas
agentwrap grant atlas --github my-account/second-repo --secret-file registry "$HOME/.config/credentials/registry"
agentwrap resume atlas
```

For headless use, `agentwrap hub resume atlas` starts the saved managed chat and prints its native thread ID. For a foreground worker, exit it before running `grant`. The command takes the same exclusive session lock as the launcher. It preserves the name, native chat, workspace, working directory and unspecified grants. Repeat a mount target to change its mode or explicitly approve a replacement inode. Repeat a port, service alias, or credential name to change its mapping. `--network offline` turns off general public egress. `agentwrap show NAME` displays the effective settings and credential paths. Persistent `--secret-file NAME FILE` mounts the value at `/run/secrets/NAME`, and `--env-file NAME FILE` loads it as an environment variable. Both reread the host file on each worker launch. Managed Codex grants go to the project's tool executor. Codex model authentication belongs to the coordinator.

Every newly created session publishes its home to other sessions for this user by default. In the reader's sandbox, `/agents/audit/home` contains the regular files and directories from the shared `audit` home. Use `--private` at creation to exclude a home from other readers. Add `--no-peer-read` to omit the peer tree from that session too. Peer manifests, workspaces, artifacts and invocation-specific secret mounts stay outside the view.

The launcher builds a **file-only view at launch**. It pins each source inode before checking its type, skips nested mounts, symlinks, sockets, FIFOs and devices, then mounts the result read-only. Files on the same filesystem normally use hard links, so in-place updates to a log remain visible. Additions, replacements and newly created sessions appear on the reader's next launch. Filesystems that cannot hard-link a readable regular file use a copy. Removing the original name does not withdraw it from an already running reader. Temporary views are cleaned up on exit. A later launch reaps abandoned views after an abrupt termination.

The host should issue and rotate credentials. For foreground launches, supply them on each invocation with `--env VARIABLE` or `--secret NAME FILE`. The first passes a single host environment variable. The second copies a regular file into a read-only mount at `/run/secrets/NAME`. Secret values stay out of the manifest and launcher arguments. The agent can use and save the values. A saved token or credential written into a shared home can be read by peers with the token's service-side authority. Use a private session for workloads whose files need confidentiality.

## Generic commands and earlier sessions

`agentwrap new NAME --rw DIR -- COMMAND` still creates a generic sandbox and mounts that directory at `/workspace`. Its private home appears at `/home/agent`. Use `--tool-dir DIR` to add explicit tools at `/opt/tools`. Generic `resume NAME -- COMMAND` continues to execute raw argv. Newly created generic sessions also default to offline and support peer sharing, named services and port forwarding.

Version 1 manifests retain their saved mounts, network setting and home layout on resume. Their homes stay private because they were created before peer sharing existed.

## Verification

Run the default suite, including the project-script and socket-filtering acceptance tests.

```sh
python3 -m unittest discover -s tests -v
```

Run all integrations with live GitHub and PyPI traffic, standalone Codex, OpenCode 2.4.4, Claude Code and a systemd user manager. The provider tests start and remove temporary services.

```sh
AGENTWRAP_LIVE_TESTS=1 AGENTWRAP_CODEX_TESTS=1 AGENTWRAP_PROVIDER_TESTS=1 python3 -m unittest discover -s tests -v
```

The shared-hub tests exercise native phone pairing against a local test service, native thread discovery, shell and patch routing, an actual idle unload, a coordinator restart and a replaced project directory. Install the project dependencies into the Python environment running those tests.

The foreground Codex test runs the same named command twice against a scripted local model through a host-port grant. It verifies an actual tool edit on disk and the same native thread ID across launches. The live network test clones a public GitHub repository and installs a pinned PyPI package. The acceptance subset can also be run with `python3 -m unittest discover -s tests/acceptance -v`.

The managed OpenCode test starts two isolated projects, makes two turns against a local provider across a cold restart, checks credential rotation and reattaches the TUI to the saved answers. The managed Claude test attaches to the real onboarding screen with an empty private profile.

To include the disposable SSH server test, install the optional test dependency `asyncssh` in the test environment. It checks a full `git push` from an offline worker to a bare repository.
