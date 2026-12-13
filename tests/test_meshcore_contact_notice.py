"""BIC-2 MA 1c — how a resolved / ambiguous contact is NAMED in a mesh
notice (Q4/Q11/Q12). Split out of test_meshcore_contact_match.py when the
resolver became a byte-identical MeshForge/MeshAnchor twin (2026-12-12)."""
from gateway.meshcore_contact_match import resolve
from gateway.meshcore_contact_notice import (
    CANDIDATES_SHOWN, ambiguous_notice, contact_label)


def test_candidates_shown_is_the_agreed_three():
    assert CANDIDATES_SHOWN == 3


class TestQ4Q11Notices:
    def test_label_names_and_ids(self):
        assert contact_label("Base Uno", "aabbccdd") == '"Base Uno" (aabbccdd)'

    def test_label_withholds_an_ack_name_keeps_the_id(self):
        assert contact_label("Jack", "aabbccdd") == "(name withheld) (aabbccdd)"

    def test_label_with_no_name_is_the_id(self):
        assert contact_label("", "aabbccdd") == "(aabbccdd)"

    def test_ambiguous_notice_lists_three_and_counts_the_rest(self):
        cs = [{"public_key": bytes.fromhex(f"{i:02x}" * 4 + "00" * 28),
               "adv_name": f"base{i}"} for i in range(1, 6)]
        r = resolve(cs, "base")
        text = ambiguous_notice("base", r)
        assert text.startswith("✗ '@base' matches 5 MeshCore contacts — reply not sent: ")
        assert '"base1" (01010101)' in text and '"base3" (03030303)' in text
        assert "base4" not in text and "(+2 more)" in text
        assert "ack" not in text.casefold()

    def test_ambiguous_notice_withholds_ack_names_and_query(self):
        a = {"public_key": bytes.fromhex("11" * 4 + "00" * 28), "adv_name": "Jack1"}
        b = {"public_key": bytes.fromhex("22" * 4 + "00" * 28), "adv_name": "Jack2"}
        text = ambiguous_notice("jack", resolve([a, b], "jack"))
        assert "ack" not in text.casefold()
        assert "11111111" in text and "22222222" in text

    def test_candidate_names_are_printable_and_capped(self):
        a = {"public_key": bytes.fromhex("11" * 4 + "00" * 28), "adv_name": "ab\x1b[2J" + "z" * 40}
        b = {"public_key": bytes.fromhex("22" * 4 + "00" * 28), "adv_name": "ab2"}
        text = ambiguous_notice("ab", resolve([a, b], "ab"))
        assert "\x1b" not in text and "z" * 21 not in text

