from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from aims_orbit_next.kernel_monitor import (  # noqa: E402
    KernelMonitorClient, KernelMonitorError,
    POLICY_AUDIT_PROCESS_HANDLES, POLICY_AUDIT_THREAD_HANDLES,
    POLICY_PROTECT_PROCESS_HANDLES, POLICY_PROTECT_THREAD_HANDLES,
)

EVENT_NAMES = {
    1: "PROCESS_CREATED", 2: "PROCESS_EXITED", 3: "IMAGE_LOADED",
    4: "THREAD_CREATED", 5: "THREAD_EXITED", 6: "PROCESS_HANDLE",
    7: "THREAD_HANDLE", 8: "TARGET_SELECTED", 9: "TARGET_CLEARED",
}


def main() -> int:
    parser = argparse.ArgumentParser(description="AIMS ORBIT Ring-0 telemetry and target protection")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("status", help="query driver status")
    set_target = sub.add_parser("target", help="set the PID to monitor (0 clears it)")
    set_target.add_argument("pid", type=int)
    policy = sub.add_parser("policy", help="set target-handle policy")
    policy.add_argument("mode", choices=("off", "audit", "protect-process", "protect-all"))
    watch = sub.add_parser("watch", help="read queued telemetry events")
    watch.add_argument("--interval", type=float, default=0.25)
    watch.add_argument("--once", action="store_true")
    args = parser.parse_args()

    try:
        with KernelMonitorClient() as client:
            if args.command == "status":
                state = client.query_status()
                print(f"Driver version: 0x{state.version:08X}")
                print(f"Target PID: {state.target_pid or 'none'}; create time: 0x{state.target_create_time:X}")
                print(f"Pending events: {state.pending_events}; dropped events: {state.dropped_events}")
                print(f"Last event sequence: {state.last_sequence}")
                print(f"Callbacks: process={'on' if state.flags & 1 else 'off'}, "
                      f"image={'on' if state.flags & 2 else 'off'}, "
                      f"thread={'on' if state.flags & 4 else 'off'}, "
                      f"object={'on' if state.flags & 8 else 'off'}")
                print(f"Object callback NTSTATUS: 0x{state.ob_callback_status & 0xFFFFFFFF:08X}")
                print(f"Policy flags: 0x{state.policy_flags:X}")
            elif args.command == "target":
                client.set_target_pid(args.pid)
                print(f"Monitoring PID {args.pid}" if args.pid else "Target cleared")
            elif args.command == "policy":
                mapping = {
                    "off": 0,
                    "audit": POLICY_AUDIT_PROCESS_HANDLES | POLICY_AUDIT_THREAD_HANDLES,
                    "protect-process": (POLICY_AUDIT_PROCESS_HANDLES | POLICY_AUDIT_THREAD_HANDLES |
                                         POLICY_PROTECT_PROCESS_HANDLES),
                    "protect-all": (POLICY_AUDIT_PROCESS_HANDLES | POLICY_AUDIT_THREAD_HANDLES |
                                    POLICY_PROTECT_PROCESS_HANDLES | POLICY_PROTECT_THREAD_HANDLES),
                }
                client.set_policy(mapping[args.mode])
                print(f"Policy set to {args.mode}: 0x{mapping[args.mode]:X}")
            else:
                while True:
                    for event in client.get_events():
                        suffix = f" | {event.image_name}" if event.image_name else ""
                        access = (f" ACCESS={event.original_access:08X}->{event.final_desired_access:08X}"
                                  if event.object_kind else "")
                        flags = " FILTERED" if event.flags & 1 else ""
                        base = f" BASE=0x{event.image_base:X}" if event.image_base else ""
                        tid = f" TID={event.thread_id}" if event.thread_id else ""
                        src = f" SOURCE={event.source_process_id}" if event.source_process_id else ""
                        print(f"#{event.sequence} {EVENT_NAMES.get(event.event_type, event.event_type)} "
                              f"PID={event.process_id}{src}{tid}{base} SIZE={event.image_size}"
                              f"{access}{flags}{suffix}")
                    if args.once:
                        break
                    time.sleep(max(0.05, args.interval))
        return 0
    except (KernelMonitorError, OSError, ValueError) as exc:
        print(f"AIMS driver monitor: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
