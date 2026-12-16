"""
HLS design-space exploration sweeps: ptp_est prunes the front-end axes, then every surviving point
is generated, C-simulated and scheduled (csynth) with Vitis HLS. csynth's resource and clock
estimates aren't recorded: they don't predict post-route results (LUTs off by 25-90x on
full_parser), so area and Fmax come from Vivado (ptp.hls_impl). ptp.dse drives both.

The parallel point runner is AI-generated (Claude, Anthropic); review before relying on it.
"""

import json
import os
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from typing import Any

from ptp.hls_run import OPTIONS, run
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
    successful_results = {}
    for des in design_space:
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
        successful_results[frontend_tuple] = lut_est

    if not K:
        return successful_results
    # the K lowest scores per data width
    by_width = {}
    for key, luts in successful_results.items():
        by_width.setdefault(key[0], []).append((key, luts))
    return {
        key: luts
        for entries in by_width.values()
        for key, luts in sorted(entries, key=lambda entry: entry[1])[:K]
    }


SYNTH_COLUMNS = ("flit_bits", "interval", "latency_min", "latency_max", "target_clock")


def _run_point(
    index, design, hex_path, json_path, outdir, frontend_params, packets, part
):
    """Generate, csim and csynth one point in its own directory (safe to run concurrently)."""
    point_outdir = os.path.join(outdir, f"point_{index}")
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
    row = {"point": f"point_{index}"} | design
    row |= {
        "ptp_est": frontend_params[tuple(design.get(k) for k in frontend_axes)],
        "csim_passed": bool(passed),
        "mismatches": mismatches,
        "runtime_s": round(runtime, 1),
    }
    row |= {column: None for column in SYNTH_COLUMNS}
    if rep and passed:
        row["flit_bits"] = d.config.data_width
        row |= {column: rep[column] for column in SYNTH_COLUMNS[1:]}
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
        if extraneous_keys:
            raise ValueError(f"unknown keys {extraneous_keys}")

    pruned_designs = [
        design
        for design in design_space
        if tuple(design.get(axis) for axis in frontend_axes) in frontend_params
    ]

    # each point is a vitis-run subprocess in its own directory, so threads are enough;
    # map keeps the results in point order
    run_point = partial(
        _run_point,
        hex_path=hex_path,
        json_path=json_path,
        outdir=outdir,
        frontend_params=frontend_params,
        packets=packets,
        part=part,
    )
    with ThreadPoolExecutor(max_workers=jobs) as executor:
        return list(executor.map(run_point, range(len(pruned_designs)), pruned_designs))


def pareto_front(
    rows,
    lut_column="LUT",
    throughput_column="throughput_mbps",
    lut_delta=0.1,
    thrpt_epsilon=0.6,
):
    """Rows not dominated in (fewer LUTs, more throughput); rows missing either are left out."""
    pareto_pairs = [
        (res[lut_column], res[throughput_column])
        for res in rows
        if res[lut_column] is not None and res[throughput_column] is not None
    ]
    # skyline computation works fine here since we have only two objectives
    dominated = lambda pairs, point: {
        i
        for i in pairs  # all objectives
        if (
            i[0] <= point[0] and i[1] >= point[1]
        )  # that are at least as good in both dims
        and (
            (i[0] * (1.0 + lut_delta) <= point[0])
            or (i[1] >= (point[1] * (1.0 + thrpt_epsilon)))
            # or exceed it by a threshold in one dimension
        )
    }

    dominates = lambda pairs, point: {
        i
        for i in pairs  # all objectives
        if (
            i[0] >= point[0] and i[1] <= point[1]
        )  # that are at least as good in both dims
        and (
            (i[0] >= point[0] * (1.0 + lut_delta))
            or ((i[1] * (1.0 + thrpt_epsilon)) <= point[1])
            # or are less than it by a threshold in one dimension
        )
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

    return [i for i in rows if (i[lut_column], i[throughput_column]) in pareto_frontier]
