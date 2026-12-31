# What MeshAnchor Does

The full capability inventory, including what is proven in the field and what still needs independent testing.

## What Works

<!-- Version-tagged heading lives in the README, where the
     version guard can see it; a copy here would go stale unguarded. -->

### Status Definitions

| Status | Meaning |
|--------|---------|
| **Mock-Tested** | Passes unit tests against mocks. No field validation with real hardware. |
| **Inherited** | Carried from MeshForge where it was field-tested. Untested in MeshAnchor context. |
| **Code-Ready** | Implemented and compiles. Needs real hardware/services to validate. |

### MeshCore Integration (Code-Ready, MeshCore-only path Field-Validated 2026-05-02)

| Feature | Tests | Notes |
|---------|-------|-------|
| Companion radio detection | -- | Serial USB scan + udev persistent naming (`/dev/ttyMeshCore`) |
| Pre-flight device validation | -- | Serial probe before connection, permission + existence checks |
| meshcore_py connection | 58 | Async event loop, reconnect, message handling. **Field-validated** with RAK Heltec V3 in Serial Companion mode (2026-05-02). |
| CanonicalMessage bridging | 46 | Protocol-agnostic message format, N-protocol routing |
| 3-way routing classifier | 32 | MeshCore + Meshtastic + RNS tri-bridge tests (mock-only). A live `@<contact>` **round-trip** across all three was proven 2026-08-29 — see Directed DM replies; sustained *concurrent* 3-way traffic is still unproven. |
| Directed DM replies | 44 | `@<contact> text` from Meshtastic/RNS delivered as a MeshCore **DM** instead of a channel broadcast. Address = exact `adv_name` or pubkey prefix, **at the start of the message**, also as `@mc:<contact>`; from an RNS sender `@mt:` (Meshtastic), `@rns:` and a bare name that a Meshtastic node here has are refused, and the sender is told how to reach them; `@!hex` is Meshtastic addressing: from an RNS sender it is refused and the sender is told (MeshAnchor cannot message one Meshtastic node, so an `@!hex` message goes to no channel); a reply already public on Meshtastic still bridges. `[MC:reply]` notices (label chosen so it does not trigger mesh `ack` bots); `dm_replies_enabled` kill switch: with it off, an `@name` message from an RNS sender is refused and the sender is told, never put on a channel; directed replies outrank the reemit path on both legs. **Live-proven 2026-08-29.** |
| `repliable_contacts` capture | 12 | MeshCore public-channel senders are never stored as radio contacts, and a DM needs the stored pubkey. An allowlist of adv_names/pubkey-prefixes stores a listed peer on `NEW_CONTACT`, plus a connect-time sweep of the pending backlog. Empty list = inert. ⚠️ **Tests only** — the live proof ran on a radio with firmware auto-add ON, so this path is coverage for manual-add radios and is not itself field-exercised. |
| MeshCore observer | 587 | Every packet the companion hears (up to 173 bytes, the firmware's limit) to the local MQTT broker, in the shape CoreScope reads. OFF by default. **Live** on the canonical NOC since 2026-12-26. |
| Community feed | 96 | The same packets to one community CoreScope server, send-only, on its own connection. OFF by default; set up in the TUI. **First live run 2026-12-26**: acknowledged and listed by Hawaii's CoreScope. Not soaked yet. |
| MeshCore TUI menu | -- | Status, detect, config, nodes, stats, chat, daemon control |
| Chat HTTP API (`/chat/*` on :8081) | 19 | Daemon-side ring buffer + send/receive endpoints. Bidirectional Public + private-channel messaging field-validated 2026-05-02. |
| Daemon control in TUI | 5 | start / stop / restart / journal / live tail through `service_check` SSOT |

### Gateway Bridge (Inherited + Code-Ready)

| Feature | Tests | Notes |
|---------|-------|-------|
| Meshtastic MQTT bridge | 250 | Zero-interference gateway (v0.5.4 architecture) |
| RNS/LXMF gateway | 97 | rnsd shared instance client |
| LXMF broadcast bridge plug-in | -- | **Field-validated 2026-05-09**: same-host + cross-federation subscribe/fan-out. Fleet floor: RNS ≥ 1.1.9. |
| LXMF subscriber reliability | 187 | **Field-live 2026-05-12**: state machine, tier engine, auto-transitions, tier-aware backoff, Stale Subscribers TUI prune, Prometheus metrics on `/metrics`, structured JSON state-transition logs, `/health` digest, Stack Health probe |
| Message queue (SQLite) | 104 | Persistent queue, retry policy, circuit breaker |
| Reconnect engine | 45 | Exponential backoff (1s -> 30s max), jitter, slow start |
| MQTT robustness | 68 | Reconnection, message loss recovery, broker failover |

### Fleet Observability (Field-Validated 2026-05-09 → 2026-05-11)

| Feature | Tests | Notes |
|---------|-------|-------|
| Fleet collector + watchdog | -- | Local cron-style systemd units writing heartbeat / blackout state. 24h clean-soak passed 2026-05-11 (NRestarts=0, history matches expected events). |
| Blackout kinds | -- | `no_data`, `http_dead`, `frozen`, `daemon_dead` — 4-kind silence detection with 2-cycle hysteresis. End-to-end smoke: 43s detect, 13s recover. |
| `/fleet/slo` + `/fleet/federation` + `/fleet/activity` | -- | Daemon HTTP endpoints; required/optional service split (1+ required up = degraded, all required down = error, optional doesn't gate). |
| Cross-fleet web view (`/fleet`) | -- | `web/fleet.html` BIARC demo surface with sparklines, decoupled polling, active/stale federation styling. |
| Prometheus exposition | -- | `/metrics` + `/healthz` on daemon and map processes. Map's `/fleet/*` polls auto-instrumented as `meshanchor_map_http_requests_total`. |

### RF & Maps (Inherited + MeshCore population shipped 2026-05-07)

| Feature | Tests | Notes |
|---------|-------|-------|
| Link budget calculator | 107 | FSPL, Fresnel zone, earth bulge, signal classification |
| Coverage maps | -- | One HTML file with everything inside, opens with no internet (outline background), SNR-based link coloring |
| Live NOC map (Leaflet) | -- | Force-clustering across all networks (>1k features), gzipped JSON+HTML (28MB→3.4MB on meshanchor-server), reticulum→rns alias |
| `map.meshcore.dev` fetcher | -- | Direct fetch of ~42k positioned MeshCore nodes (MessagePack) into the live NOC map |
| Operator pin placement (TUI) | -- | "MeshCore Map Pins" handler for local pubkeys; daemon `PUT /radio/coords` writes radio identity |
| Space weather (NOAA) | -- | Solar flux, K-index, band conditions |
| Site planner | -- | Range estimation with terrain |
| Cython fast path | -- | Optional 5-10x RF calculation speedup |

### TUI Interface (Inherited)

| Feature | Tests | Notes |
|---------|-------|-------|
| Handler registry | 70 | <!--STAT:handlers-->75<!--/STAT--> handler files, Protocol + BaseHandler pattern |
| whiptail/dialog backend | -- | raspi-config style, SSH-friendly |
| Deployment profile selector | 76 | 5 profiles, MeshCore-first ordering, auto-detect, full matrix pinned |
| Startup health checks | 38 | Profile-aware classification (required / optional / not_applicable) |
| Fleet monitor panel | -- | TUI handler reads daemon `/fleet/slo` with required-only semantics ("ready · 2/2 required") |
| Identity & Position submenu | -- | `set_radio_name` / `set_radio_coords` / send advert; pushes to daemon HTTP `/radio/{name,coords,advert}` |
| `meshcore-cli` passthrough | -- | TUI surface drops operator into [meshcore-cli](https://github.com/meshcore-dev/meshcore-cli) with daemon hand-off; bridge resumes on exit |

### Monitoring & Telemetry (Inherited)

| Feature | Tests | Notes |
|---------|-------|-------|
| MQTT subscriber | 68 | Nodeless node tracking, protobuf decode |
| Traffic inspector | -- | Packet capture, protocol tree, display filters |
| RNS packet sniffer | -- | Wireshark-grade capture, announce tracking |
| Prometheus exporter | -- | 50+ metric families (Prometheus scrape) |
| Node tracker | 68 | Unified node inventory, 15m offline threshold, 24h stale purge |

### Known Limitations

| Feature | Limitation | Workaround / Status |
|---|---|---|
| **Fleet Monitor (multi-host)** | Handler-thread pile-up on Pi-class hardware under sustained dashboard polling. Single-tab steady-state works; multiple dashboard tabs / sustained over-polling can briefly trigger 429 (server_busy) responses. | In-flight semaphore caps concurrent `/fleet/*` handlers ([#128](https://github.com/Nursedude/meshanchor/issues/128)) + dashboard auto-retries on 429 honoring `Retry-After`. Daily `meshanchor-map-restart.timer` is in place as a workaround belt-and-suspenders until the supporting fixes ([#126](https://github.com/Nursedude/meshanchor/issues/126), [#127](https://github.com/Nursedude/meshanchor/issues/127)) land. **Single-box deployment is the most reliable mode today.** Full failure-mode log in [#131](https://github.com/Nursedude/meshanchor/issues/131). |
| **`non_self_peers` filter** | Filters by peer name only, so a `fleet.json` self entry under a non-matching name slips through and the rollup HTTP-polls its own listener every cycle. | [#130](https://github.com/Nursedude/meshanchor/issues/130) tracks the fix; until then, don't include a self entry in `~/.config/meshanchor/fleet.json` (or name it exactly your hostname). |
| **Cascade detector** | Not yet ported from MeshForge — pre-failure shapes (rnsd RPC wedge, stale tracer fires) won't alarm before the cross-fleet rollup shows their downstream effects. | [#129](https://github.com/Nursedude/meshanchor/issues/129) tracks the port. |

### Testing Reality Check

MeshAnchor's automated tests (run `python3 -m pytest tests/ --co -q` for the
live count — never a hand-typed number here) span <!--STAT:testfiles-->490<!--/STAT--> test files. However, automated tests
validate code paths with mocks — they do not replace field testing. Every feature
listed above needs validation with **real radios and real mesh traffic** before it can
be considered reliable.

**What has been validated with real hardware on `meshanchor-server` (Pi 4B + RAK Heltec V3, continuous deployment since 2026-05-02):**
- MeshCore companion radio connection (Serial Companion firmware via USB)
- Bidirectional channel messaging on Public (slot 0) and private channels (`meshanchor`
  on slot 1/2) — RX from a paired BLE Companion + iOS, TX from the daemon's chat API
  through the TUI, both directions confirmed
- **MeshCore↔RNS LXMF broadcast bridge (2026-05-09)** — same-host subscribe + fan-out,
  then cross-host fan-out across the MeshForge Hawaii federation; "Got to test Claude"
  message round-tripped from a federation peer to `meshanchor-server` and broadcast
  to subscribers
- **LXMF subscriber reliability stack (2026-05-12)** — state machine, tier engine,
  Prometheus metrics on daemon `/metrics` (4 metric families), `/health` digest,
  Stack Health probe; live sample shows 3 healthy/external subscribers
- **Fleet observability (2026-05-11)** — collector + watchdog ran a 24-hour clean
  soak with `NRestarts=0` on both units, exactly the expected closed blackout history,
  and all required services available
- **MeshCore map population (2026-05-07)** — first appearance of MeshCore data on the
  meshanchor-server live map (`map.meshcore.dev` fetcher + operator pin placement)
- **`meshcore-cli` TUI passthrough (2026-05-07)** — daemon hand-off + restart wrapper
  validated against meshcore-cli v1.5.7 on meshanchor-server
- Daemon stability under restart cycles (no watchdog churn, NRestarts=0 over the
  most recent 24h window)
- Chat HTTP API + TUI Chat menu (since-id polling, channel + DM send paths)
- TUI daemon control (status / start / stop / restart / journal / live tail)
- RNS announce reception (gateway sees external MeshForge gateway announces)

**What has not yet been tested with real hardware in MeshAnchor:**
- Coverage maps with real GPS position data
- 3-way routing (MeshCore ↔ Meshtastic ↔ RNS) with **concurrent** traffic on a single
  host. ⚠️ Not the same as the directed-DM **round-trip**, which WAS proven live
  2026-08-29 — one message across all three networks is not sustained concurrency.
- The `repliable_contacts` capture path on a radio without firmware auto-add
- Independent confirmation on hardware other than `meshanchor-server` (this is the gap
  external testers can close — see [Contributing](development.md#contributing))

**Reliability ratio — single-box vs fleet monitor:**

The fleet rollup / federation monitoring path has the **least field time** in
the project and the most documented recurrence patterns ([#34](https://github.com/Nursedude/meshanchor/blob/main/.claude/foundations/persistent_issues.md), [#128](https://github.com/Nursedude/meshanchor/issues/128), [#130](https://github.com/Nursedude/meshanchor/issues/130), [#131](https://github.com/Nursedude/meshanchor/issues/131)).
Single-box install (one host, one TUI, the local map at `:5000`) is
significantly more reliable than the multi-host fleet monitor view. Operators
who need steady-state observability should start with single-box, confirm the
core flows, then layer in the cross-host dashboard once they've understood the
restart cadence + known limitations above.

**What was field-tested in MeshForge** (inherited, likely works): TUI, meshtasticd config,
RF tools, RNS/rnsd integration, NomadNet, service management, standalone tools.

---

## AI Assist — optional, and yours to configure

MeshAnchor works fully without AI, as a standalone box or across a fleet. AI assist
is an option you configure; the app **measures which one you have and says
so** — it never claims more than it has.

| You have | What you get | How to set it up |
|---|---|---|
| **Nothing** (the default) | Offline knowledge base (20+ topics), rule-based diagnostic engine, structured troubleshooting guides, confidence scoring — works in the field with no internet | Nothing to set up |
| **A Claude API key** | The in-TUI **Claude Assistant** (*AI Diagnostics › Claude Assistant*): natural-language questions about mesh networking, answered by the Claude API | Install the optional SDK with the interpreter MeshAnchor runs on: `<venv>/bin/python -m pip install -r requirements/ai.txt` (Python ≥ 3.10). Put the key in `ANTHROPIC_API_KEY`, or in `~/.config/meshanchor/anthropic.key` with mode `600` — the TUI starts under `sudo`, which drops environment variables |
| **A Claude subscription** | **Claude Code** run in the repo. It loads MeshAnchor's `CLAUDE.md`, rules, skills and verification gates — the same harness MeshAnchor is developed with | Install Claude Code, then as your own user: `cd /opt/meshanchor && claude` |

**What the assistant tells you.** Its opening screen reports what it found:
the API as *configured, not contacted yet* (key and package present), *no key*
(with the exact file it looked for) or *package not installed*, and whether
Claude Code was found. Every answer then says whether the **Claude API** or the
**local knowledge base** answered it — and, when a configured API did not, why
(package missing, the model declined, an error). The API SDK cannot use a Claude
subscription; that is what Claude Code is for.

**What it does not do (yet).** The API assistant is chat Q&A. Log analysis and
the troubleshooting guides are local, rule-based features whether or not a key
is set, and the assistant has no live view of your network or its devices.

```python
from utils.claude_assistant import ClaudeAssistant, check_availability

print(check_availability())          # configured / no_key / no_package + Claude Code path
assistant = ClaudeAssistant()
r = assistant.ask("Node !abc123 has -15dB SNR, is that okay?")
print(r.answer)
print(r.mode.value, r.fallback_reason)   # who answered, and why not the API
```

---

