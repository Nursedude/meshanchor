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
