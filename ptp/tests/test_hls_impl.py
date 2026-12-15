"""
AI-generated (Claude, Anthropic); review before relying on it.

Tests for ptp.hls_impl without Vitis or Vivado: the export tcl, export-report parsing per flow,
per-run report/log files, synthesize, and implement's two passes for HLS and RTL. The HLS export
and vivado_run.run are replaced by stubs.
"""

import os
import re
import types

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


def test_hls_export_keeps_files_per_run(tmp_path, monkeypatch):
    calls = _fake_vitis(monkeypatch, EXPORT_REPORT)
    assert hls_impl._hls_export(str(tmp_path), "syn", 2.0, "syn")["period"] == 1.7
    assert (
        hls_impl._hls_export(str(tmp_path), "impl", 2.5, "impl_pass1")["period"] == 2.01
    )
    assert [call[0] for call in calls] == ["syn.tcl", "impl_pass1.tcl"]
    assert "-vivado_clock 2.0" in (tmp_path / "syn.tcl").read_text()
    assert "-flow impl" in (tmp_path / "impl_pass1.tcl").read_text()
    for name in ("syn", "impl_pass1"):
        assert (tmp_path / f"{name}.log").read_text() == "fake vitis\n"
        assert (tmp_path / f"{name}.rpt").read_text() == EXPORT_REPORT


def test_hls_export_ignores_a_stale_report(tmp_path, monkeypatch):
    # an earlier run's report is still there, and this run writes none
    live_report = hls_impl._live_report(str(tmp_path))
    os.makedirs(os.path.dirname(live_report))
    with open(live_report, "w") as f:
        f.write(EXPORT_REPORT)
    _fake_vitis(monkeypatch, None)
    assert hls_impl._hls_export(str(tmp_path), "syn", 2.0, "syn") is None
    assert not (tmp_path / "syn.rpt").exists()


def _stub_export(monkeypatch, hls_results, rtl_periods=None):
    """
    hls_results: (point, run name) -> (period, LUTs), run names being "syn", "impl_pass1" and
    "impl_pass2"; unlisted runs fail. rtl_periods: "rtl_N/<syn|pass1|pass2>" -> period, default
    2.5 (RTL runs always succeed). Returns the HLS calls (point, run name, constraint) and the
    RTL calls (run directory, step, xdc period).
    """
    rtl_periods = rtl_periods or {}
    hls_calls, rtl_calls = [], []

    def fake_hls_export(point_dir, flow, constraint, name):
        point = os.path.basename(point_dir)
        hls_calls.append((point, name, constraint))
        if (point, name) not in hls_results:
            return None
        period, luts = hls_results[point, name]
        return {"period": period, "resources": {"LUT": luts, "FF": 600, "DSP": 0}}

    def fake_vivado_run(outdir, step="synth"):
        with open(os.path.join(outdir, "vivado.xdc")) as f:
            xdc_period = float(re.search(r"-period (\S+)", f.read()).group(1))
        run = "/".join(outdir.split(os.sep)[-2:])
        rtl_calls.append((run, step, xdc_period))
        stats = {
            "estimated_clock": rtl_periods.get(run, 2.5),
            "resources": {"LUT": 300, "FF": 700, "DSP": 0},
        }
        return True, 1.0, "fake vivado log\n", stats

    monkeypatch.setattr(hls_impl, "_hls_export", fake_hls_export)
    monkeypatch.setattr(hls_impl.vivado_run, "run", fake_vivado_run)
    return hls_calls, rtl_calls


def _passing_row(point, ii=1, clock=2.5, data_width=64, syn_period=None):
    return {
        "point": point,
        "data_width": data_width,
        "ii": ii,
        "csim_passed": True,
        "flit_bits": data_width,
        "interval": ii,
        "target_clock": clock,
        "hls_syn_period": syn_period,
    }


def test_synthesize(tmp_path, monkeypatch):
    hls_calls, rtl_calls = _stub_export(monkeypatch, {("point_0", "syn"): (1.6, 700)})
    rows = [_passing_row("point_0"), _passing_row("point_1", clock=5.0)]
    results = hls_impl.synthesize(str(tmp_path), rows, lambda row: row["target_clock"])
    assert sorted(hls_calls) == [("point_0", "syn", 2.5), ("point_1", "syn", 5.0)]
    assert rtl_calls == []
    point_0, point_1 = results
    assert set(point_0) == set(rows[0]) | set(hls_impl.SYN_COLUMNS)
    assert point_0["hls_syn_constraint"] == 2.5
    assert point_0["hls_syn_period"] == 1.6
    assert point_0["hls_syn_LUT"] == 700
    assert point_0["hls_syn_throughput_mbps"] == 40000.0
    # a failed run keeps its constraint, with empty results
    assert point_1["hls_syn_constraint"] == 5.0
    assert point_1["hls_syn_period"] is None


def _implement(tmp_path, rows):
    for row in rows:
        (tmp_path / row["point"]).mkdir()
    return hls_impl.implement(
        HEX, JSON, str(tmp_path), rows, lambda row: row["hls_syn_period"], jobs=2
    )


def test_implement_two_hls_passes(tmp_path, monkeypatch):
    hls_calls, _rtl_calls = _stub_export(
        monkeypatch,
        {
            ("point_0", "impl_pass1"): (2.0, 500),
            ("point_0", "impl_pass2"): (1.9, 520),  # better: reported
            ("point_1", "impl_pass1"): (2.0, 500),  # better: reported
            ("point_1", "impl_pass2"): (2.1, 480),
        },
    )
    rows = [
        _passing_row("point_0", syn_period=1.6),
        _passing_row("point_1", syn_period=1.5),
        _passing_row("point_2", syn_period=1.4),  # pass 1 fails: no pass 2
    ]
    point_0, point_1, point_2 = _implement(tmp_path, rows)

    # pass 1 at the post-synthesis period, pass 2 at TIGHTEN x pass 1's result
    assert sorted(hls_calls) == [
        ("point_0", "impl_pass1", 1.6),
        ("point_0", "impl_pass2", 1.84),
        ("point_1", "impl_pass1", 1.5),
        ("point_1", "impl_pass2", 1.84),
        ("point_2", "impl_pass1", 1.4),
    ]
    assert point_0["hls_impl_pass1_period"] == 2.0
    assert point_0["hls_impl_pass2_constraint"] == 1.84
    assert point_0["hls_impl_period"] == 1.9
    assert point_0["hls_impl_LUT"] == 520
    assert point_1["hls_impl_period"] == 2.0
    assert point_1["hls_impl_LUT"] == 500
    assert point_1["hls_impl_throughput_mbps"] == 32000.0
    assert point_2["hls_impl_pass1_constraint"] == 1.4
    assert point_2["hls_impl_pass1_period"] is None
    assert point_2["hls_impl_pass2_constraint"] is None
    assert point_2["hls_impl_period"] is None
    assert set(point_2) == set(rows[2]) | set(hls_impl.IMPL_COLUMNS)


def test_implement_rtl_synthesis_then_two_passes(tmp_path, monkeypatch):
    _hls_calls, rtl_calls = _stub_export(
        monkeypatch,
        {},
        {"rtl_0/syn": 1.5, "rtl_0/pass1": 2.0, "rtl_0/pass2": 2.1, "rtl_1/syn": 1.0},
    )
    rows = [
        _passing_row("point_0", syn_period=1.6),
        # HLS-only differences (ii, HLS clock): shares point_0's RTL task
        _passing_row("point_1", ii=2, clock=5.0, syn_period=1.7),
        _passing_row("point_2", data_width=128, syn_period=1.8),
    ]
    point_0, point_1, point_2 = _implement(tmp_path, rows)

    # synthesis at the first sharing row's start, then passes from the RTL's own period
    assert sorted(rtl_calls) == [
        ("rtl_0/pass1", "impl", 1.5),
        ("rtl_0/pass2", "impl", 1.84),
        ("rtl_0/syn", "synth", 1.6),
        # the RTL's 1.0 ns synthesis is below the 1.29 ns clock-network floor
        ("rtl_1/pass1", "impl", 1.29),
        ("rtl_1/pass2", "impl", 2.3),
        ("rtl_1/syn", "synth", 1.8),
    ]
    assert point_0["rtl_impl_point"] == point_1["rtl_impl_point"] == "rtl_0"
    assert point_2["rtl_impl_point"] == "rtl_1"
    assert point_0["rtl_impl_period"] == point_1["rtl_impl_period"] == 2.0
    assert point_0["rtl_impl_LUT"] == 300
    # the RTL takes a flit per cycle, whatever the HLS point's interval
    assert point_1["rtl_impl_throughput_mbps"] == 32000.0
    assert point_2["rtl_impl_throughput_mbps"] == 51200.0


def test_implement_caps_at_the_clock_network_limit(tmp_path, monkeypatch):
    # 775 MHz: no period below 1.29 ns
    hls_calls, _rtl_calls = _stub_export(
        monkeypatch,
        {
            ("point_0", "impl_pass1"): (1.2, 500),  # beats the floor: no pass 2
            ("point_1", "impl_pass1"): (1.35, 500),  # pass 2 would rerun at the floor
            ("point_2", "impl_pass1"): (1.5, 500),
            ("point_2", "impl_pass2"): (1.3, 500),
        },
    )
    rows = [
        _passing_row("point_0", syn_period=1.1),
        _passing_row("point_1", syn_period=1.3),
        _passing_row("point_2", syn_period=1.4),
    ]
    point_0, point_1, point_2 = _implement(tmp_path, rows)
    assert sorted(hls_calls) == [
        ("point_0", "impl_pass1", 1.29),
        ("point_1", "impl_pass1", 1.3),
        ("point_1", "impl_pass2", 1.29),
        ("point_2", "impl_pass1", 1.4),
        ("point_2", "impl_pass2", 1.38),
    ]
    assert point_0["hls_impl_achieved_period"] == 1.2
    assert point_0["hls_impl_period"] == 1.29
    assert point_0["hls_impl_fmax_mhz"] == 775.2
    assert point_0["hls_impl_throughput_mbps"] == round(64 * 1000 / 1.29, 1)
    assert point_1["hls_impl_period"] == 1.35
    assert point_2["hls_impl_period"] == 1.3


def test_pass_stops_when_the_next_constraint_repeats(tmp_path, monkeypatch):
    hls_calls, _rtl_calls = _stub_export(
        monkeypatch, {("point_0", "impl_pass1"): (1.35, 500)}
    )
    _implement(tmp_path, [_passing_row("point_0", syn_period=1.0)])
    # pass 1 at the floor; TIGHTEN x 1.35 is below it, so pass 2 would repeat pass 1
    assert hls_calls == [("point_0", "impl_pass1", 1.29)]


def test_synthesis_period_is_capped(tmp_path, monkeypatch):
    _stub_export(monkeypatch, {("point_0", "syn"): (1.0, 700)})
    (row,) = hls_impl.synthesize(
        str(tmp_path), [_passing_row("point_0")], lambda row: 2.5, fmax_cap_mhz=500
    )
    assert row["hls_syn_achieved_period"] == 1.0
    assert row["hls_syn_period"] == 2.0
