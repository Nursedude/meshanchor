"""BIC-2 MA 1c — `@name` contact resolution rules (operator grilling 12-12, Q1–Q14).

Plan: .claude/plans/bic2_ma_1c_contact_resolution_2026_12_12.md. The old
matcher took ``address in pk_hex`` — a substring anywhere in the key, first
match wins — so a short query could DM the wrong person and read "delivered".
"""
from types import SimpleNamespace

import pytest

from gateway.meshcore_contact_match import (
    CANDIDATES_SHOWN, HEX_MIN, ID_HEX, NAME_PREFIX_MIN, ambiguous_notice,
    capture_matches, contact_fields, contact_label, resolve)

P4 = {"public_key": bytes.fromhex("7eb0fa28" + "11" * 28), "adv_name": "meshanchor p4"}
BASE = {"public_key": bytes.fromhex("aabbccdd" + "22" * 28), "adv_name": "Base Uno"}
BASE2 = {"public_key": bytes.fromhex("aabb0000" + "33" * 28), "adv_name": "Basecamp"}


def _pk(c):
    return contact_fields(c)[1]


class TestConstantsAreTheAgreedOnes:
    def test_constants(self):
        assert (HEX_MIN, NAME_PREFIX_MIN, CANDIDATES_SHOWN, ID_HEX) == (6, 2, 3, 8)


class TestContactFields:
    def test_bytes_dict_and_object_and_str_key(self):
        assert contact_fields(P4) == ("meshanchor p4", "7eb0fa28" + "11" * 28)
        obj = SimpleNamespace(public_key=b"\xde\xad\xbe\xef\x00\x01", adv_name="O")
        assert contact_fields(obj) == ("O", "deadbeef0001")
        assert contact_fields({"public_key": "DEADBEEF00", "adv_name": None}) == (
            "", "deadbeef00")

    def test_missing_fields_are_empty_not_none(self):
        assert contact_fields({}) == ("", "")
        assert contact_fields(object()) == ("", "")


class TestQ1HexIsAPrefixOfAtLeastSix:
    def test_prefix_matches_case_insensitive(self):
        r = resolve([P4, BASE], "7EB0FA")
        assert (r.kind, r.contact) == ("match", P4)

    def test_mid_key_fragment_no_longer_matches(self):
        # the old bug: "b0fa28" is inside P4's key, not at its start
        assert resolve([P4, BASE], "b0fa28").kind == "none"

    def test_five_hex_chars_is_not_a_hex_query(self):
        assert resolve([P4], "7eb0f").kind == "none"

    def test_full_key_still_matches(self):
        assert resolve([P4, BASE], _pk(P4)).contact is P4


class TestQ2NamesNormalised:
    @pytest.mark.parametrize("q", ["MESHANCHOR P4", "  meshanchor p4 ",
                                   "ｍｅｓｈａｎｃｈｏｒ ｐ４"])
    def test_case_space_and_width_fold(self, q):
        assert resolve([P4, BASE], q).contact is P4

    def test_emoji_is_significant(self):
        flower = {"public_key": b"\x01" * 32, "adv_name": "🌺 lehua"}
        assert resolve([flower, P4], "🌺 le").contact is flower
        assert resolve([flower, P4], "🌸 le").kind == "none"
        solo = {"public_key": b"\x03" * 32, "adv_name": "🌺"}
        assert resolve([solo, flower], "🌺").contact is solo   # exact, 1 char

    def test_empty_contact_name_never_matches_by_name(self):
        anon = {"public_key": b"\x02" * 32, "adv_name": ""}
        assert resolve([anon], "").kind == "none"


class TestQ3ExactThenPoolThenRefuse:
    def test_exact_beats_a_longer_prefix_sibling(self):
        p = {"public_key": b"\x10" * 32, "adv_name": "p4"}
        pb = {"public_key": b"\x20" * 32, "adv_name": "p4-base"}
        assert resolve([pb, p], "P4").contact is p

    def test_unique_name_prefix_matches(self):
        assert resolve([P4, BASE], "base u").contact is BASE

    def test_two_name_prefixes_are_ambiguous(self):
        r = resolve([BASE, BASE2, P4], "base")
        assert r.kind == "ambiguous" and r.contact is None
        assert [c.name for c in r.candidates] == ["Base Uno", "Basecamp"]

    def test_name_prefix_and_hex_prefix_of_different_contacts_are_ambiguous(self):
        beef = {"public_key": b"\x99" * 32, "adv_name": "beef1234 relay"}
        keyed = {"public_key": bytes.fromhex("beef12" + "00" * 29), "adv_name": "x"}
        assert resolve([beef, keyed], "beef12").kind == "ambiguous"

    def test_name_and_hex_hitting_the_same_contact_is_one_match(self):
        same = {"public_key": bytes.fromhex("abcdef" + "00" * 29), "adv_name": "abcdef-node"}
        assert resolve([same], "abcdef").contact is same

    def test_same_contact_listed_twice_is_one_contact(self):
        assert resolve([P4, dict(P4)], "meshanchor").kind == "match"

    def test_nothing_matches_is_none(self):
        r = resolve([P4], "zz")
        assert (r.kind, r.contact, r.candidates) == ("none", None, ())

    def test_no_contacts(self):
        assert resolve([], "p4").kind == "none"
        assert resolve(None, "p4").kind == "none"


class TestQ9NamePrefixNeedsTwo:
    def test_one_char_prefix_refused_even_when_unique(self):
        assert resolve([P4, BASE], "m").kind == "none"

    def test_one_char_exact_name_is_fine(self):
        x = {"public_key": b"\x30" * 32, "adv_name": "X"}
        assert resolve([x, P4], "x").contact is x


class TestQ10DuplicateNames:
    def test_same_name_twice_is_ambiguous_with_both_ids(self):
        a = {"public_key": bytes.fromhex("11112222" + "00" * 28), "adv_name": "Base"}
        b = {"public_key": bytes.fromhex("33334444" + "00" * 28), "adv_name": "base"}
        r = resolve([b, a], "BASE")
        assert r.kind == "ambiguous"
        assert [c.pk8 for c in r.candidates] == ["11112222", "33334444"]


class TestQ12CandidatesSorted:
    def test_sorted_by_normalised_name_then_hex(self):
        cs = [{"public_key": bytes.fromhex(f"{i:02x}" * 4 + "00" * 28),
               "adv_name": n} for i, n in [(5, "bz"), (4, "BA"), (3, "ba"), (9, "bb")]]
        r = resolve(cs, "b")      # 1 char: exact only → none
        assert r.kind == "none"
        r = resolve(cs, "ba")     # exact "ba" ×2 → ambiguous, hex order
        assert [c.pk8 for c in r.candidates] == ["03030303", "04040404"]
        cs2 = [{"public_key": bytes.fromhex(f"{i:02x}" * 4 + "00" * 28),
                "adv_name": n} for i, n in [(5, "bz1"), (4, "ba1"), (9, "bb1")]]
        r = resolve(cs2, "bb")    # one "bb…" prefix → a match
        assert r.kind == "match" and contact_fields(r.contact)[0] == "bb1"
        r = resolve(cs2 + [{"public_key": b"\x07" * 32, "adv_name": "BB2"}], "bb")
        assert [c.name for c in r.candidates] == ["bb1", "BB2"]


class TestQ6CaptureIsStrict:
    def test_exact_normalised_name(self):
        assert capture_matches(P4, "MeshAnchor P4")

    def test_name_prefix_never_captures(self):
        assert not capture_matches(P4, "meshanchor")

    def test_hex_prefix_of_six_captures(self):
        assert capture_matches(P4, "7eb0fa")
        assert capture_matches(P4, "7EB0FA28")

    def test_mid_key_and_short_hex_never_capture(self):
        assert not capture_matches(P4, "b0fa28")
        assert not capture_matches(P4, "7eb0f")

    def test_empty_entry_never_captures(self):
        assert not capture_matches({"public_key": b"", "adv_name": ""}, "")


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



class TestShortHexHint:
    @pytest.mark.parametrize("q,hint", [("7eb0", True), ("7EB0f", True),
                                        ("a", True), ("7eb0fa", False),
                                        ("zz", False), ("", False)])
    def test_short_hex(self, q, hint):
        from gateway.meshcore_contact_match import is_short_hex
        assert is_short_hex(q) is hint
