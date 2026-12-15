"""
AI-generated (Claude, Anthropic); review before relying on it.

Tests for ptp.hls_impl without Vitis or Vivado: the export tcl, export-report parsing per flow,
per-flow report/log files, and run_stage with and without the RTL counterpart. The HLS export
and vivado_run.run are replaced by stubs.
"""

import os
import re
import types

import pytest

from ptp import hls_impl
from ptp.tests.test_hls_dse import HEX, JSON

# export_design -flow impl writes both sections; -flow syn only the first
EXPORT_REPORT = """\
#=== Post-Synthesis Resource usage ===
SLICE:            0
LUT:            700
FF:             650
DSP:              0

#=== Post-Implementation Resource usage ===
SLICE:          120
LUT:            512
FF:             640
DSP:              0
BRAM:             0
URAM:             0
SRL:              4

#=== Final timing ===
CP required:                     2.500
CP achieved post-synthesis:      1.700
CP achieved post-implementation: 2.010
Timing met
"""


def test_export_tcl_sets_the_vivado_constraint():
    tcl = hls_impl.export_tcl("syn", 2.0)
    assert "config_export -vivado_clock 2.0\n" in tcl
    assert "export_design -flow syn -rtl verilog\n" in tcl
    assert tcl.index("config_export") < tcl.index("export_design")


def test_parse_export_report_per_flow(tmp_path):
    path = tmp_path / "export.rpt"
    assert hls_impl.parse_export_report(str(path), "impl") is None
    path.write_text(EXPORT_REPORT)
    assert hls_impl.parse_export_report(str(path), "syn") == {
        "period": 1.7,
        "resources": {"LUT": 700, "FF": 650, "DSP": 0},
    }
    assert hls_impl.parse_export_report(str(path), "impl") == {
        "period": 2.01,
        "resources": {"LUT": 512, "FF": 640, "DSP": 0},
    }


def test_parse_export_report_without_the_flows_timing(tmp_path):
    path = tmp_path / "export.rpt"
    path.write_text(EXPORT_REPORT.replace("post-implementation", "x"))
    assert hls_impl.parse_export_report(str(path), "impl") is None


def _fake_vitis(monkeypatch, report_text):
    """vitis-run stand-in that writes report_text as the live export report (None: writes none)."""
    calls = []

    def fake_run(command, cwd, **_kwargs):
        calls.append((command[-1], cwd))
        if report_text is not None:
            os.makedirs(os.path.dirname(hls_impl._live_report(cwd)), exist_ok=True)
            with open(hls_impl._live_report(cwd), "w") as f:
                f.write(report_text)
        return types.SimpleNamespace(stdout="fake vitis\n", stderr="")

    monkeypatch.setattr(hls_impl.shutil, "which", lambda name: "/fake/vitis-run")
    monkeypatch.setattr(hls_impl.subprocess, "run", fake_run)
    return calls


def test_hls_export_keeps_files_per_flow(tmp_path, monkeypatch):
    calls = _fake_vitis(monkeypatch, EXPORT_REPORT)
    assert hls_impl._hls_export(str(tmp_path), "syn", 2.0)["period"] == 1.7
    assert hls_impl._hls_export(str(tmp_path), "impl", 2.5)["period"] == 2.01
    assert [call[0] for call in calls] == ["syn.tcl", "impl.tcl"]
    assert "-vivado_clock 2.0" in (tmp_path / "syn.tcl").read_text()
    assert "-vivado_clock 2.5" in (tmp_path / "impl.tcl").read_text()
    for flow in ("syn", "impl"):
        assert (tmp_path / f"{flow}.log").read_text() == "fake vitis\n"
        assert (tmp_path / f"{flow}.rpt").read_text() == EXPORT_REPORT


def test_hls_export_ignores_a_stale_report(tmp_path, monkeypatch):
    # an earlier flow's report is still there, and this run writes none
    live_report = hls_impl._live_report(str(tmp_path))
    os.makedirs(os.path.dirname(live_report))
    with open(live_report, "w") as f:
        f.write(EXPORT_REPORT)
    _fake_vitis(monkeypatch, None)
    assert hls_impl._hls_export(str(tmp_path), "syn", 2.0) is None
    assert not (tmp_path / "syn.rpt").exists()


def _stub_export(monkeypatch, hls_results, rtl_period=2.5):
    """
    hls_results: (point, flow) -> (period, LUTs); unlisted runs fail. RTL always succeeds.
    Returns the HLS calls (point, flow, constraint) and RTL calls (directory, step, xdc period).
    """
    hls_calls, rtl_calls = [], []

    def fake_hls_export(point_dir, flow, constraint):
        point = os.path.basename(point_dir)
        hls_calls.append((point, flow, constraint))
        if (point, flow) not in hls_results:
            return None
        period, luts = hls_results[point, flow]
        return {"period": period, "resources": {"LUT": luts, "FF": 600, "DSP": 0}}

    def fake_vivado_run(outdir, step="synth"):
        with open(os.path.join(outdir, "vivado.xdc")) as f:
            xdc_period = float(re.search(r"-period (\S+)", f.read()).group(1))
        rtl_calls.append((os.path.basename(outdir), step, xdc_period))
        stats = {
            "estimated_clock": rtl_period,
            "resources": {"LUT": 300, "FF": 700, "DSP": 0},
        }
        return True, 1.0, "fake vivado log\n", stats

    monkeypatch.setattr(hls_impl, "_hls_export", fake_hls_export)
    monkeypatch.setattr(hls_impl.vivado_run, "run", fake_vivado_run)
    return hls_calls, rtl_calls


def _passing_row(point, ii=1, clock=2.5, data_width=64):
    return {
        "point": point,
        "data_width": data_width,
        "ii": ii,
        "csim_passed": True,
        "flit_bits": data_width,
        "interval": ii,
        "target_clock": clock,
    }


def test_run_stage_syn_without_rtl(tmp_path, monkeypatch):
    hls_calls, rtl_calls = _stub_export(monkeypatch, {("point_0", "syn"): (1.6, 700)})
    rows = [_passing_row("point_0"), _passing_row("point_1", clock=5.0)]
    results = hls_impl.run_stage(
        HEX,
        JSON,
        str(tmp_path),
        rows,
        "syn",
        lambda row: row["target_clock"],
        with_rtl=False,
    )
    assert sorted(hls_calls) == [("point_0", "syn", 2.5), ("point_1", "syn", 5.0)]
    assert rtl_calls == []
    point_0, point_1 = results
    assert set(point_0) == set(rows[0]) | set(hls_impl.stage_columns("syn", False))
    assert point_0["hls_syn_constraint"] == 2.5
    assert point_0["hls_syn_period"] == 1.6
    assert point_0["hls_syn_LUT"] == 700
    assert point_0["hls_syn_throughput_mbps"] == 40000.0
    # a failed run keeps its constraint, with empty results
    assert point_1["hls_syn_constraint"] == 5.0
    assert point_1["hls_syn_period"] is None


def test_run_stage_impl_shares_rtl_runs(tmp_path, monkeypatch):
    hls_calls, rtl_calls = _stub_export(
        monkeypatch,
        {("point_0", "impl"): (2.0, 500), ("point_1", "impl"): (2.0, 400)},
    )
    rows = [
        _passing_row("point_0"),
        _passing_row("point_1", ii=2, clock=5.0),  # HLS-only differences: same RTL run
        _passing_row("point_2", data_width=128),  # HLS export fails
    ]
    for row in rows:
        (tmp_path / row["point"]).mkdir()
    # constrained independently of each point's HLS clock
    results = hls_impl.run_stage(
        HEX, JSON, str(tmp_path), rows, "impl", lambda row: 2.0, jobs=2
    )

    assert [row["point"] for row in results] == ["point_0", "point_1", "point_2"]
    assert sorted(hls_calls) == [
        ("point_0", "impl", 2.0),
        ("point_1", "impl", 2.0),
        ("point_2", "impl", 2.0),
    ]
    assert sorted(rtl_calls) == [
        ("rtl_impl_0", "impl", 2.0),
        ("rtl_impl_1", "impl", 2.0),
    ]

    point_0, point_1, point_2 = results
    # 64 bits / interval at the 2.0 ns post-route period
    assert point_0["hls_impl_throughput_mbps"] == 32000.0
    assert point_0["hls_impl_fmax_mhz"] == 500.0
    assert point_0["hls_impl_LUT"] == 500
    assert point_1["hls_impl_throughput_mbps"] == 16000.0
    assert point_2["hls_impl_period"] is None and point_2["hls_impl_LUT"] is None
    assert point_0["rtl_impl_point"] == point_1["rtl_impl_point"] == "rtl_impl_0"
    assert point_2["rtl_impl_point"] == "rtl_impl_1"
    assert point_0["rtl_impl_LUT"] == 300
    assert point_0["rtl_impl_throughput_mbps"] == 25600.0
    assert point_2["rtl_impl_throughput_mbps"] == 51200.0


def test_run_stage_separates_rtl_runs_by_constraint(tmp_path, monkeypatch):
    _hls_calls, rtl_calls = _stub_export(monkeypatch, {})
    rows = [_passing_row("point_0"), _passing_row("point_1", clock=5.0)]
    hls_impl.run_stage(
        HEX, JSON, str(tmp_path), rows, "syn", lambda row: row["target_clock"]
    )
    assert sorted(rtl_calls) == [
        ("rtl_syn_0", "synth", 2.5),
        ("rtl_syn_1", "synth", 5.0),
    ]


def test_run_stage_rejects_unknown_flow(tmp_path):
    with pytest.raises(ValueError, match="route"):
        hls_impl.run_stage(HEX, JSON, str(tmp_path), [], "route", lambda row: 2.0)
