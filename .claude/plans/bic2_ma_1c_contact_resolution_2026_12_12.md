# BIC-2 MA 1c — `@name` contact resolution (grilled with the operator 2026-12-12, Q1–Q14)

**Why it is BIC-2, not UX:** `_find_contact` matched `address in pk_hex` — a
SUBSTRING anywhere in the key, no minimum, first match wins. A short or
typo'd query could DM the wrong contact, whose radio then ACKs: a true-looking
`delivered` for a reply the addressed person never got. Delivery truth needs
the right recipient first. (Reported, not fixed, in the 2026-09-20 cold review.)

## Rules (one pure module, `gateway/meshcore_contact_match.py`)

| # | Rule |
|---|------|
| Q1 | Hex = PREFIX of the pubkey only, case-insensitive, ≥ 6 hex chars. Shorter → never a hex query (may still match a name). |
| Q2 | Names compare after NFKC + casefold + strip, both sides. Emoji significant. Empty contact names never match by name. |
| Q3 | Exactly one exact-name match → it. Else pool = name-prefix ∪ hex-prefix; 1 distinct → it; >1 → `ambiguous`; 0 → `no_contact`. |
| Q9 | A name PREFIX needs ≥ 2 chars (an exact name may be 1). |
| Q10 | Two contacts with the same normalized name = ambiguous. |
| Q5 | No quoting syntax; names with spaces are reached by prefix. |
| Q6 | Capture mode (`repliable_contacts`): exact normalized name or hex prefix ≥ 6 — NO name prefix (config-authored; capture stores a contact on the radio). Same module, one seam. |
| Q8 | Applies to every `_find_contact` caller. MF twin (`meshcore_handler.py:1190`, identical substring bug, read 12-12) gets a port after MA. |

## What the sender sees

- Q4/Q12 ambiguous: `✗ '@q' matches N MeshCore contacts — reply not sent: "A" (8hex), … (+k more)` — ≤ 3, sorted by normalized name then hex. NO TX.
- Q11 every post-resolution notice names the resolved contact: `"Name" (8hex)`. Names still go through `notice_name` ("ack" withheld).

## Store / view

- Q7 row keeps the query AND records `resolved_name` + `resolved_pk` (8 hex). New outcome `ambiguous` (not_sent class) — every closed consumer of the outcome set updated, test-first (hfm #7).
- Schema: writer ALTERs an existing table; the reader tolerates the old schema (map may restart before the daemon).
- Q13 no new flag — under `dm_replies_enabled`.
- Folded r7 nits that touch this: `_ctx_names` cannot raise; a row with no status reads "not understood"; test gaps m03/m09/m46.

## END (Q14) — VERIFIED only when observed live on meshanchor-server, each TX on operator go

a. a name PREFIX from Columba reaches p4 → row `delivered` + resolved name/hex; notice names it.
b. an ambiguous query → refusal notice with candidates, one `ambiguous` row, TX count unchanged.
c. a mid-key hex fragment (old bug) → `no_contact`.

Pre-deploy check: live allowlist `51d12a51` must be a key PREFIX of the contact it captured (capture went substring → prefix).

Process: red tests → code-review medium → Fable by RUNNING until clean → CI green full SHA → deploy → END.
