#!/usr/bin/env python3
"""Audit AIMS ORBIT's curated method RVAs and TypeInfo anchors against raw dumps."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
DUMPS = ROOT / "data" / "dumps"
CATALOG = ROOT / "research" / "aim_runtime_symbols.json"
OUTPUT = ROOT / "research" / "dump_validation_report.json"


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def parse_rvas(path: Path) -> dict[str, tuple[int, int]]:
    result: dict[str, tuple[int, int]] = {}
    for line_no, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
        if " = 0x" not in line:
            continue
        symbol, value = line.rsplit(" = ", 1)
        try:
            result[symbol.strip()] = (int(value.strip(), 16), line_no)
        except ValueError:
            continue
    return result


def parse_typeinfo(path: Path) -> dict[str, tuple[int, int]]:
    result: dict[str, tuple[int, int]] = {}
    for line_no, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
        fields = line.split()
        if len(fields) < 2:
            continue
        try:
            result[fields[0]] = (int(fields[1], 16), line_no)
        except ValueError:
            continue
    return result


def main() -> int:
    payload = json.loads(CATALOG.read_text(encoding="utf-8"))
    rva_path = DUMPS / "AllDumpedRVA.txt"
    type_path = DUMPS / "TYPEINFO_DUMP.txt"
    rva_hash, type_hash = sha256(rva_path), sha256(type_path)
    rvas, types = parse_rvas(rva_path), parse_typeinfo(type_path)

    method_results = []
    for row in payload.get("method_rvas", []):
        actual = rvas.get(row["symbol"])
        expected_value = int(row["value"], 16)
        ok = actual is not None and actual[0] == expected_value and actual[1] == int(row["line"])
        method_results.append({
            "symbol": row["symbol"], "rva": row["value"], "catalog_line": row["line"],
            "dump_line": actual[1] if actual else None, "matched": bool(ok),
        })

    type_results = []
    for row in payload.get("typeinfo_anchors", []):
        actual = types.get(row["symbol"])
        expected_value = int(row["value"], 16)
        ok = actual is not None and actual[0] == expected_value and actual[1] == int(row["line"])
        type_results.append({
            "symbol": row["symbol"], "va": row["value"], "catalog_line": row["line"],
            "dump_line": actual[1] if actual else None, "matched": bool(ok),
        })

    core_names = {
        "BattleCharacterModel.get_CenterPosition", "BattleCharacterModel.get_IsDead",
        "BattleCharacterModel.get_Id", "BattleCharacterModel.get_Role",
        "BattleCharacterModel.get_SkeletonModel", "BattleCharacterModel.get_SkeletonAnimationModel",
        "BattleCharacterModel.get_Transform", "BattleCharacterModel.get_ReplicatedTransform",
        "BattleCharacterModel.get_Velocity", "BattleModel.get_AimTargetModel",
        "AimTargetModel.get_CharacterId", "AimTargetModel.get_HasTarget",
        "BattleCameraModel.get_Position", "BattleCameraModel.get_Forward",
        "BattleCameraModel.get_Orientation", "SkeletonModel.GetBoneData",
        "SkeletonModel.GetBonesData", "SkeletonConfig.get_Head1Index",
        "SkeletonConfig.get_Head2Index", "SkeletonConfig.get_NeckIndex",
        "SkeletonConfig.get_Spine2Index", "SkeletonConfig.get_Spine3Index",
        "SkeletonConfig.get_RootIndex", "PlayerRotationInputModel.SetRotation",
        "PlayerRoleDescription.get_IsCitizen", "PlayerRoleDescription.get_IsCivilian",
        "PlayerRoleDescription.get_IsCop", "PlayerRoleDescription.get_IsPrisoner",
        "PlayerRoleDescription.get_IsRobber",
    }
    catalog_by_name = {row["symbol"]: row for row in payload.get("method_rvas", [])}
    core = []
    for symbol in sorted(core_names):
        row = catalog_by_name.get(symbol)
        actual = rvas.get(symbol)
        matched = bool(row and actual and int(row["value"], 16) == actual[0]
                       and int(row["line"]) == actual[1])
        core.append({"symbol": symbol, "rva": row.get("value") if row else None,
                     "dump_line": actual[1] if actual else None, "matched": matched})

    all_hashes_match = (
        rva_hash == payload.get("rva_file_sha256")
        and type_hash == payload.get("typeinfo_file_sha256")
    )
    methods_ok = all(row["matched"] for row in method_results)
    types_ok = all(row["matched"] for row in type_results)
    core_ok = all(row["matched"] for row in core)
    method_count_matches = payload.get("method_count") == len(method_results)
    typeinfo_count_matches = payload.get("typeinfo_anchor_count") == len(type_results)
    report = {
        "schema_version": 1,
        "audit_scope": "text dump/catalog consistency only; not runtime GameAssembly binary verification",
        "dump_files": {
            "AllDumpedRVA.txt": {"sha256": rva_hash, "lines": len(rva_path.read_text(encoding="utf-8", errors="replace").splitlines()),
                                  "parsed_methods": len(rvas)},
            "TYPEINFO_DUMP.txt": {"sha256": type_hash, "lines": len(type_path.read_text(encoding="utf-8", errors="replace").splitlines()),
                                   "parsed_typeinfo": len(types)},
        },
        "catalog": {"method_count": len(method_results), "typeinfo_anchor_count": len(type_results)},
        "validation": {
            "dump_hashes_match_catalog": all_hashes_match,
            "all_method_rvas_match_symbol_value_and_line": methods_ok,
            "all_typeinfo_anchors_match_symbol_value_and_line": types_ok,
            "all_core_symbols_match": core_ok,
            "catalog_method_count_matches_metadata": method_count_matches,
            "catalog_typeinfo_count_matches_metadata": typeinfo_count_matches,
        },
        "core_symbols": core,
        "methods": method_results,
        "typeinfo_anchors": type_results,
        "limitations": [
            "An RVA is a module-relative method location, not a managed instance-field offset.",
            "A TypeInfo VA in the dump is not a live process pointer until the matching binary/build is loaded and validated.",
            "Getter field displacements are inferred from live method bytes and runtime object samples; they are not present in these text dumps.",
            "Live GameAssembly.dll version/hash and class/field layouts still require validation in the target Windows process.",
            "The current rig resolver exposes only Head, optional Head2/Head top, Neck, Spine3/upper chest, Spine2/chest and a geometrically validated Root/pelvis candidate.",
        ],
    }
    OUTPUT.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"report": str(OUTPUT), **report["validation"],
                      "methods": f"{sum(x['matched'] for x in method_results)}/{len(method_results)}",
                      "typeinfo": f"{sum(x['matched'] for x in type_results)}/{len(type_results)}"}, indent=2))
    return 0 if (all_hashes_match and methods_ok and types_ok and core_ok
                 and method_count_matches and typeinfo_count_matches) else 1


if __name__ == "__main__":
    raise SystemExit(main())
