# An AIS research chat on your tailnet

This is the setup for the `ais-research` OpenCode chat. Inkling 2 Mini runs through OpenRouter. MinIO enforces read-only access to `ais-noaa`. Python packages, scratch files and query results live in the worker's persistent workspace. The phone connects to the same conversation as the terminal.

Run the commands below from the agentwrap checkout in Bash on the host. The example uses a user installation of agentwrap at `~/.local/bin/agentwrap`, OpenCode 2.4.4, a local MinIO API on port 9000, the MinIO client (`mc`), `jq`, Python with venv support, Tailscale with a kernel `tailscale0` interface, and OpenBSD netcat at `/usr/bin/nc.openbsd`. The user systemd manager supervises the worker and the inbound phone socket.

## Grant one bucket

The AIS worker uses the same `~/agents` root as every other project. `--private` hides its home from peers and `--no-peer-read` omits their homes from its sandbox. Keep credential files in a host-owned directory outside the state root and any project grants.

```sh
export AGENTWRAP_STATE_DIR="$HOME/agents"
credentials="$HOME/.config/agentwrap/credentials/ais-research"
example=examples/ais-research
umask 077
mkdir -p "$credentials"
```

On the first setup, run the following block with an administrative `mc` alias named `local` and an exported `OPENROUTER_API_KEY`. It creates a dedicated MinIO access key with the checked-in policy and saves the values in owner-only files. For an existing installation, reuse the three credential files and skip this block.

```sh
(
  set -euC
  : "${OPENROUTER_API_KEY:?export the host OpenRouter key first}"
  for name in AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY OPENROUTER_API_KEY; do
    test ! -e "$credentials/$name"
  done
  result=$(mc admin accesskey create local/ --json --name agentwrap-ais-research \
    --policy "$example/minio-policy.json")
  printf '%s' "$result" | jq -er '.accessKey | strings | select(length > 0)' > "$credentials/AWS_ACCESS_KEY_ID"
  printf '%s' "$result" | jq -er '.secretKey | strings | select(length > 0)' > "$credentials/AWS_SECRET_ACCESS_KEY"
  printf '%s\n' "$OPENROUTER_API_KEY" > "$credentials/OPENROUTER_API_KEY"
)
```

The port grant below makes the MinIO API reachable from the worker. The key limits authenticated requests to bucket listing, location and object reads. Check anonymous bucket policies on that endpoint too. All buckets were private on the tested host.

## Start the chat

```sh
sid=$(agentwrap hub open ais-research --family opencode --private --no-peer-read --network public \
  --host-port 9000 \
  --env-file AWS_ACCESS_KEY_ID "$credentials/AWS_ACCESS_KEY_ID" \
  --env-file AWS_SECRET_ACCESS_KEY "$credentials/AWS_SECRET_ACCESS_KEY" \
  --env-file OPENROUTER_API_KEY "$credentials/OPENROUTER_API_KEY")
agentwrap shell ais-research -- opencode api POST "/api/session/$sid/model" \
  -d '{"model":{"providerID":"openrouter","id":"thinkingmachines/inkling-2-mini"}}'
```

The worker gets its own home, `/workspace`, and `/artifacts`. It has no host checkout mounts. Public egress serves OpenRouter and package downloads. Its single host-port grant forwards sandbox `127.0.0.1:9000` to host loopback port 9000.

## Set up DuckDB

```sh
agentwrap shell ais-research -- sh -ec '
  mkdir -p "$HOME/.aws"
  printf "%s\n" "[default]" "region = us-east-1" "endpoint_url = http://127.0.0.1:9000" \
    "s3 =" "    addressing_style = path" > "$HOME/.aws/config"
  python3 -m venv /workspace/.venv
  /workspace/.venv/bin/python -m pip install duckdb==1.5.4 boto3==1.44.18 pyarrow==26.0.1 pytz
'
agentwrap shell ais-research -- sh -c 'cat > /workspace/ais_data.py' < "$example/ais_data.py"
```

DuckDB needs its signed `httpfs` extension for S3 Parquet queries. Run this in the worker if its extension repository is reachable.

```sh
agentwrap shell ais-research -- /workspace/.venv/bin/python -c \
  "import duckdb; duckdb.connect().execute('INSTALL httpfs; LOAD httpfs')"
```

On the tested host the extension repository returned HTTP 403. We used the matching signed extension from the host's DuckDB cache. For DuckDB 1.5.4 on Linux amd64, copy the cached binary into the private home. DuckDB checks its signature on load.

```sh
ext=.duckdb/extensions/v1.5.4/linux_amd64
agentwrap shell ais-research -- sh -ec \
  'mkdir -p "$HOME/$1"; cat > "$HOME/$1/httpfs.duckdb_extension"' sh "$ext" \
  < "$HOME/$ext/httpfs.duckdb_extension"
```

Run the read and denial checks from inside the worker. The check queries one Parquet file, attempts to list the other AIS bucket and makes a conditional write request against a fresh object name.

```sh
agentwrap shell ais-research -- /workspace/.venv/bin/python - < "$example/check-access.py"
```

The tested file contained **13,115 distinct MMSIs** on 1 January 2019. MinIO returned `AccessDenied` for both the second bucket and the write. Inkling reproduced the count using `from ais_data import connect` in the chat.

## Pair an Android phone

The renderer reads this machine's Tailscale address, the managed worker's systemd unit and OpenCode's loopback port. It writes two user units and two host shortcuts to a staging directory. Its socket binds to the node's Tailscale IPv4 address on port 18493 with `BindToDevice=tailscale0`. Each connection runs a relay into the active project's OpenCode service. OpenCode authenticates the client. The packet path uses Tailscale's encrypted transport with an HTTP URL inside the tailnet.

```sh
stage=$(mktemp -d)
python3 "$example/render-phone.py" "$stage"
units="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
mkdir -p "$units" "$HOME/.local/bin"
install -m 600 "$stage"/agentwrap-ais-mobile{.socket,@.service} "$units/"
install -m 700 "$stage"/ais-{chat,pair} "$HOME/.local/bin/"
systemctl --user daemon-reload
systemctl --user enable --now agentwrap-ais-mobile.socket
ais-pair
```

Connect the phone to the same tailnet as the server. In OpenCode's **Add Server** screen, paste the complete pairing link into **Server address** and tap **Connect**. The link uses the listener's numeric Tailscale address so pairing also works on phones that cannot resolve the host's MagicDNS name. Pairing links are single-use and expire in five minutes. Run `ais-pair` again for a fresh link. Run `ais-chat` on the host to resume the same conversation.

To compare an existing installation to Git, rerun the renderer and use `diff -u` between the staged and installed files. If you change the listener's address or port, restart its socket after `daemon-reload`. Use the following commands to check the interface binding and OpenCode authentication.

```sh
ss -ltn 'sport = :18493'
curl --noproxy '*' --interface 'if!tailscale0' -sS -o /dev/null -w '%{http_code}\n' \
  "http://$(tailscale ip -4):18493/api/session"
```

The listening address should include `%tailscale0` and the anonymous request should return `401`. To turn off phone access, run `systemctl --user disable --now agentwrap-ais-mobile.socket`. To stop the worker, use `agentwrap hub stop ais-research` with the state root above. Native conversations, research files, MinIO access keys, OpenRouter credentials and phone pairing state live on the host.
