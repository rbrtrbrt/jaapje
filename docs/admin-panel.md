# Admin panel (#54)

A read-only web panel served by the voice runtime itself, for the administrator over
Tailscale. Two screens: **Dashboard** (the live `RuntimeHealth` snapshot) and **Geheugen**
(every memory domain and record). The PRD's other screens (Logs, System, Terminal, Audio)
and memory editing are not built yet. Why a stdlib server on its own thread:
[ADR-0003](adr/0003-admin-panel-stdlib-thread.md).

## Reaching it over Tailscale

On a tailnet device, open `http://<pi-tailscale-ip>:8080/` (`tailscale ip -4` on the Pi
prints the address) or `http://<pi-hostname>:8080/` with MagicDNS. The panel answers only
requests whose `Host` is the bound address, the Pi's short host name or
`<host>.<tailnet>.ts.net`; anything else gets `403`. If the Tailscale machine name differs
from the Pi's host name, use the IP. The Dashboard refreshes itself every 10 seconds.

## Bind configuration

| Setting | Default | Meaning |
|---|---|---|
| `--admin-interface` / `JAAPJE_ADMIN_INTERFACE` | `tailscale0` | The panel binds this interface's IPv4 address only. |
| `--admin-port` / `JAAPJE_ADMIN_PORT` | `8080` | TCP port. |
| `--no-admin-panel` | off | Do not serve the panel (health shows `admin_panel.state: disabled`). |

There is no address setting and never a wildcard bind. If the interface is absent or has no
IPv4 address (Tailscale down or not yet up), or the port is taken, the panel does not start:
voice keeps working, the startup log says `[Beheer] Paneel niet gestart (...)`, and health
shows `admin_panel: {state: failed, reason: interface_unavailable | bind_failed}` with an overall
`degraded` state. The panel never retries, so start Jaapje after Tailscale is up, or restart
it. For a local check without Tailscale, `--admin-interface lo` serves on `127.0.0.1`
(reach it from elsewhere with `ssh -L 8080:127.0.0.1:8080 <pi>`).

## Security boundary (PRD R7)

Tailscale is the only boundary: the panel has no password or TLS, and memory is not
encrypted at rest. So it must never be reachable outside the tailnet:

- Binding only to `tailscale0` keeps it off the LAN and the USB-tethered phone network.
- Do not publish the port with `tailscale funnel` (public internet); `tailscale serve` is
  unnecessary. A tailnet ACL can further restrict port 8080 to the administrator's devices.
- The `Host` check stops a web page in the administrator's browser from reading the panel
  through DNS rebinding. It does **not** protect writes: a form POST from any website carries
  a valid `Host`. So every request goes through one gate (`_network.admit`) before routing,
  and any method other than GET/HEAD must also carry `Sec-Fetch-Site: same-origin` or an
  `Origin` naming the panel itself, else `403`. Request bodies are capped at 4 MiB (`413`).
  Today every write is `405` anyway (read-only); later editor screens inherit the gate.
- Secrets are never shown: the Dashboard renders only the health snapshot (states, counts
  and fixed categories by construction), and the panel serves nothing outside memory records.
  `.env`, the memory root's `.lock` and any stray file are unreachable.

## What the Memory browser shows

`/memory` lists `people/ books/ preferences/ notes/ habits/` records (pinned `_` files as
`vastgezet`, others `op aanvraag`) plus the root files `person-attributes.md` and
`newspapers.md`. A record page shows the file's raw, unfiltered text (including `xxx`
lines that `readMemory` hides) and its revision. Records go through the memory package's
safe read layer (`_index.lookup`); the root files through an explicit two-name allowlist.
Traversal, dotfiles, temps, `.bak`/`~` backups, symlinks (records, directories, root files)
and unknown paths are refused with `403`; a missing record is `404`; a storage failure `503`.
A domain with unsafe entries says so, without serving them.

## Runtime behaviour

- Each connection gets its own daemon thread (at most 16 open), so a browser's idle
  pre-opened connection never delays a page; a connection that sends nothing is dropped
  after 5 s. Admitted requests are routed one at a time under one lock.
- Health is read on the event loop and memory through `MemoryWorker`, so the panel holds at
  most one storage-queue slot and never touches the PortAudio callback.
- Request lines (which name memory files) are not logged. The `admin_requests` health
  counter counts requests.
- Shutdown runs after audio cleanup and before memory storage closes. It unblocks every open
  connection and is bounded at 5 s; a timeout is a cleanup failure, not a hang.

## Verification

Automated: `tests/test_admin_panel.py`, plus `scripts/admin_panel_load.py` (simulated audio
path; see ADR-0003). The browser check on the device is the #54 acceptance step:

1. Start Jaapje normally (`task start -- --input-device XVF3800`) with Tailscale up and
   check for `[Beheer] Paneel op http://100.x.y.z:8080/ (tailscale0)`.
2. Hold a conversation of at least 3 minutes with model speech and barge-ins **without**
   opening the panel. Note the last `[Health]` line's `audio.capture_dropped`,
   `audio.playback_underruns`, `audio.capture_max_age_ms` and `audio.callback_status_flags`.
3. Restart. Hold a similar conversation while a tailnet browser keeps the Dashboard open
   (it refreshes every 10 s) and opens `/memory` and several records, including the largest.
   Also run `for i in $(seq 200); do curl -s -o /dev/null http://<ip>:8080/memory; done`
   from a tailnet machine while Jaapje is speaking. Note the same fields plus
   `counters.admin_requests`.
4. Compare the two runs; listen for audible glitches during panel use.
5. From a non-tailnet LAN device, `curl http://<pi-lan-ip>:8080/` must fail to connect.
6. Stop Jaapje with Ctrl+C while a page is loading; shutdown completes and the final
   `[Health]` line shows `admin_panel.state: stopped`.
