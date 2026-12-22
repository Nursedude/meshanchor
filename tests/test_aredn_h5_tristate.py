"""MAP-H H5 — AREDN: a field the node did not send is UNKNOWN, never 0;
a read that failed is never "no neighbours" (honest_failure_modes #1, #2).
Port of MeshForge's test of the same name; the map side is in test_map_h_honesty.py.

Measured 2026-12-01 on the lab hAP (AREDN api 2.0): ``link_info`` was EMPTY
(0 links), so the per-link field shape could not be captured live — these
tests pin the tri-state contract, not one firmware's field set.
"""

import json
import os
import sys
import urllib.error
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'src', 'launcher_tui'))

from utils.aredn import AREDNClient, AREDNLink, LinkType


def _client_with_payload(payload):
    def fake_urlopen(req, timeout=None):
        resp = MagicMock()
        resp.__enter__ = MagicMock(return_value=resp)
        resp.__exit__ = MagicMock(return_value=False)
        resp.read.return_value = json.dumps(payload).encode()
        return resp
    return patch("utils.aredn.urllib.request.urlopen", side_effect=fake_urlopen)


# --------------------------------------------------------------------------
# Parser: missing / non-numeric link fields are None
# --------------------------------------------------------------------------

class TestLinkFieldsTriState:

    def test_missing_link_fields_are_unknown_not_zero(self):
        payload = {"node": "N1", "api_version": "2.0",
                   "link_info": {"10.1.1.1": {"hostname": "n2", "linkType": "RF"}}}
        with _client_with_payload(payload):
            node = AREDNClient("10.0.0.1").get_node_info()
        (link,) = node.links
        assert link.link_quality is None
        assert link.neighbor_link_quality is None
        assert link.signal is None
        assert link.noise is None
        assert link.snr is None
        assert link.tx_rate is None

    def test_link_types_and_interface_current_firmware_sends(self):
        """sysinfo.ut 4.26.10.0: linkType = uc(tracker.type), `interface`."""
        payload = {"node": "N1", "link_info": {
            "10.1.1.1": {"hostname": "a", "linkType": "WIREGUARD", "interface": "wgc1"},
            "10.1.1.2": {"hostname": "b", "linkType": "XLINK"}}}
        with _client_with_payload(payload):
            node = AREDNClient("10.0.0.1").get_node_info()
        assert [(li.link_type.value, li.interface) for li in node.links] == [("TUN", "wgc1"), ("XLINK", "")]

    def test_non_numeric_field_is_unknown(self):
        payload = {"node": "N1", "link_info": {"10.1.1.1": {
            "hostname": "n2", "linkType": "RF", "linkQuality": "n/a", "signal": None}}}
        with _client_with_payload(payload):
            node = AREDNClient("10.0.0.1").get_node_info()
        (link,) = node.links
        assert link.link_quality is None
        assert link.signal is None

    def test_present_fields_parse_and_zero_snr_is_a_value(self):
        payload = {"node": "N1", "link_info": {"10.1.1.1": {
            "hostname": "n2", "linkType": "RF", "linkQuality": 0.92,
            "neighborLinkQuality": 0.0, "signal": -90, "noise": -90, "tx_rate": 13}}}
        with _client_with_payload(payload):
            node = AREDNClient("10.0.0.1").get_node_info()
        (link,) = node.links
        assert link.link_quality == pytest.approx(0.92)
        assert link.neighbor_link_quality == 0.0   # a measured 0 stays 0
        assert link.snr == 0                       # 0 dB is a reading, not "none"
        assert link.tx_rate == 13

    def test_snr_unknown_when_only_one_side_known(self):
        assert AREDNLink(ip="x", hostname="", link_type=LinkType.RF, signal=-80).snr is None
        assert AREDNLink(ip="x", hostname="", link_type=LinkType.RF,
                         signal=-80, noise=-95).snr == 15


# --------------------------------------------------------------------------
# Client: a failed read is None (with a reason), an answered empty list is []
# --------------------------------------------------------------------------

class TestNeighborsReadFailureIsNotEmpty:

    def test_unreachable_node_neighbors_is_none_with_reason(self):
        with patch("utils.aredn.urllib.request.urlopen",
                   side_effect=urllib.error.URLError(TimeoutError("timed out"))):
            client = AREDNClient("10.0.0.1")
            assert client.get_neighbors() is None
        assert client.last_error == "timeout"

    def test_refused_is_unreachable_reason(self):
        with patch("utils.aredn.urllib.request.urlopen",
                   side_effect=urllib.error.URLError(ConnectionRefusedError("refused"))):
            client = AREDNClient("10.0.0.1")
            assert client.get_neighbors() is None
        assert client.last_error == "unreachable"

    def test_answered_with_no_links_is_empty_list(self):
        with _client_with_payload({"node": "N1", "link_info": {}}):
            client = AREDNClient("10.0.0.1")
            assert client.get_neighbors() == []
        assert client.last_error is None

    def test_tui_says_could_not_read_not_no_neighbors(self, capsys):
        from handlers.aredn import AREDNHandler
        h = AREDNHandler()
        h.set_context(MagicMock())
        client = MagicMock()
        client.get_neighbors.return_value = None
        client.last_error = "timeout"
        with patch("handlers.aredn._HAS_AREDN", True), \
                patch("handlers.aredn.clear_screen"), \
                patch.object(AREDNHandler, "_aredn_get_node_ip", return_value="10.0.0.1"), \
                patch("handlers.aredn.AREDNClient", return_value=client):
            h._aredn_neighbors()
        out = capsys.readouterr().out
        assert "No neighbors found" not in out
        assert "Could not read" in out and "timeout" in out
