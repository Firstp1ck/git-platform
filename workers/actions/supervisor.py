"""CLI polling daemon / single-pass entrypoint for the M2 Linux Actions supervisor."""

import argparse
import secrets
import signal
import socket
import sys
import time
from pathlib import Path

from .client import ControlPlaneError, SupervisorClient
from .confinement import ConfinementError, measure_rootfs_digest, probe_enforcement
from .executor import execute_claimed_job


def default_machine_id():
    """Return a durable host machine identity that persists across supervisor restarts."""
    mid_file = Path("/etc/machine-id")
    if mid_file.is_file():
        raw = mid_file.read_text(encoding="utf-8", errors="ignore").strip()
        if raw:
            return f"{socket.gethostname()}-{raw[:16]}"
    return socket.gethostname()


def run_once(
    *,
    base_url,
    token,
    scratch_root,
    image_digest=None,
    rootfs_dir=None,
    machine_id=None,
    protocol_version=1,
    vcpus=2,
    memory_mib=4096,
    pids_max=512,
    scratch_mib=16384,
):
    """Measure executed rootfs, probe Linux confinement, poll for one job, run it, and tear down."""
    measured_digest = measure_rootfs_digest(rootfs_dir=rootfs_dir)
    if image_digest is not None and image_digest != measured_digest:
        raise ConfinementError(
            f"Configured image_digest ({image_digest}) does not match measured rootfs digest ({measured_digest})."
        )

    enforcement = probe_enforcement(
        vcpus=vcpus,
        memory_mib=memory_mib,
        pids_max=pids_max,
        scratch_mib=scratch_mib,
        rootfs_dir=rootfs_dir,
        require_network_deny=True,
    )
    machine = machine_id or default_machine_id()
    scope_id = f"scope-{secrets.token_hex(8)}"
    client = SupervisorClient(base_url, token)

    poll_resp = client.poll(
        machine_id=machine,
        scope_id=scope_id,
        image_digest=measured_digest,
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
        rootfs_dir=rootfs_dir,
    )
    return {"claimed": True, "claim_id": job["claim_id"], "result": result}


def main(argv=None):
    parser = argparse.ArgumentParser(description="Git Platform Actions Linux supervisor (M2).")
    parser.add_argument("--url", required=True, help="Control-plane base URL.")
    parser.add_argument("--token-file", required=True, help="Private file containing supervisor bearer token.")
    parser.add_argument(
        "--image-digest",
        default=None,
        help="Optional expected pool image digest; refused unless it matches the measured rootfs digest.",
    )
    parser.add_argument(
        "--rootfs-dir",
        default=None,
        help="Optional immutable read-only rootfs directory to measure and bind as /.",
    )
    parser.add_argument("--scratch-dir", required=True, help="Private disposable scratch root (mode 0700).")
    parser.add_argument("--machine-id", default=None, help="Durable enrolled machine identifier.")
    parser.add_argument("--scratch-mib", type=int, default=16384)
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
                rootfs_dir=args.rootfs_dir,
                scratch_root=args.scratch_dir,
                machine_id=args.machine_id,
                scratch_mib=args.scratch_mib,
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
