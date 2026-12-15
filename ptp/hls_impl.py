"""
AI-generated (Claude, Anthropic); review before relying on it.

Out-of-context Vivado runs of hls_dse points (reusing their csynth results), optionally alongside
the RTL backend at the same settings: "syn" for post-synthesis resources and timing, "impl" for
post-route Fmax. The Vivado clock constraint is set per run, separately from the HLS clock the
point was scheduled for.
"""

import os
import re
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor

from ptp import vivado_run
from ptp.hls_run import VITIS_RUN
from ptp.run import generate

FLOWS = ("syn", "impl")
# export_design's report labels, and vivado_run's step, per flow
_REPORT_LABELS = {"syn": "Post-Synthesis", "impl": "Post-Implementation"}
_CP_LABELS = {"syn": "post-synthesis", "impl": "post-implementation"}
_VIVADO_STEPS = {"syn": "synth", "impl": "impl"}

RESOURCES = ("LUT", "FF", "DSP")
STAGE_COLUMNS = ("constraint", "period", "fmax_mhz", *RESOURCES, "throughput_mbps")


def export_tcl(flow, constraint):
    # reuses the point's csynth results, so no csim/cosim (unlike hls_run's "impl" step)
    return (
        "open_project hls_proj\n"
        "open_solution sol\n"
        f"config_export -vivado_clock {constraint}\n"
        f"export_design -flow {flow} -rtl verilog\n"
        "exit\n"
    )


def _live_report(point_dir):
    return os.path.join(
        point_dir,
        "hls_proj",
        "sol",
        "impl",
        "report",
        "verilog",
        "parser_top_export.rpt",
    )


def parse_export_report(path, flow):
    """{"period", "resources"} from an export_design report for the given flow, or None."""
    if not os.path.exists(path):
        return None
    with open(path) as f:
        text = f.read()
    period = re.search(rf"CP achieved {_CP_LABELS[flow]}:\s*([\d.]+)", text)
    if not period:
        return None
    section = re.search(
        rf"{_REPORT_LABELS[flow]} Resource usage(.*?)(?:#===|\Z)", text, re.DOTALL
    )
    resources = {name: None for name in RESOURCES}
    if section:
        for name in RESOURCES:
            count = re.search(rf"^{name}:\s*(\d+)", section.group(1), re.MULTILINE)
            if count:
                resources[name] = int(count.group(1))
    return {"period": float(period.group(1)), "resources": resources}


def _hls_export(point_dir, flow, constraint):
    """Runs export_design; its tcl, log and report are kept as <flow>.tcl/.log/.rpt."""
    vitis_run = shutil.which(VITIS_RUN)
    if not vitis_run:
        return None
    # both flows write the same report; remove it so a failed run can't leave a stale one
    live_report = _live_report(point_dir)
    if os.path.exists(live_report):
        os.remove(live_report)
    with open(os.path.join(point_dir, f"{flow}.tcl"), "w") as f:
        f.write(export_tcl(flow, constraint))
    result = subprocess.run(
        [vitis_run, "--mode", "hls", "--tcl", f"{flow}.tcl"],
        cwd=point_dir,
        check=False,
        capture_output=True,
        text=True,
    )
    with open(os.path.join(point_dir, f"{flow}.log"), "w") as f:
        f.write(result.stdout + result.stderr)
    saved_report = os.path.join(point_dir, f"{flow}.rpt")
    if os.path.exists(live_report):
        shutil.copyfile(live_report, saved_report)
    return parse_export_report(saved_report, flow)


def _rtl_settings(row):
    """generate() arguments for the RTL counterpart; HLS-only axes (ii, clock, ...) don't apply."""
    return (
        ("data_width", row["flit_bits"]),
        ("char_per_col", row.get("char_per_col")),
        ("or_encode", bool(row.get("or_encode", False))),
    )


def _rtl_run(hex_path, json_path, rtl_dir, settings, flow, constraint, part):
    """vivado_run stats, or None if Vivado failed."""
    # the vectors aren't used here, so keep them small
    generate(
        hex_path,
        json_path,
        rtl_dir,
        backend="rtl",
        part=part,
        packets=20,
        clock=constraint,
        **dict(settings),
    )
    passed, _elapsed, log, stats = vivado_run.run(rtl_dir, step=_VIVADO_STEPS[flow])
    with open(os.path.join(rtl_dir, "vivado.log"), "w") as f:
        f.write(log)
    return stats if passed else None


def stage_columns(flow, with_rtl):
    backends = ("hls", "rtl") if with_rtl else ("hls",)
    columns = [
        f"{backend}_{flow}_{column}" for backend in backends for column in STAGE_COLUMNS
    ]
    if with_rtl:
        columns.append(f"rtl_{flow}_point")
    return columns


def _columns(prefix, constraint, period, resources, bits_per_cycle):
    columns = {f"{prefix}_constraint": constraint}
    if not period:
        return columns
    return (
        columns
        | {
            f"{prefix}_period": period,
            f"{prefix}_fmax_mhz": round(1000 / period, 1),
            f"{prefix}_throughput_mbps": round(bits_per_cycle * 1000 / period, 1),
        }
        | {f"{prefix}_{name}": resources.get(name) for name in RESOURCES}
    )


def run_stage(
    hex_path,
    json_path,
    outdir,
    rows,
    flow,
    constraint_of,
    with_rtl=True,
    jobs=4,
    part="xcu280-fsvh2892-2L-e",
):
    """
    Out-of-context Vivado `flow` ("syn" or "impl") on each row's HLS point, at the constraint
    constraint_of(row) returns, and with_rtl on the RTL backend at the same settings and
    constraint; all concurrently. RTL runs are shared between rows that agree on both. Returns
    the rows with stage_columns(flow, with_rtl) added.
    """
    if flow not in FLOWS:
        raise ValueError(f"unknown flow {flow}")
    rtl_names = {}
    if with_rtl:
        for row in rows:
            rtl_names.setdefault(
                (_rtl_settings(row), constraint_of(row)), f"rtl_{flow}_{len(rtl_names)}"
            )

    with ThreadPoolExecutor(max_workers=jobs) as executor:
        hls_futures = [
            executor.submit(
                _hls_export,
                os.path.join(outdir, row["point"]),
                flow,
                constraint_of(row),
            )
            for row in rows
        ]
        rtl_futures = {
            key: executor.submit(
                _rtl_run,
                hex_path,
                json_path,
                os.path.join(outdir, name),
                key[0],
                flow,
                key[1],
                part,
            )
            for key, name in rtl_names.items()
        }
        results = []
        for row, hls_future in zip(rows, hls_futures):
            hls = hls_future.result() or {"period": None, "resources": {}}
            result = dict(row) | dict.fromkeys(stage_columns(flow, with_rtl))
            result |= _columns(
                f"hls_{flow}",
                constraint_of(row),
                hls["period"],
                hls["resources"],
                row["flit_bits"] / row["interval"],
            )
            if with_rtl:
                key = (_rtl_settings(row), constraint_of(row))
                rtl = rtl_futures[key].result() or {}
                result[f"rtl_{flow}_point"] = rtl_names[key]
                # the RTL parser takes one flit per cycle
                result |= _columns(
                    f"rtl_{flow}",
                    constraint_of(row),
                    rtl.get("estimated_clock"),
                    rtl.get("resources", {}),
                    row["flit_bits"],
                )
            results.append(result)
    return results
