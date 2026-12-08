#!/usr/bin/env python3
"""Run one transcription job under `nice -n 10` and measure it from outside.

Usage: measure.py META.json [--kill-above-mb N] -- COMMAND [ARGS ...]

Records the load average before and after, the wall time, and the peak memory
footprint of the job's process. Footprint is sampled every 2 seconds with
`/usr/bin/footprint -p PID` (its "Footprint: N MB" line), which counts graphics
memory on Apple silicon, unlike RSS. With --kill-above-mb the job is stopped once
its footprint passes N MB (used for the one-call long-input test).

The job's own output (transcript JSON) is written by the job; this wrapper writes
only the measurement record to META.json. The spawn time is stored as a Unix
timestamp so the job's "first result" timestamp gives the cold start.
"""
import json
import os
import re
import subprocess
import sys
import time

SAMPLE_EVERY_S = 2.0
FOOTPRINT_RE = re.compile(r"Footprint:\s+([\d.]+)\s+(KB|MB|GB)")
UNIT_MB = {"KB": 1 / 1024, "MB": 1.0, "GB": 1024.0}


def load_average():
    return [round(x, 2) for x in os.getloadavg()]


def footprint_mb(pid):
    try:
        out = subprocess.run(["/usr/bin/footprint", "-p", str(pid)], capture_output=True,
                             text=True, timeout=30).stdout
    except subprocess.TimeoutExpired:
        return None
    m = FOOTPRINT_RE.search(out)
    return float(m.group(1)) * UNIT_MB[m.group(2)] if m else None


def main():
    args = sys.argv[1:]
    if "--" not in args:
        sys.exit(__doc__)
    split = args.index("--")
    opts, command = args[:split], args[split + 1:]
    meta_path = opts[0]
    kill_above = float(opts[opts.index("--kill-above-mb") + 1]) if "--kill-above-mb" in opts else None

    env = dict(os.environ, HF_HUB_OFFLINE="1", PYTHONDONTWRITEBYTECODE="1")
    meta = {"command": command, "load_avg_start": load_average(), "spawn_epoch": time.time()}
    t0 = time.monotonic()
    # `nice` execs the command, so the PID we sample is the job itself.
    proc = subprocess.Popen(["/usr/bin/nice", "-n", "10", *command], env=env)
    peak, samples, killed = 0.0, [], False
    while proc.poll() is None:
        mb = footprint_mb(proc.pid)
        if mb is not None:
            samples.append([round(time.monotonic() - t0, 1), round(mb, 1)])
            peak = max(peak, mb)
            if kill_above and mb > kill_above:
                proc.terminate()
                killed = True
                proc.wait()
                break
        time.sleep(SAMPLE_EVERY_S)
    meta.update({
        "returncode": proc.wait(),
        "wall_s": round(time.monotonic() - t0, 2),
        "peak_footprint_mb": round(peak, 1),
        "killed_above_mb": kill_above if killed else None,
        "n_samples": len(samples),
        "footprint_samples": samples,
        "load_avg_end": load_average(),
    })
    with open(meta_path, "w") as f:
        json.dump(meta, f, indent=1)
    print(f"{os.path.basename(meta_path)}: rc={meta['returncode']} wall={meta['wall_s']}s "
          f"peak={meta['peak_footprint_mb']}MB load={meta['load_avg_start']}"
          + (" KILLED" if killed else ""), flush=True)
    sys.exit(meta["returncode"])


if __name__ == "__main__":
    main()
