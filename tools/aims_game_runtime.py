#!/usr/bin/env python3
"""Probe the AIMS GameAssembly runtime through the loaded kernel driver.

This is a diagnostic/runtime bootstrap tool, not a mapper. It expects
AimsOrbitGameRuntime.sys to have been loaded separately and GameAssembly.dll
to have been observed by the driver's image-load callback.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from aims_orbit_next.game_runtime import AimsGameRuntime, RuntimeCandidate  # noqa: E402
from aims_orbit_next.runtime_discovery import format_address  # noqa: E402
from aims_orbit_next.shared_runtime_channel import (  # noqa: E402
    RuntimeChannelError, SharedMemoryRuntimeChannel,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="AIMS ORBIT live GameAssembly runtime probe")
    parser.add_argument("--pid", type=int, help="select a specific GameAssembly process PID")
    parser.add_argument("--resolve-roots", action="store_true",
                        help="perform the bounded AIMS IL2CPP root/rig-link correlation pass")
    parser.add_argument("--scan-mb", type=int, default=128,
                        help="maximum private-heap bytes to scan per root (default: 128)")
    parser.add_argument("--typeinfo", type=Path, default=ROOT / "data/dumps/TYPEINFO_DUMP.txt")
    parser.add_argument("--symbols", type=Path, default=ROOT / "research/aim_runtime_symbols.json")
    return parser


def main() -> int:
    args = build_parser().parse_args()
    runtime = AimsGameRuntime(args.typeinfo, args.symbols)
    try:
        channel = SharedMemoryRuntimeChannel()
    except RuntimeChannelError as exc:
        print(f"Runtime device unavailable: {exc}")
        return 2

    session = None
    try:
        channel.ping()
        kernel = channel.query_status()
        print("AIMS ORBIT GAME RUNTIME")
        print(f"Device: {SharedMemoryRuntimeChannel.__module__} / shared-memory ABI v2 (128 ranges / 64 KiB)")
        if kernel.gameassembly_seen:
            print(f"Kernel image event: PID {kernel.process_id}, base {format_address(kernel.module_base)}, "
                  f"size 0x{kernel.module_size:X}")
        else:
            print("Kernel has not observed GameAssembly.dll; launch/restart the game after driver startup.")

        candidates = runtime.discover()
        matches = [c for c in candidates if kernel.gameassembly_seen
                   and c.process.pid == kernel.process_id
                   and c.module.base == kernel.module_base
                   and c.module.size == kernel.module_size]
        if args.pid is not None:
            matches = [c for c in matches if c.process.pid == args.pid]
        if not matches:
            print("No process/module pair matched the driver's image-load record.")
            if candidates:
                print("PSAPI candidates:")
                for item in candidates:
                    print(f"  PID {item.process.pid:<7} {item.process.name:<28} "
                          f"{format_address(item.module.base)} size=0x{item.module.size:X}")
            return 3
        if len(matches) > 1:
            print("Multiple matching candidates remain; select --pid:")
            for item in matches:
                print(f"  PID {item.process.pid}: {item.process.name}")
            return 4

        candidate = matches[0]
        print(f"Attaching: {candidate.process.name} PID {candidate.process.pid}")
        session, inspector = runtime.attach(candidate, channel=channel)
        print(f"Attached GameAssembly.dll @ {format_address(inspector.game_module.base)}")
        print(f"PE ImageBase: {format_address(inspector.fingerprint.pe_image_base or 0)}")
        print(f"File SHA-256: {inspector.fingerprint.sha256}")

        print("\nTYPEINFO ANCHORS")
        verified = 0
        for row in inspector.probe_core_anchors():
            if row.class_name_verified:
                verified += 1
            print(f"  {'OK' if row.class_name_verified else '--'} {row.symbol}: "
                  f"class={format_address(row.class_pointer or 0)} | {row.note}")
        print(f"Verified anchors: {verified}/{len(inspector.probe_core_anchors())}")

        print("\nMETHOD BYTE SAMPLES")
        for row in inspector.probe_methods((
            "BattleModel.get_BattleEntitiesModel",
            "BattleModel.get_BattleCameraModel",
            "BattleEntitiesModel.get_WorldEntitiesModel",
            "WorldEntitiesModel.get_BattleCharacters",
            "BattleCharacterModel.get_SkeletonModel",
            "BattleCharacterModel.get_SkeletonAnimationModel",
            "SkeletonModel.GetBoneData",
            "SkeletonModel.GetBonesData",
            "SkeletonModel.GetLocalPositionOrientation",
            "BattleCameraModel.get_Position",
            "BattleCameraModel.get_Forward",
        ), 24):
            print(f"  {row.symbol} RVA=0x{row.rva:X}: {row.status} [{row.bytes_hex}]")

        if args.resolve_roots:
            print("\nRESOLVING ROOT CHAIN (bounded scan budget)")
            report = runtime.resolve_root_chain(
                inspector, session, max_scan_bytes=max(8, args.scan_mb) * 1024 * 1024
            )
            print(f"BattleModel instances: {len(report.battle_model_instances)}")
            print(f"BattleCharacterModel instances: {len(report.character_instances)}")
            print(f"Active BattleCharacters in validated array/list: {len(report.active_battle_characters)}")
            for view in report.character_collection_views:
                source = "direct array" if view.direct_array else f"collection+0x{view.source_field_offset:X}"
                print(f"  roster array {format_address(view.array_address)}: "
                      f"{view.matched_count}/{view.count} validated characters ({source})")
            for label, links in (
                ("BattleModel -> BattleEntitiesModel", report.battle_entities_links),
                ("BattleModel -> BattleCameraModel", report.camera_links),
                ("BattleEntitiesModel -> WorldEntitiesModel", report.world_entities_links),
                ("WorldEntitiesModel -> BattleCharacters collection", report.battle_character_collection_links),
                ("BattleCharacterModel -> SkeletonModel", report.skeleton_links),
                ("BattleCharacterModel -> SkeletonAnimationModel", report.skeleton_animation_links),
                ("BattleCharacterModel -> Animator", report.animator_links),
            ):
                print(f"{label}:")
                if not links:
                    print("  not corroborated")
                for link in links:
                    print(f"  field +0x{link.displacement:X}, support={link.support_count}, "
                          f"samples={[format_address(x) for x in link.sample_targets[:4]]}")
        print("\nRuntime probe completed. Bone world positions and frame snapshots are a later sampling stage;")
        print("this probe does not claim ESP/aim output is live yet.")
        return 0
    except Exception as exc:  # show the actual stage that rejected attachment/probing
        print(f"Runtime probe failed: {type(exc).__name__}: {exc}")
        return 5
    finally:
        if session is not None:
            session.close()
        channel.close()


if __name__ == "__main__":
    raise SystemExit(main())
