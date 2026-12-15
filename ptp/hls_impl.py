"""
AI-generated (Claude, Anthropic); review before relying on it.

Out-of-context Vivado runs of hls_dse points, reusing their csynth results. The Vivado clock
constraint is set per run, separately from the HLS clock a point was scheduled for.
  synthesize  post-synthesis resources and timing of each HLS point (one run per point)
  implement   post-route Fmax of each HLS point and of its RTL counterpart, from two
              implementation passes: the second constrained just below the first's result
"""

import os
import re
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor

from ptp import vivado_run
from ptp.hls_run import VITIS_RUN
from ptp.run import generate

# export_design's report labels, and vivado_run's step, per flow
_REPORT_LABELS = {"syn": "Post-Synthesis", "impl": "Post-Implementation"}
_CP_LABELS = {"syn": "post-synthesis", "impl": "post-implementation"}
_VIVADO_STEPS = {"syn": "synth", "impl": "impl"}

RESOURCES = ("LUT", "FF", "DSP")
RESULT_COLUMNS = ("period", "fmax_mhz", *RESOURCES, "throughput_mbps")
PASSES = 2
# pass 2 is constrained this far below pass 1's achieved period: tight enough that Vivado keeps
# optimizing, loose enough that it doesn't thrash
TIGHTEN = 0.92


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


def _hls_export(point_dir, flow, constraint, name):
    """Runs export_design; its tcl, log and report are kept as <name>.tcl/.log/.rpt."""
    vitis_run = shutil.which(VITIS_RUN)
    if not vitis_run:
        return None
    # every run writes the same report; remove it so a failed run can't leave a stale one
    live_report = _live_report(point_dir)
    if os.path.exists(live_report):
        os.remove(live_report)
    with open(os.path.join(point_dir, f"{name}.tcl"), "w") as f:
        f.write(export_tcl(flow, constraint))
    result = subprocess.run(
        [vitis_run, "--mode", "hls", "--tcl", f"{name}.tcl"],
        cwd=point_dir,
        check=False,
        capture_output=True,
        text=True,
    )
    with open(os.path.join(point_dir, f"{name}.log"), "w") as f:
        f.write(result.stdout + result.stderr)
    saved_report = os.path.join(point_dir, f"{name}.rpt")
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
    """{"period", "resources"} from vivado_run, or None if Vivado failed."""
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
    if not (passed and stats["estimated_clock"]):
        return None
    return {"period": stats["estimated_clock"], "resources": stats["resources"]}


def _passes(run_pass, start):
    """[(constraint, result)]: pass 1 at start, each later pass TIGHTEN below the last result."""
    passes = []
    constraint = start
    for number in range(1, PASSES + 1):
        result = run_pass(constraint, number)
        passes.append((constraint, result))
        if not result:
            break
        constraint = round(TIGHTEN * result["period"], 3)
    return passes


def _hls_passes(point_dir, start):
    return _passes(
        lambda constraint, number: _hls_export(
            point_dir, "impl", constraint, f"impl_pass{number}"
        ),
        start,
    )


def _rtl_passes(hex_path, json_path, rtl_dir, settings, start, part):
    # the RTL has no post-synthesis period of its own yet, so it gets one first
    synthesis = _rtl_run(
        hex_path, json_path, os.path.join(rtl_dir, "syn"), settings, "syn", start, part
    )
    if synthesis:
        start = synthesis["period"]
    return _passes(
        lambda constraint, number: _rtl_run(
            hex_path,
            json_path,
            os.path.join(rtl_dir, f"pass{number}"),
            settings,
            "impl",
            constraint,
            part,
        ),
        start,
    )


def _result_columns(prefix, result, bits_per_cycle):
    if not result:
        return {}
    period = result["period"]
    return {
        f"{prefix}_period": period,
        f"{prefix}_fmax_mhz": round(1000 / period, 1),
        f"{prefix}_throughput_mbps": round(bits_per_cycle * 1000 / period, 1),
    } | {f"{prefix}_{name}": result["resources"].get(name) for name in RESOURCES}


def _pass_columns(prefix, passes, bits_per_cycle):
    """Each pass's constraint and period, then the best pass's results."""
    columns = {}
    for number, (constraint, result) in enumerate(passes, 1):
        columns[f"{prefix}_pass{number}_constraint"] = constraint
        columns[f"{prefix}_pass{number}_period"] = result and result["period"]
    results = [result for _constraint, result in passes if result]
    best = min(results, key=lambda result: result["period"], default=None)
    return columns | _result_columns(prefix, best, bits_per_cycle)


SYN_COLUMNS = ("hls_syn_constraint",) + tuple(
    f"hls_syn_{column}" for column in RESULT_COLUMNS
)
IMPL_COLUMNS = tuple(
    f"{backend}_impl_{column}"
    for backend in ("hls", "rtl")
    for column in (
        *(
            f"pass{n}_{kind}"
            for n in range(1, PASSES + 1)
            for kind in ("constraint", "period")
        ),
        *RESULT_COLUMNS,
    )
) + ("rtl_impl_point",)


def synthesize(outdir, rows, constraint_of, jobs=4):
    """Rows with SYN_COLUMNS added: post-synthesis results of each HLS point at constraint_of(row)."""

    def synthesize_row(row):
        constraint = constraint_of(row)
        result = _hls_export(
            os.path.join(outdir, row["point"]), "syn", constraint, "syn"
        )
        return (
            dict(row)
            | dict.fromkeys(SYN_COLUMNS)
            | {"hls_syn_constraint": constraint}
            | _result_columns("hls_syn", result, row["flit_bits"] / row["interval"])
        )

    with ThreadPoolExecutor(max_workers=jobs) as executor:
        return list(executor.map(synthesize_row, rows))


def implement(
    hex_path, json_path, outdir, rows, start_of, jobs=4, part="xcu280-fsvh2892-2L-e"
):
    """
    Rows with IMPL_COLUMNS added: post-route results of each HLS point and of the RTL backend at
    the same settings, each the better of two passes (pass 1 at start_of(row)). One task per HLS
    point and per distinct RTL settings, all concurrent; rows that differ only in HLS-only axes
    share an RTL task, which starts from the first such row's start_of.
    """
    rtl_starts = {}
    for row in rows:
        rtl_starts.setdefault(_rtl_settings(row), start_of(row))
    rtl_names = {settings: f"rtl_{index}" for index, settings in enumerate(rtl_starts)}

    with ThreadPoolExecutor(max_workers=jobs) as executor:
        hls_futures = [
            executor.submit(
                _hls_passes, os.path.join(outdir, row["point"]), start_of(row)
            )
            for row in rows
        ]
        rtl_futures = {
            settings: executor.submit(
                _rtl_passes,
                hex_path,
                json_path,
                os.path.join(outdir, rtl_names[settings]),
                settings,
                start,
                part,
            )
            for settings, start in rtl_starts.items()
        }
        results = []
        for row, hls_future in zip(rows, hls_futures):
            settings = _rtl_settings(row)
            result = dict(row) | dict.fromkeys(IMPL_COLUMNS)
            result |= _pass_columns(
                "hls_impl", hls_future.result(), row["flit_bits"] / row["interval"]
            )
            # the RTL parser takes one flit per cycle
            result |= _pass_columns(
                "rtl_impl", rtl_futures[settings].result(), row["flit_bits"]
            )
            result["rtl_impl_point"] = rtl_names[settings]
            results.append(result)
    return results
