"""
AI-generated (Claude, Anthropic); review before relying on it.

DSE driver. Stages, each reading the previous stage's CSV and writing its own in <outdir>:
  sweep     hls_dse: ptp_est pruning, then csim + csynth per point  -> results.csv (+ run.json)
  syn       hls_impl: out-of-context Vivado synthesis of every csim-passing point  -> syn.csv
  frontier  Pareto front of post-synthesis LUTs vs throughput  -> pareto.csv
  impl      hls_impl: Fmax of the front and its RTL counterparts, the better of two
            implementation passes (pass 1 at the post-synthesis period)  -> impl.csv
Synthesis is constrained at each point's HLS clock. run.json records the axes and, per stage, when
it ran, the commit, the Vitis and Vivado installs, and the settings.

python3 -m ptp.dse <pir> [json] --space space.json -o dse_out [--from STAGE] [--to STAGE]
                   [--points p1,p2,...] [--prune K] [--jobs N] [--vivado-jobs N]
                   [--packets N] [--part P] [--epsilon E] [--delta D]
                   [--fmax-cap MHZ]
"""

import argparse
import csv
import datetime
import json
import os
import shutil
import subprocess
import time

from ptp import hls_dse, hls_impl, vivado_run
from ptp.hls_run import VITIS_RUN

STAGES = ("sweep", "syn", "frontier", "impl")
OUTPUTS = {
    "sweep": "results.csv",
    "syn": "syn.csv",
    "frontier": "pareto.csv",
    "impl": "impl.csv",
}


def _cell(text):
    """A CSV cell back to the value a stage wrote."""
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


def _read_csv(path):
    with open(path, newline="") as f:
        return [
            {key: _cell(value) for key, value in row.items()}
            for row in csv.DictReader(f)
        ]


def _write_csv(path, rows):
    # columns in first-seen order, so they follow whatever the rows hold
    fieldnames = list(dict.fromkeys(key for row in rows for key in row))
    with open(path, "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)


def _read_run(outdir):
    path = os.path.join(outdir, "run.json")
    if not os.path.exists(path):
        return {}
    with open(path) as f:
        return json.load(f)


def _write_run(outdir, run):
    with open(os.path.join(outdir, "run.json"), "w") as f:
        json.dump(run, f, indent=2)


def _git(*arguments):
    result = subprocess.run(
        ["git", *arguments],
        cwd=os.path.dirname(os.path.abspath(__file__)),
        check=False,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def _install(program):
    # the resolved path carries the version, e.g. .../Vitis/2023.2/bin/vitis-run
    path = shutil.which(program)
    if not path:
        return None
    return os.path.realpath(path)


def _stage_metadata(arguments):
    return {
        "started": datetime.datetime.now().isoformat(timespec="seconds"),
        "commit": _git("rev-parse", "HEAD") or None,
        "uncommitted_changes": bool(
            _git("status", "--porcelain", "--untracked-files=no")
        ),
        "vitis_run": _install(VITIS_RUN),
        "vivado": _install(vivado_run.VIVADO),
        "arguments": vars(arguments),
        "settings": {"passes": hls_impl.PASSES, "tighten": hls_impl.TIGHTEN},
    }


def _hls_clock(row):
    return row["target_clock"]


def _impl_start(row):
    # post-synthesis periods run optimistic, so pass 1 starts tight; the HLS clock if it failed
    if row["hls_syn_period"]:
        return row["hls_syn_period"]
    return row["target_clock"]


def sweep(arguments, _rows):
    with open(arguments.space, encoding="utf-8") as f:
        axes = list(json.load(f))
    run = _read_run(arguments.outdir)
    run["axes"] = axes
    _write_run(arguments.outdir, run)

    frontend_results = hls_dse.sweep_frontend(
        arguments.hex, arguments.space, arguments.json, arguments.K
    )
    if not frontend_results:
        raise SystemExit("no front-end setting in the space produced a valid design")
    print(
        f"{len(frontend_results)} front-end setting(s) kept: "
        + ", ".join(f"{key}={score}" for key, score in frontend_results.items())
    )
    rows = hls_dse.sweep_backend(
        arguments.hex,
        arguments.space,
        arguments.outdir,
        frontend_results,
        arguments.json,
        arguments.packets,
        arguments.jobs,
        arguments.part,
    )
    passing = len([row for row in rows if row["csim_passed"]])
    print(f"{passing}/{len(rows)} point(s) passed csim")
    return rows


def syn(arguments, rows):
    passing = [row for row in rows if row["csim_passed"]]
    print(f"synthesizing {len(passing)} point(s) ({arguments.vivado_jobs} at once)")
    return hls_impl.synthesize(
        arguments.outdir,
        passing,
        _hls_clock,
        jobs=arguments.vivado_jobs,
        fmax_cap_mhz=arguments.fmax_cap,
    )


def frontier(arguments, rows):
    front = hls_dse.pareto_front(
        rows,
        "hls_syn_LUT",
        "hls_syn_throughput_mbps",
        lut_delta=arguments.delta,
        thrpt_epsilon=arguments.epsilon,
    )
    print(f"{len(front)} Pareto point(s) of {len(rows)}")
    return front


def impl(arguments, rows):
    print(
        f"implementing {len(rows)} point(s) and their RTL counterparts "
        f"({arguments.vivado_jobs} at once)"
    )
    rows = hls_impl.implement(
        arguments.hex,
        arguments.json,
        arguments.outdir,
        rows,
        _impl_start,
        jobs=arguments.vivado_jobs,
        part=arguments.part,
        fmax_cap_mhz=arguments.fmax_cap,
    )
    for row in rows:
        print(
            f"{row['point']}: HLS {row['hls_impl_fmax_mhz']} MHz, {row['hls_impl_LUT']} LUT, "
            f"{row['hls_impl_throughput_mbps']} Mbps; RTL {row['rtl_impl_fmax_mhz']} MHz, "
            f"{row['rtl_impl_LUT']} LUT, {row['rtl_impl_throughput_mbps']} Mbps"
        )
    return rows


STAGE_FUNCTIONS = {"sweep": sweep, "syn": syn, "frontier": frontier, "impl": impl}


def main(argv=None):
    parser = argparse.ArgumentParser(prog="ptp.dse")
    parser.add_argument("hex", help="PIR hex file")
    parser.add_argument("json", nargs="?", help="PIR config JSON")
    parser.add_argument(
        "--space",
        required=True,
        help="JSON object mapping each axis to its list of values",
    )
    parser.add_argument("-o", "--outdir", required=True)
    parser.add_argument(
        "--from",
        dest="first",
        choices=STAGES,
        default="sweep",
        help="first stage to run; later stages start from the previous stage's CSV",
    )
    parser.add_argument(
        "--to", dest="last", choices=STAGES, default="sweep", help="last stage to run"
    )
    parser.add_argument(
        "--points",
        help="comma-separated point names: run the stages on just these (not with --from sweep)",
    )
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
        "--vivado-jobs",
        type=int,
        default=4,
        help="Vivado runs at once (an implementation needs ~8 GB on the U280 part)",
    )
    parser.add_argument(
        "--packets", type=int, default=300, help="csim packets per point"
    )
    parser.add_argument("--part", default="xcu280-fsvh2892-2L-e")
    parser.add_argument(
        "--epsilon",
        type=float,
        default=0.6,
        help="frontier: to dominate a point, another must be at least as good in both and "
        "at least (1+E)x its throughput ...",
    )
    parser.add_argument(
        "--delta",
        type=float,
        default=0.1,
        help="... or at most 1/(1+D) of its LUTs",
    )
    parser.add_argument(
        "--fmax-cap",
        type=float,
        default=hls_impl.FMAX_CAP_MHZ,
        help="clock-network Fmax of the part (MHz); reported periods are capped at it",
    )
    arguments = parser.parse_args(argv)

    first, last = STAGES.index(arguments.first), STAGES.index(arguments.last)
    if first > last:
        parser.error(f"--from {arguments.first} comes after --to {arguments.last}")
    if arguments.points and first == 0:
        parser.error("--points needs --from syn, frontier or impl")
    arguments.outdir = os.path.abspath(arguments.outdir)
    os.makedirs(arguments.outdir, exist_ok=True)

    rows = []
    if first > 0:
        rows = _read_csv(os.path.join(arguments.outdir, OUTPUTS[STAGES[first - 1]]))
    if arguments.points:
        wanted = arguments.points.split(",")
        unknown = set(wanted) - {row["point"] for row in rows}
        if unknown:
            parser.error(f"not in {OUTPUTS[STAGES[first - 1]]}: {sorted(unknown)}")
        rows = [row for row in rows if row["point"] in wanted]

    # a sweep starts a new run; later stages add to its record
    run = {}
    if first > 0:
        run = _read_run(arguments.outdir)
    _write_run(arguments.outdir, run)

    for stage in STAGES[first : last + 1]:
        metadata = _stage_metadata(arguments)
        start = time.monotonic()
        rows = STAGE_FUNCTIONS[stage](arguments, rows)
        path = os.path.join(arguments.outdir, OUTPUTS[stage])
        _write_csv(path, rows)
        metadata["elapsed_s"] = round(time.monotonic() - start, 1)
        # re-read: the sweep stage records the axes
        run = _read_run(arguments.outdir)
        run.setdefault("stages", {})[stage] = metadata
        _write_run(arguments.outdir, run)
        print(f"{stage}: {path} ({metadata['elapsed_s'] / 60:.0f} min)")


if __name__ == "__main__":
    main()
