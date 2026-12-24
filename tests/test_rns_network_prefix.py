"""``@mc:`` is delivered as a MeshCore DM; ``@mt:`` and ``@rns:`` from an RNS
sender are refused with the way to do it; a bare name a Meshtastic node has is
refused, so it cannot land on a MeshCore stranger with the same name."""
from types import SimpleNamespace

import pytest

from gateway.meshcore_dm_reply import parse_directed_reply
from tests.test_rns_bridge import bridge  # noqa: F401 — fixture
from tests.test_rns_node_address_refused import (  # noqa: F401 — fixture
    MOC_GW, _lxm, _no_reply_leg, _receive, b)

HASH = "ab" * 16


@pytest.fixture
def replies(b):  # noqa: F811
    out = []
    b._bridge_dm_reply = lambda parsed, *a, **k: out.append(
        (parsed.contact_query, parsed.reply_text))
    b.mt_names = set()
    b.node_tracker.get_nodes_by_short_name = lambda n: (
        [SimpleNamespace(meshtastic_id="!b29fa244")]
        if n.lower() in b.mt_names else [])
    return out


def _refused(b, replies, *words):  # noqa: F811
    assert b.wire == [] and replies == []
    (n,) = b.notices
    assert "not sent" in n.content.lower() and "secret" not in n.content
    assert "ack" not in n.content.lower()
    assert all(w in n.content for w in words), n.content
    from gateway.dm_delivery import UNRECORDABLE, reason_word
    (ctx, outcome, reason), _ = b._meshcore_handler.record_dm_refusal.call_args
    assert outcome == "not_sent" and reason_word(reason) not in ("", UNRECORDABLE)
    return ctx["contact"]


@pytest.mark.parametrize("text,to", [
    ("@mc:p4 secret", "p4"), ("  @MC:p4 secret", "p4"),
    ("@mc:" + "B" * 32 + " secret", "B" * 32), ("@mc:mt:5 secret", "mt:5"),
    ("@p4 secret", "p4")])
def test_mc_goes_to_that_contact(b, replies, text, to):  # noqa: F811
    _receive(b, _lxm(text))
    assert replies == [(to, "secret")] and b.wire == [] and not b.notices


@pytest.mark.parametrize("how", ["off", "no radio", "cannot"])
def test_mc_with_no_reply_leg_reaches_no_channel(b, replies, how):  # noqa: F811
    if how == "off":
        _no_reply_leg(b, how)
        _receive(b, _lxm("@mc:p4 secret"))
        assert _refused(b, replies, "p4") == "p4"
    else:
        _no_reply_leg(b, how)
        _receive(b, _lxm("@mc:p4 secret"))
        assert b.wire == [] and len(b.notices) == 1


@pytest.mark.parametrize("off", [False, True])
@pytest.mark.parametrize("tag", ["[x] ", "[RNS:abcd] ", "[a] [b]  ",
                                 "[meshtastic ch2:!abc] "])
@pytest.mark.parametrize("text", ["@mt:BORG secret", "@mc: secret", "@mt:BORG",
                                  f"@rns:{HASH} secret"])
def test_a_bracket_before_the_prefix_does_not_publish_it(b, replies, tag, text, off):  # noqa: F811
    b.config.meshcore.dm_replies_enabled = not off
    _receive(b, _lxm(tag + text))
    assert b.wire == [] and replies == [] and len(b.notices) == 1
    assert "secret" not in b.notices[0].content


def test_a_lookalike_prefix_is_not_sent_to_the_contact_after_it(b, replies):  # noqa: F811
    _receive(b, _lxm("@rn\u017f:p4 secret"))
    assert ("p4", "secret") not in replies and b.wire == []


def test_a_fullwidth_name_is_the_same_name(b, replies):  # noqa: F811
    """The contact matcher folds it to BORG, so this check must too."""
    b.mt_names.add("borg")
    _receive(b, _lxm("@\uff22\uff2f\uff32\uff27 secret"))
    assert replies == [] and len(b.notices) == 1


def test_a_withheld_name_still_gives_advice_that_can_be_followed(b, replies):  # noqa: F811
    b.mt_names.add("jack")
    _receive(b, _lxm("@Jack secret"))
    (n,) = b.notices
    assert "ack" not in n.content.lower()
    assert "@mc:(" not in n.content and "@mc:name" in n.content


@pytest.mark.parametrize("off", [False, True])
@pytest.mark.parametrize("text,words,contact", [
    ("@mt:BORG secret", ("MeshForge", "@mt:BORG"), "BORG"),
    ("@MT:BORG secret", ("MeshForge", "@mt:BORG"), "BORG"),
    ("@Mc: p4 secret", ("@mc:",), "mc:"),
    ("@mt:!b29fa244 secret", ("MeshForge", "!b29fa244"), "!b29fa244"),
    (f"@rns:{HASH} secret", (HASH, "directly"), HASH),
    ("@rns:Shawn secret", ("32",), "Shawn"),
    ("@rns:" + "ab" * 32 + " secret", ("32 characters",), HASH),
    ("@mt: BORG secret", ("@mt:",), "mt:"),
    ("@mc: p4 secret", ("@mc:",), "mc:"),
    ("@mc:p4", ("@mc:",), "p4"),
    ("@mt:BORG", ("@mt:",), "BORG"),
])
def test_what_cannot_be_delivered_is_refused(b, replies, text, words, contact, off):  # noqa: F811
    b.config.meshcore.dm_replies_enabled = not off
    _receive(b, _lxm(text))
    assert _refused(b, replies, *words) == contact


@pytest.mark.parametrize("text", ["@mt:BORG secret", "@mc: secret", f"@rns:{HASH} x"])
def test_radio_down_queues_nothing(b, replies, text):  # noqa: F811
    b.meshtastic_path_available = lambda: False
    _receive(b, _lxm(text))
    assert b.wire == [] and replies == []


def test_a_name_a_meshtastic_node_has_is_not_sent_to_a_contact(b, replies):  # noqa: F811
    b.mt_names.add("borg")
    _receive(b, _lxm("@BORG secret"))
    assert _refused(b, replies, "@mt:BORG", "@mc:BORG") == "BORG"


def test_naming_the_network_settles_it(b, replies):  # noqa: F811
    b.mt_names.add("borg")
    _receive(b, _lxm("@mc:BORG secret"))
    assert replies == [("BORG", "secret")] and not b.notices


def test_a_name_lookup_that_fails_does_not_publish(b, replies):  # noqa: F811
    def boom(_n):
        raise RuntimeError("x")
    b.node_tracker.get_nodes_by_short_name = boom
    _receive(b, _lxm("@BORG secret"))
    assert b.wire == []


@pytest.mark.parametrize("text", ["@mt:BORG secret", "@mc:p4 secret", "@mc: secret"])
def test_an_unverified_claim_goes_nowhere_and_nobody_is_told(b, replies, text):  # noqa: F811
    _receive(b, _lxm(text, verified=False))
    assert b.wire == [] and replies == [] and not b.notices


@pytest.mark.parametrize("text", ["@mt:BORG hi", f"@rns:{HASH} hi", "@mt: hi"])
def test_a_mesh_line_was_public_and_stays_public(b, replies, text):  # noqa: F811
    _receive(b, _lxm(text, source=MOC_GW,
                     fields={"meshforge_source_network": "meshtastic"}))
    assert sorted(leg for leg, _ in b.wire) == ["mesh", "meshcore"]
    assert replies == [] and not b.notices


@pytest.mark.parametrize("content,contact", [
    ("[meshtastic ch2:!abc] @mc:p4 hi", "p4"), ("@mc:p4 hi", "p4"),
    ("[meshtastic ch2:!abc] @mt:BORG hi", None), ("@rns:x hi", None),
    ("@mc: hi", None), ("@mc:p4", None), ("@mcx:p4 hi", "mcx:p4"),
])
def test_the_reply_parser(content, contact):
    p = parse_directed_reply(content)
    assert (p.contact_query if p else None) == contact


def test_the_tracker_lists_every_holder_of_a_short_name():
    import threading
    from gateway.node_tracker import UnifiedNodeTracker
    t = UnifiedNodeTracker.__new__(UnifiedNodeTracker)
    t._lock = threading.RLock()
    n = [SimpleNamespace(meshtastic_id=i, short_name=s) for i, s in
         (("!1", "BORG"), ("!2", "borg"), (None, "BORG"), ("!3", None))]
    t._nodes = dict(enumerate(n))
    assert t.get_nodes_by_short_name(" Borg ") == n[:2]
    assert t.get_nodes_by_short_name("") == []
