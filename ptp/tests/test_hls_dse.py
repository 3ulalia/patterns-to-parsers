"""
AI-generated (Claude, Anthropic); review before relying on it.

Tests for ptp.hls_dse without Vitis: the space expansion, ptp_est pruning of the front-end axes,
the backend sweep's validation, per-point projects and HLS options, and the results / Pareto CSVs.
hls_run.run is replaced by a stub that returns canned csim/csynth outcomes per point.
"""

import csv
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


def _report(lut, estimated_clock, interval=1):
    return {
        "interval": interval,
        "latency_min": 3,
        "latency_max": 3,
        "target_clock": 10.0,
        "estimated_clock": estimated_clock,
        "resources": {"LUT": lut, "FF": 400, "BRAM_18K": 0, "URAM": 0, "DSP": 0},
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


def _read_csv(path):
    with open(path, newline="") as f:
        return list(csv.DictReader(f))


def _main(tmp_path, space_path, *extra):
    outdir = tmp_path / "dse"
    hls_dse.main(
        [HEX, JSON, "--space", space_path, "-o", str(outdir), "--packets", "20"]
        + list(extra)
    )
    return outdir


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
    _stub_run(monkeypatch, {"point_0": (False, _report(100, 5.0))})
    space = _space(tmp_path, {"data_width": [64]})
    (row,) = hls_dse.sweep_backend(
        HEX, space, str(tmp_path / "dse"), {(64, None): 1}, JSON, packets=20
    )
    assert row["csim_passed"] is False
    for column in hls_dse.SYNTH_COLUMNS:
        assert row[column] is None, column


def test_passing_point_row(tmp_path, monkeypatch):
    _stub_run(monkeypatch, {"point_0": (True, _report(900, 5.0, interval=2))})
    space = _space(tmp_path, {"data_width": [64]})
    (row,) = hls_dse.sweep_backend(
        HEX, space, str(tmp_path / "dse"), {(64, None): 1}, JSON, packets=20
    )
    assert row["csim_passed"] is True
    assert row["LUT"] == 900
    assert row["FF"] == 400
    assert row["interval"] == 2
    # 64 bits * 200 MHz / II 2
    assert row["throughput_mbps"] == 6400.0


# ----- CLI: results.csv and pareto.csv


def test_cli_writes_csvs_when_nothing_passes(tmp_path, monkeypatch):
    _stub_run(monkeypatch, {})
    space = _space(tmp_path, {"data_width": [64], "char_per_col": [2, 4]})
    outdir = _main(tmp_path, space)
    rows = _read_csv(outdir / "results.csv")
    assert len(rows) == 2
    assert list(rows[0])[:3] == ["point", "data_width", "char_per_col"]
    assert all(row["csim_passed"] == "False" and row["LUT"] == "" for row in rows)
    assert _read_csv(outdir / "pareto.csv") == []


def test_cli_pareto_front(tmp_path, monkeypatch):
    # throughput = 64 * 1000 / estimated_clock (II 1)
    _stub_run(
        monkeypatch,
        {
            "point_0": (True, _report(100, 10.0)),  # 100 LUT, 6400: front
            "point_1": (True, _report(200, 5.0)),  # 200 LUT, 12800: front
            "point_2": (True, _report(300, 8.0)),  # dominated by point_1
            "point_3": (True, _report(100, 20.0)),  # dominated by point_0
            "point_4": (True, _report(None, 1.0)),  # no LUT figure: left out
            "point_5": (False, None),  # failed csim
        },
    )
    space = _space(tmp_path, {"data_width": [64], "ii": [1, 2, 3, 4, 5, 6]})
    outdir = _main(tmp_path, space)
    assert len(_read_csv(outdir / "results.csv")) == 6
    front = _read_csv(outdir / "pareto.csv")
    assert sorted(row["point"] for row in front) == ["point_0", "point_1"]


def test_cli_prune_limits_points(tmp_path, monkeypatch):
    _stub_run(monkeypatch, {})
    space = _space(tmp_path, {"data_width": [64, 256], "char_per_col": [2, 4]})
    outdir = _main(tmp_path, space, "--prune", "1")
    rows = _read_csv(outdir / "results.csv")
    # one char_per_col kept per data_width
    assert sorted(row["data_width"] for row in rows) == ["256", "64"]
    assert sorted(os.listdir(outdir)) == [
        "pareto.csv",
        "point_0",
        "point_1",
        "results.csv",
    ]
