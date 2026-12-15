"""CLI polling daemon / single-pass entrypoint for the M2 Linux Actions supervisor."""

import argparse
import os
import secrets
import signal
import socket
import sys
import time
from pathlib import Path

from .client import ControlPlaneError, SupervisorClient
from .confinement import ConfinementError, probe_enforcement
from .executor import execute_claimed_job


def run_once(
    *,
    base_url,
    token,
    image_digest,
    scratch_root,
    machine_id=None,
    protocol_version=1,
    vcpus=2,
    memory_mib=4096,
    pids_max=512,
):
    """Probe Linux confinement, poll for one job, execute it in isolation, and report cleanup."""
    enforcement = probe_enforcement(
        vcpus=vcpus,
        memory_mib=memory_mib,
        pids_max=pids_max,
        require_network_deny=True,
    )
    machine = machine_id or f"{socket.gethostname()}-{os.getpid()}"
    scope_id = f"scope-{secrets.token_hex(8)}"
    client = SupervisorClient(base_url, token)

    poll_resp = client.poll(
        machine_id=machine,
        scope_id=scope_id,
        image_digest=image_digest,
        protocol_version=protocol_version,
        enforcement=enforcement,
    )
    job = poll_resp.get("job")
    if not job:
        return {"claimed": False, "reason": poll_resp.get("reason") or "idle"}

    result = execute_claimed_job(
        client,
        claim_info=job,
        machine_id=machine,
        scope_id=scope_id,
        scratch_root=scratch_root,
    )
    return {"claimed": True, "claim_id": job["claim_id"], "result": result}


def main(argv=None):
    parser = argparse.ArgumentParser(description="Git Platform Actions Linux supervisor (M2).")
    parser.add_argument("--url", required=True, help="Control-plane base URL.")
    parser.add_argument("--token-file", required=True, help="Private file containing supervisor bearer token.")
    parser.add_argument("--image-digest", required=True, help="Pinned pool image digest.")
    parser.add_argument("--scratch-dir", required=True, help="Private disposable scratch root (mode 0700).")
    parser.add_argument("--machine-id", default=None)
    parser.add_argument("--poll-interval", type=float, default=2.0)
    parser.add_argument("--once", action="store_true", help="Run a single poll/execute cycle and exit.")
    args = parser.parse_args(argv)

    token = Path(args.token_file).read_text(encoding="utf-8").strip()
    stop = False

    def _handle_signal(_sig, _frame):
        nonlocal stop
        stop = True

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    while not stop:
        try:
            outcome = run_once(
                base_url=args.url,
                token=token,
                image_digest=args.image_digest,
                scratch_root=args.scratch_dir,
                machine_id=args.machine_id,
            )
            if args.once:
                print(outcome)
                return 0
        except (ConfinementError, ControlPlaneError) as err:
            print(f"supervisor error: {err}", file=sys.stderr)
            if args.once:
                return 1
        time.sleep(max(0.2, args.poll_interval))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
