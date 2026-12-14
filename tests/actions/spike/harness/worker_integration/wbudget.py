"""Effective budget: the frozen budget tightened by effective_budget.json.

frozen/budget.json is immutable. The owner's plan caps setup at 120 s while
the frozen file says 180 s; the overlay records the stricter value. Every
consumer calls effective(), which refuses an overlay whose base digest does
not match the frozen file and never lets the overlay loosen a frozen value.
"""

import hashlib
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import wtrial  # noqa: E402

FROZEN = os.path.join(HERE, "frozen", "budget.json")
OVERLAY = os.path.join(HERE, "effective_budget.json")
TIME_KEYS = ("setup", "job_wall", "cleanup", "boot_margin", "step_default", "cancel_grace")


class BudgetError(Exception):
    pass


def _load(path):
    with open(path, "rb") as handle:
        data = handle.read()
    return data, json.loads(data)


def effective(frozen_path=FROZEN, overlay_path=OVERLAY):
    """Return the effective limits as a flat dict; raise BudgetError on a mismatched or loosening overlay."""
    raw, frozen = _load(frozen_path)
    _, overlay = _load(overlay_path)
    if overlay.get("base", {}).get("sha256") != hashlib.sha256(raw).hexdigest():
        raise BudgetError("overlay base digest does not match frozen/budget.json")
    times = {}
    for key in TIME_KEYS:
        base = frozen["time_seconds"][key]
        tight = overlay["time_seconds"].get(key, base)
        if not isinstance(tight, int) or tight <= 0 or tight > base:
            raise BudgetError(f"overlay may only tighten time_seconds.{key}")
        times[key] = tight
    job_pids = overlay.get("job_pids_max", frozen["guest"]["job_cgroup"]["pids_max"])
    if job_pids > frozen["guest"]["job_cgroup"]["pids_max"] or job_pids != 512:
        raise BudgetError("job pids ceiling must stay 512")
    worker_pids = overlay.get("worker_pids_max", frozen["guest"]["worker_cgroup"]["pids_max"])
    if worker_pids > frozen["guest"]["worker_cgroup"]["pids_max"]:
        raise BudgetError("overlay may only tighten worker pids")
    if overlay.get("retries", 0) != 0 or overlay.get("development_boots", 0) != 0 or \
            frozen["starts"]["retries"] != 0 or frozen["starts"]["development_boots"] != 0:
        raise BudgetError("retries and development boots must stay zero")
    watchdog = times["setup"] + times["job_wall"] + times["cleanup"] + times["boot_margin"]
    # The ledger and authorization are the trial's in force (wtrial.py); the frozen ones belong to the closed
    # first trial. The cap stays the frozen one: a later trial gets a fresh ledger, never more starts in it.
    try:
        trial = wtrial.active(budget_path=frozen_path)
    except wtrial.TrialError as error:
        raise BudgetError(f"trial overlay refused: {error}") from None
    return {**times, "watchdog": watchdog, "job_pids_max": job_pids, "worker_pids_max": worker_pids,
            "job_memory_mib": frozen["guest"]["job_cgroup"]["memory_max_mib"],
            "worker_memory_mib": frozen["guest"]["worker_cgroup"]["memory_max_mib"],
            "guest_ram_mib": frozen["guest"]["ram_mib"], "vcpus": frozen["guest"]["vcpus"],
            "job_disk_gib": frozen["guest"]["job_disk_gib"], "bytes": dict(frozen["bytes"]),
            "cap": frozen["starts"]["cap"], "ledger_dir": trial["ledger_dir"],
            "authorization": trial["authorization"]}
