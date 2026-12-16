"""
AI-generated (Claude, Anthropic); review before relying on it.

Tests for the ptp.dse driver without Vitis or Vivado: each stage's CSV, run.json, --from/--to,
--points, and the post-synthesis front feeding implementation. csim/csynth, the HLS export and
vivado_run.run are stubbed.
"""

import csv
import json
import os

import pytest

from ptp import dse
from ptp.tests.test_hls_dse import HEX, JSON, _report, _space, _stub_run
from ptp.tests.test_hls_impl import _stub_export


def _read_csv(path):
    with open(path, newline="") as f:
        return list(csv.DictReader(f))


def _main(tmp_path, space_path, *extra):
    outdir = tmp_path / "dse"
    dse.main(
        [HEX, JSON, "--space", space_path, "-o", str(outdir), "--packets", "20"]
        + list(extra)
    )
    return outdir


# ----- sweep


def test_sweep_writes_results_and_axes(tmp_path, monkeypatch):
    _stub_run(monkeypatch, {})
    space = _space(tmp_path, {"data_width": [64], "char_per_col": [2, 4]})
    outdir = _main(tmp_path, space)
    rows = _read_csv(outdir / "results.csv")
    assert len(rows) == 2
    assert list(rows[0])[:3] == ["point", "data_width", "char_per_col"]
    assert all(row["csim_passed"] == "False" and row["interval"] == "" for row in rows)
    run = json.loads((outdir / "run.json").read_text())
    assert run["axes"] == ["data_width", "char_per_col"]
    assert list(run["stages"]) == ["sweep"]
    # --to defaults to the sweep
    assert not (outdir / "syn.csv").exists()


def test_prune_limits_points(tmp_path, monkeypatch):
    _stub_run(monkeypatch, {})
    space = _space(tmp_path, {"data_width": [64, 256], "char_per_col": [2, 4]})
    outdir = _main(tmp_path, space, "--prune", "1")
    rows = _read_csv(outdir / "results.csv")
    # one char_per_col kept per data_width
    assert sorted(row["data_width"] for row in rows) == ["256", "64"]
    assert sorted(os.listdir(outdir)) == [
        "point_0",
        "point_1",
        "results.csv",
        "run.json",
    ]


# ----- the whole pipeline


def _sweep_four_points(monkeypatch):
    # point_3 fails csim
    _stub_run(
        monkeypatch,
        {
            "point_0": (True, _report(interval=1)),
            "point_1": (True, _report(interval=2)),
            "point_2": (True, _report(target_clock=5.0)),
            "point_3": (False, None),
        },
    )


SPACE = {"data_width": [64], "ii": [1, 2], "clock": [2.5, 5.0]}

# post-synthesis: point_0 (700 LUT, 40000 Mbps) and point_1 (600 LUT, 20000 Mbps) form the
# front; point_2 (800 LUT, 32000 Mbps) is dominated by point_0
SYN_RESULTS = {
    ("point_0", "syn"): (1.6, 700),
    ("point_1", "syn"): (1.6, 600),
    ("point_2", "syn"): (2.0, 800),
}


def test_pipeline_to_impl(tmp_path, monkeypatch):
    _sweep_four_points(monkeypatch)
    hls_calls, rtl_calls = _stub_export(
        monkeypatch,
        SYN_RESULTS
        | {
            ("point_0", "impl_pass1"): (2.0, 500),
            ("point_0", "impl_pass2"): (1.9, 520),
            ("point_1", "impl_pass1"): (2.0, 400),
        },
    )
    outdir = _main(tmp_path, _space(tmp_path, SPACE), "--to", "impl")

    # every csim-passing point is synthesized, at its HLS clock and without RTL
    syn_calls = sorted(call for call in hls_calls if call[1] == "syn")
    assert syn_calls == [
        ("point_0", "syn", 2.5),
        ("point_1", "syn", 2.5),
        ("point_2", "syn", 5.0),
    ]
    assert len(_read_csv(outdir / "syn.csv")) == 3

    front = {row["point"] for row in _read_csv(outdir / "pareto.csv")}
    assert {"point_0", "point_1"} <= front

    # only the front is implemented, pass 1 at its post-synthesis period
    pass1_calls = sorted(call for call in hls_calls if call[1] == "impl_pass1")
    assert pass1_calls[:2] == [
        ("point_0", "impl_pass1", 1.6),
        ("point_1", "impl_pass1", 1.6),
    ]
    assert {call[0] for call in hls_calls if call[1] != "syn"} == front
    rows = {row["point"]: row for row in _read_csv(outdir / "impl.csv")}
    assert set(rows) == front
    assert rows["point_0"]["hls_syn_LUT"] == "700"
    assert rows["point_0"]["hls_impl_period"] == "1.9"
    assert rows["point_0"]["hls_impl_LUT"] == "520"
    assert rows["point_1"]["hls_impl_throughput_mbps"] == "16000.0"
    # point_0 and point_1 differ only in ii: one RTL task (synthesis and two passes)
    assert rows["point_0"]["rtl_impl_point"] == rows["point_1"]["rtl_impl_point"]
    assert len([call for call in rtl_calls if call[0].endswith("/syn")]) == len(
        {row["rtl_impl_point"] for row in rows.values()}
    )


def test_from_syn_with_points(tmp_path, monkeypatch):
    _sweep_four_points(monkeypatch)
    space = _space(tmp_path, SPACE)
    outdir = _main(tmp_path, space)

    sweep_calls = _stub_run(monkeypatch, {})
    hls_calls, _rtl_calls = _stub_export(monkeypatch, SYN_RESULTS)
    _main(
        tmp_path, space, "--from", "syn", "--to", "syn", "--points", "point_0,point_2"
    )
    assert sweep_calls == []
    assert sorted(call[0] for call in hls_calls) == ["point_0", "point_2"]
    assert sorted(row["point"] for row in _read_csv(outdir / "syn.csv")) == [
        "point_0",
        "point_2",
    ]
    assert not (outdir / "pareto.csv").exists()


def test_from_impl_reads_the_front(tmp_path, monkeypatch):
    _sweep_four_points(monkeypatch)
    _stub_export(monkeypatch, SYN_RESULTS)
    space = _space(tmp_path, SPACE)
    outdir = _main(tmp_path, space, "--to", "frontier")
    front = {row["point"] for row in _read_csv(outdir / "pareto.csv")}

    hls_calls, _rtl_calls = _stub_export(monkeypatch, {})
    _main(tmp_path, space, "--from", "impl", "--to", "impl")
    assert {call[0] for call in hls_calls} == front
    assert len(_read_csv(outdir / "impl.csv")) == len(front)


def test_run_json_records_each_stage(tmp_path, monkeypatch):
    _stub_run(monkeypatch, {"point_0": (True, _report())})
    space = _space(tmp_path, {"data_width": [64]})
    outdir = _main(tmp_path, space)
    _stub_export(monkeypatch, {("point_0", "syn"): (1.6, 700)})
    _main(tmp_path, space, "--from", "syn", "--to", "frontier", "--epsilon", "0.2")

    run = json.loads((outdir / "run.json").read_text())
    assert run["axes"] == ["data_width"]
    assert list(run["stages"]) == ["sweep", "syn", "frontier"]
    frontier = run["stages"]["frontier"]
    assert frontier["arguments"]["epsilon"] == 0.2
    assert frontier["arguments"]["delta"] == 0.1
    assert frontier["arguments"]["fmax_cap"] == 775
    assert frontier["settings"] == {"passes": 2, "tighten": 0.92}
    assert len(frontier["commit"]) == 40
    assert {"started", "elapsed_s", "vitis_run", "vivado"} <= set(frontier)

    # a new sweep starts a new record
    _stub_run(monkeypatch, {})
    _main(tmp_path, space)
    assert list(json.loads((outdir / "run.json").read_text())["stages"]) == ["sweep"]


def test_later_stages_keep_the_sweeps_columns(tmp_path, monkeypatch):
    # the space lost an axis after the sweep; results.csv still has it
    _stub_run(monkeypatch, {"point_0": (True, _report())})
    outdir = _main(tmp_path, _space(tmp_path, {"data_width": [64], "balance": ["on"]}))

    _stub_export(monkeypatch, {("point_0", "syn"): (1.6, 700)})
    _main(
        tmp_path,
        _space(tmp_path, {"data_width": [64]}),
        "--from",
        "syn",
        "--to",
        "frontier",
    )
    (row,) = _read_csv(outdir / "pareto.csv")
    assert row["balance"] == "on"


@pytest.mark.parametrize(
    "extra, message",
    [
        (["--from", "impl", "--to", "syn"], "comes after"),
        (["--points", "point_0"], "--points needs"),
        (["--from", "syn", "--to", "syn", "--points", "point_9"], "point_9"),
    ],
)
def test_bad_stage_arguments(tmp_path, monkeypatch, capsys, extra, message):
    _stub_run(monkeypatch, {"point_0": (True, _report())})
    space = _space(tmp_path, {"data_width": [64]})
    _main(tmp_path, space)
    with pytest.raises(SystemExit):
        _main(tmp_path, space, *extra)
    assert message in capsys.readouterr().err
