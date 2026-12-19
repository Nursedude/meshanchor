"""MeshForge port (12-19, MF decision (d)): the ``finding`` disposition — an
observe-only watchdog class that SAW its fault — is its own coverage cell and
count, never dark and never red; the producer's own ``unknown`` keeps its
reason. fleet_truth.py is a byte-identical twin (parity_check); this pins the
behaviour on THIS side too, plus the page that renders it."""

import os

from utils import fleet_truth as ft

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
C = "meshtasticd_clock_unrated"


def _cov(cell):
    wd = {"installed": True, "ts": 1.0, "signals": [],
          "coverage": {C: cell, "service_inactive": {"disp": "clean"}}}
    return ft.merge_coverage(wd, [C, "service_inactive"])


def test_a_finding_is_its_own_cell_never_dark():
    cov = _cov({"disp": "finding", "reason": "seen"})
    assert cov["classes"][C] == {"disp": "finding", "reason": "seen"}
    assert (cov["finding"], cov["dark"], cov["red"], cov["green"]) == (1, 0, 0, 1)


def test_the_producers_unknown_keeps_its_reason():
    cov = _cov({"disp": "unknown", "reason": "no disposition reported this tick"})
    assert cov["classes"][C] == {"disp": "unknown",
                                 "reason": "no disposition reported this tick"}


def test_an_unknown_state_is_named():
    cell = _cov({"disp": "brand_new"})["classes"][C]
    assert cell["disp"] == "unknown" and "brand_new" in cell["reason"]


def test_the_page_renders_findings():
    html = open(os.path.join(ROOT, "web", "fleet_truth.html"), encoding="utf-8").read()
    assert ".cls-chip.finding" in html and "disp === 'finding'" in html
    assert "cov.finding" in html
