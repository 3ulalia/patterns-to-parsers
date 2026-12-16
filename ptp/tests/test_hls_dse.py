"""
AI-generated (Claude, Anthropic); review before relying on it.

Tests for ptp.hls_dse without Vitis: the space expansion, ptp_est pruning of the front-end axes,
the backend sweep's validation, per-point projects and HLS options, and the Pareto front.
hls_run.run is replaced by a stub with canned csim/csynth outcomes per point.
"""

import json
import os

import pytest

from ptp import hls_dse
from ptp_est import estimate

EXAMPLE = os.path.join(
    os.path.dirname(__file__), "..", "..", "examples", "02_pir_to_rtl"
)
HEX = os.path.join(EXAMPLE, "headers.pir")
JSON = os.path.join(EXAMPLE, "headers.json")


def _space(tmp_path, space):
    path = tmp_path / "space.json"
    path.write_text(json.dumps(space))
    return str(path)


def _report(target_clock=2.5, interval=1):
    # csynth's resource and clock estimates are deliberately ignored by hls_dse
    return {
        "interval": interval,
        "latency_min": 3,
        "latency_max": 3,
        "target_clock": target_clock,
        "estimated_clock": 1.0,
        "resources": {"LUT": 99999, "FF": 400, "BRAM_18K": 0, "URAM": 0, "DSP": 0},
    }


def _stub_run(monkeypatch, outcomes):
    """outcomes: point name -> (passed, report); points not listed fail csim with no report."""
    calls = []

    def fake_run(outdir, step="csim"):
        calls.append((os.path.basename(outdir), step))
        passed, report = outcomes.get(os.path.basename(outdir), (False, None))
        return passed, 0, 1.0, "fake vitis log\n", report

    monkeypatch.setattr(hls_dse, "run", fake_run)
    return calls


# ----- space expansion


def test_rec_product_expands_every_axis():
    points = hls_dse.rec_product(
        {"data_width": [64, 256], "char_per_col": [2, 4], "ii": [1, 2, 3]}
    )
    assert len(points) == 12
    assert len({tuple(sorted(point.items())) for point in points}) == 12
    for point in points:
        assert all(not isinstance(value, list) for value in point.values())


def test_rec_product_edge_cases():
    assert hls_dse.rec_product({}) == [{}]
    assert hls_dse.rec_product({"data_width": [64, 256]}) == [
        {"data_width": 64},
        {"data_width": 256},
    ]


# ----- front end: ptp_est pruning


def test_sweep_frontend_scores_every_setting(tmp_path):
    space = _space(tmp_path, {"data_width": [64, 256], "char_per_col": [2, 4]})
    results = hls_dse.sweep_frontend(HEX, space, JSON)
    assert set(results) == {(64, 2), (64, 4), (256, 2), (256, 4)}
    for (data_width, char_per_col), score in results.items():
        expected = estimate.estimate(
            HEX, JSON, data_width=data_width, char_per_col=char_per_col, dense=False
        )["shared"]
        assert score == expected


def test_sweep_frontend_keeps_lowest_k_per_width(tmp_path):
    space = _space(tmp_path, {"data_width": [64, 256], "char_per_col": [2, 3, 4]})
    everything = hls_dse.sweep_frontend(HEX, space, JSON)
    kept = hls_dse.sweep_frontend(HEX, space, JSON, K=2)
    for width in (64, 256):
        width_scores = [score for key, score in everything.items() if key[0] == width]
        kept_scores = [score for key, score in kept.items() if key[0] == width]
        assert sorted(kept_scores) == sorted(width_scores)[:2]
        assert all(everything[key] == score for key, score in kept.items())


def test_sweep_frontend_skips_invalid_settings(tmp_path):
    # data_width must be a multiple of 4
    space = _space(tmp_path, {"data_width": [30, 64]})
    assert list(hls_dse.sweep_frontend(HEX, space, JSON)) == [(64, None)]


def test_sweep_frontend_estimates_each_setting_once(tmp_path, monkeypatch):
    calls = []

    def fake_estimate(*args, **kwargs):
        calls.append((kwargs["data_width"], kwargs["char_per_col"]))
        return {"shared": 100}

    monkeypatch.setattr(estimate, "estimate", fake_estimate)
    space = _space(
        tmp_path,
        {"data_width": [64, 256], "ii": [1, 2, 4], "balance": ["on", "off"]},
    )
    hls_dse.sweep_frontend(HEX, space, JSON)
    assert sorted(calls) == [(64, None), (256, None)]


# ----- backend sweep


def test_unknown_axis_rejected_before_any_run(tmp_path, monkeypatch):
    calls = _stub_run(monkeypatch, {})
    space = _space(tmp_path, {"data_width": [64], "II": [1, 2]})
    with pytest.raises(ValueError, match="II"):
        hls_dse.sweep_backend(HEX, space, str(tmp_path / "dse"), {(64, None): 1}, JSON)
    assert calls == []
    assert not (tmp_path / "dse").exists()


def test_backend_runs_only_surviving_points(tmp_path, monkeypatch):
    calls = _stub_run(monkeypatch, {})
    space = _space(tmp_path, {"data_width": [64, 256], "ii": [1, 2]})
    rows = hls_dse.sweep_backend(
        HEX, space, str(tmp_path / "dse"), {(64, None): 118}, JSON, packets=20, jobs=2
    )
    assert [row["point"] for row in rows] == ["point_0", "point_1"]
    assert {row["data_width"] for row in rows} == {64}
    assert sorted(row["ii"] for row in rows) == [1, 2]
    assert all(row["ptp_est"] == 118 for row in rows)
    # one csim+csynth run per point, each in its own directory
    assert sorted(calls) == [("point_0", "synth"), ("point_1", "synth")]


def test_backend_passes_hls_options(tmp_path, monkeypatch):
    _stub_run(monkeypatch, {})
    space = _space(tmp_path, {"data_width": [64], "ii": [2], "balance": ["off"]})
    outdir = tmp_path / "dse"
    hls_dse.sweep_backend(HEX, space, str(outdir), {(64, None): 1}, JSON, packets=20)
    directives = (outdir / "point_0" / "directives.tcl").read_text()
    assert "-II 2" in directives
    assert "set_directive_expression_balance -off" in directives
    assert (outdir / "point_0" / "vitis.log").read_text() == "fake vitis log\n"


def test_failed_point_has_empty_synthesis_columns(tmp_path, monkeypatch):
    _stub_run(monkeypatch, {"point_0": (False, _report())})
    space = _space(tmp_path, {"data_width": [64]})
    (row,) = hls_dse.sweep_backend(
        HEX, space, str(tmp_path / "dse"), {(64, None): 1}, JSON, packets=20
    )
    assert row["csim_passed"] is False
    for column in hls_dse.SYNTH_COLUMNS:
        assert row[column] is None, column


def test_passing_point_row(tmp_path, monkeypatch):
    _stub_run(monkeypatch, {"point_0": (True, _report(target_clock=5.0, interval=2))})
    space = _space(tmp_path, {"data_width": [64]})
    (row,) = hls_dse.sweep_backend(
        HEX, space, str(tmp_path / "dse"), {(64, None): 1}, JSON, packets=20
    )
    assert row["csim_passed"] is True
    assert row["flit_bits"] == 64
    assert row["interval"] == 2
    assert row["target_clock"] == 5.0
    assert "LUT" not in row and "estimated_clock" not in row


# ----- Pareto front


def test_pareto_front():
    rows = [
        {"point": "a", "lut": 100, "mbps": 6400.0},  # front
        {"point": "b", "lut": 200, "mbps": 12800.0},  # front
        {"point": "c", "lut": 300, "mbps": 7000.0},  # b: over 10% fewer LUTs
        {"point": "d", "lut": 100, "mbps": 3200.0},  # a: over 1.6x throughput
        {"point": "e", "lut": 210, "mbps": 12800.0},  # within both margins of b
        {"point": "f", "lut": None, "mbps": 99999.0},  # no LUT figure: left out
    ]
    for ordered in (rows, rows[::-1]):
        front = hls_dse.pareto_front(ordered, "lut", "mbps", lut_delta=0.1)
        assert {row["point"] for row in front} == {"a", "b", "e"}
    # no LUT margin: plain dominance
    front = hls_dse.pareto_front(rows, "lut", "mbps", lut_delta=0)
    assert {row["point"] for row in front} == {"a", "b"}
    assert hls_dse.pareto_front([], "lut", "mbps") == []
