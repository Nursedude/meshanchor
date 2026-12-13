# BIC-2 MA 1d — reply notices go ONLY to the requester (grilled with the operator 2026-12-12, Q1–Q8)

**Why:** the 1c END drill (12-12 12:26–12:28) put the whole drill on moc's PUBLIC Meshtastic
`meshforge` channel (ch 2) + MQTT JSON `msh/2/json/meshforge/…` — measured on moc's
`meshtasticd` journal (`from=0x0`, `json channel=2`):

- MA bridged each `@`-request TWICE: `Bridge RNS→MC DM` (right) AND `Bridge RNS→Mesh: [RNS:?872e] @…`
  (chatter) — that is how the requests reached moc's channel.
- MA's `_emit_dm_notice` fans `[MC:reply]` out "like any MeshCore-origin traffic": MC→Mesh + MC→RNS to
  the two STATIC `default_lxmf_destination`s (`3dfbdb5d…`, `f68c2f56…`) — never the requester
  (`872ea45d…`). 1c amplified it: notices now carry resolved names + up to 3 candidate names.
- The requester `?872e` was UNVERIFIED (never announced to this box) — and MA still DM'd p4 for it.

## Rules

| # | Rule |
|---|------|
| Q1 | An `@`-reply that routes as a MeshCore DM is CONSUMED by the DM path — never also bridged as chatter to any other leg. |
| Q2 | The notice goes as a DIRECT LXMF to the request's LXMF source address, and only there. No static destinations, no channel, no MC→Mesh. |
| Q3 | Requester identity unknown: `request_path` + bounded retry (~60 s), then row `notice undeliverable — requester identity unknown` + a counter. NEVER a broadcast fallback. |
| Q4 | A request relayed from another mesh by a bridge gateway (e.g. a Meshtastic user via moc's MF gateway): notice RECORDED as `held — no private path to a Meshtastic requester yet`, not sent. Sending = a later MF slice (DM to the original node). |
| Q5 | The notice is its own leg: a per-row notice field, shown on the Delivery screen + `/api/gateway/dm_delivery`. |
| Q6 | Notice state from the LXMF delivery RECEIPT: `sent` → `delivered` / `failed`; plus `undeliverable` / `held`. Never assumed. |
| Q7 | Unverified sender (LXMF `signature_validated` is not True): REFUSED before any TX — row reason `unverified sender`, no notice (Q3 could not reach them anyway). Same rule as the broadcast bridge (`lxmf_broadcast_bridge.py` ~L960). |

Consequence the operator accepted: Columba (`872ea45d…`) must ANNOUNCE to meshanchor-server before any
drill works (today it never has: `source unknown (never announced)`).

## END (Q8) — VERIFIED only live, operator go per TX; outside witness = moc's `meshtasticd` journal

a. Columba announced → `@7eb0fa drill` DMs p4 → notice arrives on Columba ONLY; row notice `delivered`
   (LXMF receipt); NEITHER the request NOR the notice on moc's ch 2 or MQTT.
b. Unverified / unknown sender → refused: no TX, no row-side DM, nothing on any channel.
c. (optional, needs a handset) a Meshtastic-origin request via moc → notice `held`, nothing posted to
   the channel; else tests only, labelled BELIEVED.

## Notes for the builder

- Closed-enum consumers (hfm #7): every new notice state / reason word reaches `delivery_view`,
  the endpoint, and the pinned-equality tests.
- `_emit_dm_notice` metadata already strips every `_dm_` key (1c) — keep it so.
- Consume the `@`-reply in the RNS ingress routing (`gateway.rns_bridge` "Bridge RNS→Mesh" fires
  before `meshcore_bridge_mixin` "Bridge RNS→MC DM" for the same message) — find the routing seam,
  don't add a second filter.
- MF side (moc) is untouched by 1d; the chatter fix is MA's (Q1). The MF RNS→Mesh queue that queued
  the b/c notices but never aired them (no witness) is a SEPARATE MF finding — see the handoff.

Process: red tests → code-review medium → Fable by RUNNING until clean → full suite → CI green full
SHA → deploy (standing go 11-27 for MA units) → END (operator go per TX).
Order after 1d: MF port of the 1c resolver (`meshforge src/gateway/meshcore_handler.py:1190`), then 1c
Fable nits N1 first (MA review_provenance 12-12 1c row).

## Build notes (12-12 build session)

- **Q1 scope = the RNS ingress only** (as the builder note above). Review r1 #2 widened it to
  Mesh→RNS; Fable r2 D1 showed that consumes by "@token text" SHAPE — every Meshtastic channel
  @-mention (bot replies included), contact or not, silently leaves the RNS side. Reverted.
  **Operator decision owed (D1):** should a Meshtastic-origin @-request also be kept off the
  static LXMF destinations — and if so, by shape, or only once it resolves to a MeshCore contact?
- **Relayed fails closed (Fable r2 I1):** any of — a parsed sender tag, ANY leading wire tag, MF's
  `meshforge_source_network` field ≠ rns, an LXMF title `… via <mesh>`, or a configured bridge
  identity (reemit sources, default LXMF destinations) → notice `held`. MF's relay sends a CLEAN
  body (origin in title + fields), so a body-tag test alone sent the notice to the gateway.
- Supervisor-handler boxes (no reply-DM support): an @-request is NOT consumed (Fable r2 I3).
- **Fable r3 I1:** the default LXMF destinations are RECIPIENTS, not bridges — the box's own
  NomadNet inbox is expected among them (gateway preflight). Only `meshtastic_reemit.source_identities`
  count as bridge identities. Relay classification is ONE pure function, `requester_relay`
  (`dm_notice_router.py`), with a table test; a hold names Meshtastic only when that is KNOWN
  (else "no private path to a relayed requester yet").
- **Fable r4 I1 — flipped to an ALLOWLIST.** Rounds r2/r3/r4 each found a relay shape the detector
  missed (body tag → MF clean-body relay → default-destination net → MF *peer* relay with
  `meshforge_relayed_by` fields and no "via" title). A requester is DIRECT only when every LXMF
  field key is a human-client field (`CLIENT_FIELD_KEYS`, read from LXMF.py) AND no other relay
  signal fires; any string key, embedded LXMs, group/event/RNR/custom keys, a bridge-authored
  title, or unreadable fields → relayed (held). Ingress carries field KEYS only, never values.
- **D1 RULED (operator 12-12, verbatim: "leave D1 as is"):** Meshtastic-origin @-requests keep their
  Mesh→RNS chatter leg; Q1 consumption stays at the RNS ingress only.
