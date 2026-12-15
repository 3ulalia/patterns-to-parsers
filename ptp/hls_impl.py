"""
AI-generated (Claude, Anthropic); review before relying on it.

Out-of-context Vivado implementation of already-synthesized hls_dse points, for post-route Fmax.

python3 -m ptp.hls_impl <dse outdir> <frontier csv> [--jobs N]
"""

import argparse
import csv
import os
import re
import subprocess
from concurrent.futures import ThreadPoolExecutor

# reuses the point's csynth results: no csim/cosim, unlike hls_run's "impl" step
IMPL_TCL = """
open_project hls_proj
open_solution sol
export_design -flow impl -rtl verilog
exit
"""


def implement(point_dir):
    with open(os.path.join(point_dir, "impl.tcl"), "w") as f:
        f.write(IMPL_TCL)
    result = subprocess.run(
        ["vitis-run", "--mode", "hls", "--tcl", "impl.tcl"],
        cwd=point_dir,
        check=False,
        capture_output=True,
        text=True,
    )
    with open(os.path.join(point_dir, "impl.log"), "w") as f:
        f.write(result.stdout + result.stderr)
    report = os.path.join(
        point_dir,
        "hls_proj",
        "sol",
        "impl",
        "report",
        "verilog",
        "parser_top_export.rpt",
    )
    if not os.path.exists(report):
        return None
    with open(report) as f:
        match = re.search(r"CP achieved post-implementation:\s*([\d.]+)", f.read())
    if not match:
        return None
    return float(match.group(1))


def main(argv=None):
    parser = argparse.ArgumentParser(prog="ptp.hls_impl")
    parser.add_argument("outdir", help="hls_dse output directory")
    parser.add_argument("frontier", help="CSV with a 'point' column")
    parser.add_argument("--jobs", type=int, default=6)
    arguments = parser.parse_args(argv)

    with open(arguments.frontier, newline="") as f:
        rows = list(csv.DictReader(f))
    point_dirs = [os.path.join(arguments.outdir, row["point"]) for row in rows]
    with ThreadPoolExecutor(max_workers=arguments.jobs) as executor:
        periods = list(executor.map(implement, point_dirs))

    for row, period in zip(rows, periods):
        if period is None:
            print(f"{row['point']}: impl failed (see impl.log)")
            continue
        throughput = int(row["data_width"]) * 1000 / period / int(row.get("ii") or 1)
        print(
            f"{row['point']}: {period:.3f} ns, {1000 / period:.1f} MHz, "
            f"{throughput:.0f} Mbps"
        )


if __name__ == "__main__":
    main()
