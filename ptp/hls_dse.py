"""
HLS design-space exploration: ptp_est prunes the front-end axes, then every surviving point is
generated, C-simulated and synthesized with Vitis HLS.

With --impl, each Pareto design (one clock per design) then goes through out-of-context Vivado
implementation, alongside the RTL backend at the same settings, for post-route Fmax and resources.
--impl-only does just that, from an earlier run's results.csv.

python3 -m ptp.hls_dse <pir> [json] --space space.json -o dse_out [--prune K] [--jobs N]
                       [--packets N] [--part P] [--impl | --impl-only] [--impl-jobs N]

The parallel point runner (_run_point / sweep_backend's executor), the CLI (main) and the
implementation stage (best_clock_per_design onward) are AI-generated (Claude, Anthropic);
review before relying on them.
"""

import argparse
import csv
import json
import os
import re
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from ptp import vivado_run
from ptp.hls_report import RESOURCES
from ptp.hls_run import OPTIONS, VITIS_RUN, run
from ptp.run import generate
from ptp_est import estimate


def rec_product(d: dict[str, list[Any]]) -> list[dict[str, Any]]:
    ky = list(d.keys())
    if not ky:
        return [{}]
    return [
        {ky[0]: value} | subdict
        for subdict in rec_product({k: v for k, v in d.items() if k != ky[0]})
        for value in d[ky[0]]
    ]


frontend_axes = ("data_width", "char_per_col")


def sweep_frontend(hex_path, space_path: str, json_path=None, K=0) -> dict[tuple, int]:
    with open(space_path, "r", encoding="utf-8") as f:
        loaded = json.load(f)
    design_space = rec_product({k: v for k, v in loaded.items() if k in frontend_axes})
    # estimatable axes:
    # data width
    # char-per-col
    successful_results = {}
    for des in design_space:
        # pragma HLS unroll
        # :p
        frontend_tuple = tuple(des.get(i) for i in frontend_axes)
        if frontend_tuple in successful_results:
            continue
        try:
            lut_est = estimate.estimate(
                hex_path,
                json_path,
                data_width=frontend_tuple[0],
                char_per_col=frontend_tuple[1],
                dense=False,  # TODO do we want this?
            )["shared"]
        except ValueError:
            continue

        successful_results.update({frontend_tuple: lut_est})

    if K:
        # an improvement, to be used when I care:
        # (width, char_per_col) -> luts, grouped by width
        # by_width = {}
        # for key, luts in successful_results.items():
        #     by_width.setdefault(key[0], []).append((key, luts))
        # return {
        #     key: luts
        #     for entries in by_width.values()
        #     for key, luts in sorted(entries, key=lambda entry: entry[1])[:K]
        # }

        # int width -> (int char_per_col, int luts) list
        rbw = lambda w: [(k[1], v) for k, v in successful_results.items() if k[0] == w]
        # {int width : (int char_per_col, int luts) list}
        results_by_width = {k[0]: rbw(k[0]) for k in successful_results}
        # {int width : (int char_per_col, int luts) sorted list}
        sorted_rbw = {
            k: sorted(v, key=lambda p: p[1]) for k, v in results_by_width.items()
        }
        # {int width : (int char_per_col, int luts) sorted list (len <= K)}
        pruned_rbw = {k: v[:K] for k, v in sorted_rbw.items()}

        # want to return (width, char_per_col) : luts
        flat_rbw = [{(k, p[0]): p[1] for p in v} for k, v in pruned_rbw.items()]

        return {k: v for d in flat_rbw for k, v in d.items()}

    return successful_results


SYNTH_COLUMNS = (
    "interval",
    "latency_min",
    "latency_max",
    "target_clock",
    "estimated_clock",
    *RESOURCES,
    "throughput_mbps",
)

_point_outdir = lambda outdir, index: os.path.join(outdir, f"point_{index}")


def _run_point(
    index,
    design,
    hex_path,
    json_path,
    outdir,
    frontend_params,
    packets,
    part,
):
    """Generate, csim and csynth one point in its own directory (safe to run concurrently)."""
    point_outdir = _point_outdir(outdir, index)
    d, _stats, _nflits = generate(
        hex_path,
        json_path,
        point_outdir,
        data_width=design.get("data_width"),
        char_per_col=design.get("char_per_col"),
        clock=design.get("clock", 10),
        or_encode=design.get("or_encode", False),
        backend="hls",
        part=part,
        hls_options=",".join(
            [f"{key}={value}" for key, value in design.items() if key in OPTIONS]
        ),
        packets=packets,
    )

    passed, mismatches, runtime, log, rep = run(point_outdir, step="synth")
    with open(os.path.join(point_outdir, "vitis.log"), "w") as f:
        f.write(log)

    # one flat CSV row per point; synthesis columns stay None (empty) unless csim passed
    row = {"point": os.path.basename(point_outdir)} | design
    row |= {
        "ptp_est": frontend_params[tuple(design.get(k) for k in frontend_axes)],
        "csim_passed": bool(passed),
        "mismatches": mismatches,
        "runtime_s": round(runtime, 1),
    }
    row |= {column: None for column in SYNTH_COLUMNS}
    if not (rep and passed):
        return row

    row |= {
        "interval": rep["interval"],
        "latency_min": rep["latency_min"],
        "latency_max": rep["latency_max"],
        "target_clock": rep["target_clock"],
        "estimated_clock": rep["estimated_clock"],
    }
    row |= {name: rep["resources"].get(name) for name in RESOURCES}
    if rep["interval"] and rep["estimated_clock"]:
        # Mbit/s at the clock csynth estimates it can reach
        row["throughput_mbps"] = round(
            d.config.data_width
            * (1000 / max(rep["target_clock"], rep["estimated_clock"]))
            / rep["interval"],
            1,
        )
    return row


def sweep_backend(
    hex_path,
    space_path,
    outdir,
    frontend_params: dict[tuple, int],
    json_path=None,
    packets=2000,
    jobs=1,
    part="xcu280-fsvh2892-2L-e",
):
    with open(space_path, "r", encoding="utf-8") as f:
        design_space = rec_product(json.load(f))

    # validate once, before any Vitis run starts
    other_keys = {"clock", "or_encode"} | set(frontend_axes)
    for design in design_space:
        extraneous_keys = [
            key for key in design if key not in OPTIONS and key not in other_keys
        ]
        if len(extraneous_keys) != 0:
            raise ValueError(f"unknown keys {extraneous_keys}")

    pruned_designs = [
        design
        for design in design_space
        if tuple(design.get(axis) for axis in frontend_axes) in frontend_params
    ]

    # each point is a vitis-run subprocess in its own directory, so threads are enough;
    # map keeps the results in point order
    with ThreadPoolExecutor(max_workers=jobs) as executor:
        return list(
            executor.map(
                lambda indexed: _run_point(
                    indexed[0],
                    indexed[1],
                    hex_path,
                    json_path,
                    outdir,
                    frontend_params,
                    packets,
                    part,
                ),
                enumerate(pruned_designs),
            )
        )


def pareto_front(rows):
    """Rows not dominated in (fewer LUTs, more throughput); rows missing either are left out."""
    pareto_pairs = [
        (res["LUT"], res["throughput_mbps"])
        for res in rows
        if res["LUT"] is not None and res["throughput_mbps"] is not None
    ]
    # skyline computation works fine here since we have only two objectives
    dominated = lambda pairs, point: {
        i
        for i in pairs  # all objectives
        if (
            i[0] <= point[0] and i[1] >= point[1]
        )  # that are at least as good in both dims
        and (i[0] < point[0] or i[1] > point[1])  # and strictly better in one
    }

    dominates = lambda pairs, point: {
        i
        for i in pairs  # all objectives
        if (
            i[0] >= point[0] and i[1] <= point[1]
        )  # that are at least as good in both dims
        and (i[0] > point[0] or i[1] < point[1])  # and strictly worse in one
    }

    skyline = set()
    for pair in pareto_pairs:
        domd = dominated(skyline, pair)
        doms = dominates(skyline, pair)
        if len(domd) != 0:
            continue  # we don't want this point, it's dominated by at least one point in the skyline
        skyline = skyline.difference(
            doms
        )  # we don't need any points that this point dominates
        skyline.add(pair)

    pareto_frontier = skyline

    return [i for i in rows if (i["LUT"], i["throughput_mbps"]) in pareto_frontier]


def best_clock_per_design(pareto_rows, axis_columns):
    """
    One row per design, where a design is every axis but clock: the clock with the highest
    estimated throughput, then the fewest LUTs. Without this, the same design at several clock
    targets would be implemented once per target.
    """
    best = {}
    for row in pareto_rows:
        design = tuple(row.get(axis) for axis in axis_columns if axis != "clock")
        incumbent = best.get(design)
        if incumbent is None or (row["throughput_mbps"], -row["LUT"]) > (
            incumbent["throughput_mbps"],
            -incumbent["LUT"],
        ):
            best[design] = row
    return list(best.values())


# reuses the point's csynth results, so no csim/cosim (unlike hls_run's "impl" step)
IMPL_TCL = """\
open_project hls_proj
open_solution sol
export_design -flow impl -rtl verilog
exit
"""

IMPL_RESOURCES = ("LUT", "FF", "DSP")


def parse_export_report(point_dir):
    """{"period", "resources"} from export_design's post-implementation report, or None."""
    path = os.path.join(
        point_dir,
        "hls_proj",
        "sol",
        "impl",
        "report",
        "verilog",
        "parser_top_export.rpt",
    )
    if not os.path.exists(path):
        return None
    with open(path) as f:
        text = f.read()
    period = re.search(r"CP achieved post-implementation:\s*([\d.]+)", text)
    if not period:
        return None
    section = re.search(
        r"Post-Implementation Resource usage(.*?)(?:#===|\Z)", text, re.DOTALL
    )
    resources = {name: None for name in IMPL_RESOURCES}
    if section:
        for name in IMPL_RESOURCES:
            count = re.search(rf"^{name}:\s*(\d+)", section.group(1), re.MULTILINE)
            if count:
                resources[name] = int(count.group(1))
    return {"period": float(period.group(1)), "resources": resources}


def _hls_impl(point_dir):
    vitis_run = shutil.which(VITIS_RUN)
    if not vitis_run:
        return None
    with open(os.path.join(point_dir, "impl.tcl"), "w") as f:
        f.write(IMPL_TCL)
    result = subprocess.run(
        [vitis_run, "--mode", "hls", "--tcl", "impl.tcl"],
        cwd=point_dir,
        check=False,
        capture_output=True,
        text=True,
    )
    with open(os.path.join(point_dir, "impl.log"), "w") as f:
        f.write(result.stdout + result.stderr)
    return parse_export_report(point_dir)


# RTL settings that matter; the HLS-only axes (ii, balance, ...) have no RTL counterpart
_RTL_SETTINGS = ("data_width", "char_per_col", "or_encode", "clock")


def _rtl_settings(row):
    return (
        row.get("data_width"),
        row.get("char_per_col"),
        bool(row.get("or_encode", False)),
        row[
            "target_clock"
        ],  # same constraint as the HLS point, so Fmax compares fairly
    )


def _rtl_impl(hex_path, json_path, rtl_dir, settings, part):
    """(data_width, vivado_run stats or None) for the RTL backend at the given settings."""
    keyword_arguments = dict(zip(_RTL_SETTINGS, settings))
    # the vectors aren't used here, so keep them small
    d, _stats, _nflits = generate(
        hex_path,
        json_path,
        rtl_dir,
        backend="rtl",
        part=part,
        packets=20,
        **keyword_arguments,
    )
    passed, _elapsed, log, stats = vivado_run.run(rtl_dir, step="impl")
    with open(os.path.join(rtl_dir, "vivado.log"), "w") as f:
        f.write(log)
    if not passed:
        return d.config.data_width, None
    return d.config.data_width, stats


IMPL_COLUMNS = (
    "hls_period",
    "hls_fmax_mhz",
    *(f"hls_{name}" for name in IMPL_RESOURCES),
    "hls_throughput_mbps",
    "rtl_point",
    "rtl_period",
    "rtl_fmax_mhz",
    *(f"rtl_{name}" for name in IMPL_RESOURCES),
    "rtl_throughput_mbps",
)


def _impl_row(row, hls, rtl_name, rtl_data_width, rtl):
    result = dict(row) | {column: None for column in IMPL_COLUMNS}
    result["rtl_point"] = rtl_name
    if hls:
        result["hls_period"] = hls["period"]
        result["hls_fmax_mhz"] = round(1000 / hls["period"], 1)
        result |= {f"hls_{name}": hls["resources"][name] for name in IMPL_RESOURCES}
        # rescale csynth's throughput (same width and interval) to the post-route clock
        csynth_period = max(row["target_clock"], row["estimated_clock"])
        result["hls_throughput_mbps"] = round(
            row["throughput_mbps"] * csynth_period / hls["period"], 1
        )
    if rtl and rtl["estimated_clock"]:
        period = rtl["estimated_clock"]
        result["rtl_period"] = period
        result["rtl_fmax_mhz"] = round(1000 / period, 1)
        result |= {f"rtl_{name}": rtl["resources"].get(name) for name in IMPL_RESOURCES}
        # the RTL parser takes one flit per cycle
        result["rtl_throughput_mbps"] = round(rtl_data_width * 1000 / period, 1)
    return result


def implement(hex_path, json_path, outdir, rows, jobs=4, part="xcu280-fsvh2892-2L-e"):
    """
    Out-of-context implementation of each row's HLS point and of the RTL backend at the same
    settings, all concurrently. RTL runs are shared between rows with the same settings.
    """
    rtl_names = {}
    for row in rows:
        rtl_names.setdefault(_rtl_settings(row), f"rtl_{len(rtl_names)}")

    with ThreadPoolExecutor(max_workers=jobs) as executor:
        hls_futures = [
            executor.submit(_hls_impl, os.path.join(outdir, row["point"]))
            for row in rows
        ]
        rtl_futures = {
            settings: executor.submit(
                _rtl_impl,
                hex_path,
                json_path,
                os.path.join(outdir, name),
                settings,
                part,
            )
            for settings, name in rtl_names.items()
        }
        results = []
        for row, hls_future in zip(rows, hls_futures):
            settings = _rtl_settings(row)
            rtl_data_width, rtl = rtl_futures[settings].result()
            results.append(
                _impl_row(
                    row, hls_future.result(), rtl_names[settings], rtl_data_width, rtl
                )
            )
    return results


def _cell(text):
    """A results.csv cell back to the value _run_point wrote."""
    if text == "":
        return None
    if text in ("True", "False"):
        return text == "True"
    for kind in (int, float):
        try:
            return kind(text)
        except ValueError:
            pass
    return text


def _write_csv(path, fieldnames, rows):
    with open(path, "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)


def _describe(row, axis_columns):
    return " ".join(f"{axis}={row.get(axis)}" for axis in axis_columns)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="ptp.hls_dse")
    parser.add_argument("hex", help="PIR hex file")
    parser.add_argument("json", nargs="?", help="PIR config JSON")
    parser.add_argument(
        "--space",
        required=True,
        help="JSON object mapping each axis to its list of values",
    )
    parser.add_argument("-o", "--outdir", required=True)
    parser.add_argument(
        "--prune",
        type=int,
        default=0,
        dest="K",
        help="keep the K front-end settings with the lowest ptp_est score _per data width_ (0 = all)",
    )
    parser.add_argument(
        "--jobs", type=int, default=2, help="Vitis runs at once (each needs a few GB)"
    )
    parser.add_argument(
        "--packets", type=int, default=300, help="csim packets per point"
    )
    parser.add_argument("--part", default="xcu280-fsvh2892-2L-e")
    parser.add_argument("--output", help="results CSV (default: <outdir>/results.csv)")
    parser.add_argument("--pareto", help="pareto CSV (default: <outdir>/pareto.csv)")
    impl_group = parser.add_mutually_exclusive_group()
    impl_group.add_argument(
        "--impl",
        action="store_true",
        help="after the sweep, implement each Pareto design and its RTL counterpart",
    )
    impl_group.add_argument(
        "--impl-only",
        action="store_true",
        help="skip the sweep; implement the Pareto designs of an existing results CSV",
    )
    parser.add_argument(
        "--impl-jobs",
        type=int,
        default=4,
        help="Vivado implementation runs at once (each needs ~8 GB on the U280 part)",
    )
    arguments = parser.parse_args(argv)

    hex_path = arguments.hex
    json_path = arguments.json
    space_path = arguments.space
    outdir = os.path.abspath(arguments.outdir)
    K = arguments.K
    packets = arguments.packets
    output = arguments.output or os.path.join(outdir, "results.csv")
    pareto = arguments.pareto or os.path.join(outdir, "pareto.csv")
    os.makedirs(outdir, exist_ok=True)

    # axis columns in space order, then the fixed result columns
    with open(space_path, "r", encoding="utf-8") as f:
        axis_columns = list(json.load(f))
    fieldnames = (
        ["point"]
        + axis_columns
        + ["ptp_est", "csim_passed", "mismatches", "runtime_s"]
        + list(SYNTH_COLUMNS)
    )

    if arguments.impl_only:
        with open(output, newline="") as f:
            reader = csv.DictReader(f)
            backend_results = [
                {key: _cell(value) for key, value in row.items()} for row in reader
            ]
        # the space file may have changed since the sweep; the CSV's own columns are what ran
        fieldnames = reader.fieldnames
        axis_columns = fieldnames[1 : fieldnames.index("ptp_est")]
    else:
        frontend_results = sweep_frontend(hex_path, space_path, json_path, K)
        if not frontend_results:
            parser.error("no front-end setting in the space produced a valid design")
        print(
            f"{len(frontend_results)} front-end setting(s) kept: "
            + ", ".join(f"{key}={score}" for key, score in frontend_results.items())
        )
        backend_results = sweep_backend(
            hex_path,
            space_path,
            outdir,
            frontend_results,
            json_path,
            packets,
            arguments.jobs,
            arguments.part,
        )
        _write_csv(output, fieldnames, backend_results)
    passing_results = [row for row in backend_results if row["csim_passed"]]
    print(
        f"{len(passing_results)}/{len(backend_results)} point(s) passed csim; {output}"
    )

    pareto_rows = pareto_front(passing_results)
    _write_csv(pareto, fieldnames, pareto_rows)

    if len(pareto_rows) >= 2:
        space_min = min(pareto_rows, key=lambda row: row["LUT"])
        thrpt_max = max(pareto_rows, key=lambda row: row["throughput_mbps"])
        print(
            f"The lowest-space design uses {space_min['LUT']} LUTs ({space_min['throughput_mbps']} Mbps); the highest-throughput design uses {thrpt_max['LUT']} LUTs ({thrpt_max['throughput_mbps']} Mbps)."
        )

    if not (arguments.impl or arguments.impl_only):
        return
    chosen = best_clock_per_design(pareto_rows, axis_columns)
    print(
        f"implementing {len(chosen)} Pareto design(s) and their RTL counterparts "
        f"({arguments.impl_jobs} at once)"
    )
    impl_rows = implement(
        hex_path, json_path, outdir, chosen, arguments.impl_jobs, arguments.part
    )
    impl_path = os.path.join(outdir, "impl.csv")
    _write_csv(impl_path, fieldnames + list(IMPL_COLUMNS), impl_rows)
    for row in impl_rows:
        line = f"{row['point']} ({_describe(row, axis_columns)}):"
        for backend in ("hls", "rtl"):
            if row[f"{backend}_period"] is None:
                line += f" {backend.upper()} failed;"
                continue
            line += (
                f" {backend.upper()} {row[f'{backend}_fmax_mhz']} MHz,"
                f" {row[f'{backend}_LUT']} LUT, {row[f'{backend}_throughput_mbps']} Mbps;"
            )
        print(line.rstrip(";"))
    print(impl_path)


if __name__ == "__main__":
    main()
