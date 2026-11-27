"""Live GameAssembly/IL2CPP metadata probes for AIMS ORBIT.

This module uses the supplied dump only as symbol metadata. TypeInfo VAs are
converted to image RVAs using the PE's preferred ImageBase, then probed in the
live module. Method RVAs are read from the attached process for build/runtime
verification. It does not assume TypeInfo addresses are instance-field offsets.
"""
from __future__ import annotations

import json
import re
import struct
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

from .runtime_discovery import (
    FileFingerprint, ModuleInfo, RuntimeDiscoveryError, RuntimeSession,
    fingerprint_file, format_address,
)

TYPEINFO_RE = re.compile(r"^\s*(\S+_TypeInfo)\s+([0-9A-Fa-f]{8,16})\s*$")
CANONICAL_MIN = 0x10000
CANONICAL_MAX = 0x00007FFFFFFFFFFF


@dataclass(frozen=True)
class TypeInfoAnchor:
    symbol: str
    preferred_va: int
    source_line: int


@dataclass(frozen=True)
class AnchorProbe:
    symbol: str
    preferred_va: int
    rva: int | None
    slot_address: int | None
    class_pointer: int | None
    pointer_valid: bool
    class_name_verified: bool
    class_name_pointer_offset: int | None
    note: str


@dataclass(frozen=True)
class MethodProbe:
    symbol: str
    rva: int
    runtime_address: int
    bytes_hex: str
    status: str


@dataclass(frozen=True)
class GetterFieldCandidate:
    displacement: int
    width: int
    instruction_offset: int
    instruction_hex: str
    kind: str
    base_register: str = "rcx"


@dataclass(frozen=True)
class PointerFieldMatch:
    getter_symbol: str
    target_type_symbol: str
    displacement: int
    support_count: int
    sample_targets: tuple[int, ...]


def load_typeinfo_anchors(path: Path) -> list[TypeInfoAnchor]:
    rows: list[TypeInfoAnchor] = []
    with path.open("r", encoding="utf-8", errors="replace") as stream:
        for line_no, line in enumerate(stream, 1):
            match = TYPEINFO_RE.match(line)
            if match:
                rows.append(TypeInfoAnchor(match.group(1), int(match.group(2), 16), line_no))
    return rows


def load_method_rvas(path: Path) -> dict[str, int]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    return {item["symbol"]: int(item["value"], 16) for item in payload.get("method_rvas", [])}


def expected_runtime_class_names(symbol: str) -> set[str]:
    """Return display-name variants emitted for dump-mangled generic TypeInfos.

    TypeInfo dump tools often expand generic arguments into the symbol token,
    while Il2CppClass.name retains the CLR generic definition name. The TypeInfo
    static slot still identifies the concrete instantiation; this alias only
    accommodates the class-name field's generic-definition spelling.
    """
    short_name = symbol.rsplit(".", 1)[-1].removesuffix("_TypeInfo")
    if short_name.startswith("List_"):
        return {"List", "List`1", short_name}
    if short_name.startswith("Dictionary_"):
        return {"Dictionary", "Dictionary`2", short_name}
    if short_name.startswith("IPrimitiveModel_"):
        return {"IPrimitiveModel", "IPrimitiveModel`1", short_name}
    if short_name.startswith("PrimitiveModel_"):
        return {"PrimitiveModel", "PrimitiveModel`1", short_name}
    return {short_name}


def typeinfo_va_to_rva(preferred_va: int, pe_image_base: int, image_size: int) -> int:
    if pe_image_base <= 0 or preferred_va < pe_image_base:
        raise RuntimeDiscoveryError("TypeInfo VA is below the PE preferred image base.")
    rva = preferred_va - pe_image_base
    if rva <= 0 or rva >= image_size - 8:
        raise RuntimeDiscoveryError(
            f"TypeInfo RVA 0x{rva:X} is outside the loaded GameAssembly image (0x{image_size:X})."
        )
    return rva


def analyze_simple_x64_getter(code: bytes) -> list[GetterFieldCandidate]:
    """Recognize common direct loads from ``this`` in x64 IL2CPP getters.

    For scalar/reference returns, Windows x64 normally passes ``this`` in RCX.
    For 12/16-byte value-type returns (e.g. Vector3), a hidden return buffer can
    shift ``this`` to RDX. Both forms are retained as candidates and must be
    checked against live values before a field is accepted.
    """
    out: list[GetterFieldCandidate] = []
    end = min(len(code), 96)
    # (opcode, disp bytes, width, kind, base register)
    patterns = [
        (b"\x48\x8B\x41", 1, 8, "qword", "rcx"),
        (b"\x48\x8B\x81", 4, 8, "qword", "rcx"),
        (b"\x48\x8B\x42", 1, 8, "qword", "rdx"),
        (b"\x48\x8B\x82", 4, 8, "qword", "rdx"),
        (b"\x8B\x41", 1, 4, "dword", "rcx"),
        (b"\x8B\x81", 4, 4, "dword", "rcx"),
        (b"\x8B\x42", 1, 4, "dword", "rdx"),
        (b"\x8B\x82", 4, 4, "dword", "rdx"),
        (b"\x0F\x10\x41", 1, 16, "vector128", "rcx"),
        (b"\x0F\x10\x81", 4, 16, "vector128", "rcx"),
        (b"\x0F\x10\x42", 1, 16, "vector128", "rdx"),
        (b"\x0F\x10\x82", 4, 16, "vector128", "rdx"),
        (b"\xF3\x0F\x10\x41", 1, 4, "float32", "rcx"),
        (b"\xF3\x0F\x10\x81", 4, 4, "float32", "rcx"),
        (b"\xF3\x0F\x10\x42", 1, 4, "float32", "rdx"),
        (b"\xF3\x0F\x10\x82", 4, 4, "float32", "rdx"),
        (b"\x0F\xB6\x41", 1, 1, "byte", "rcx"),
        (b"\x0F\xB6\x81", 4, 1, "byte", "rcx"),
        (b"\x0F\xB6\x42", 1, 1, "byte", "rdx"),
        (b"\x0F\xB6\x82", 4, 1, "byte", "rdx"),
    ]
    for opcode, disp_size, width, kind, base_reg in patterns:
        i = 0
        while i + len(opcode) + disp_size <= end:
            if code[i:i + len(opcode)] == opcode:
                # Do not also parse the trailing ``8B 41 xx`` bytes of a
                # preceding ``48 8B 41 xx`` qword load as a second dword load.
                if opcode in (b"\x8B\x41", b"\x8B\x81", b"\x8B\x42", b"\x8B\x82") and i > 0 and code[i - 1] == 0x48:
                    i += 1
                    continue
                dpos = i + len(opcode)
                disp = code[dpos] if disp_size == 1 else struct.unpack_from("<i", code, dpos)[0]
                instruction = code[i:dpos + disp_size]
                if 0 <= disp <= 0x1000 and disp % min(width, 8) == 0:
                    out.append(GetterFieldCandidate(
                        int(disp), width, i, instruction.hex(" "), kind, base_reg
                    ))
                i = dpos + disp_size
            else:
                i += 1
    unique: dict[tuple[int, int, str], GetterFieldCandidate] = {}
    for item in sorted(out, key=lambda v: (v.instruction_offset, v.base_register)):
        unique.setdefault((item.displacement, item.width, item.base_register), item)
    return list(unique.values())


class LiveGameAssemblyInspector:
    def __init__(self, session: RuntimeSession, typeinfo_dump: Path, runtime_symbol_map: Path):
        self.session = session
        self.game_module = next(
            (m for m in session.modules if m.name.casefold() == "gameassembly.dll"), None
        )
        if self.game_module is None:
            raise RuntimeDiscoveryError("GameAssembly.dll is not loaded in the attached process.")
        self.fingerprint: FileFingerprint = fingerprint_file(self.game_module.path)
        if self.fingerprint.pe_machine != 0x8664:
            raise RuntimeDiscoveryError(
                f"Expected x64 GameAssembly.dll; PE machine is {self.fingerprint.pe_machine!r}."
            )
        if self.fingerprint.pe_image_base is None:
            raise RuntimeDiscoveryError("Could not parse GameAssembly.dll's PE ImageBase.")
        self.anchors = load_typeinfo_anchors(typeinfo_dump)
        self.methods = load_method_rvas(runtime_symbol_map)

    def _verify_class_name(self, class_ptr: int, symbol: str) -> tuple[bool, int | None]:
        expected_names = expected_runtime_class_names(symbol)
        header = self.session.read_address(class_ptr, 0x200)
        for offset in range(0, len(header) - 7, 8):
            candidate = struct.unpack_from("<Q", header, offset)[0]
            if not (CANONICAL_MIN <= candidate <= CANONICAL_MAX):
                continue
            try:
                raw = self.session.read_address(candidate, 96)
            except RuntimeDiscoveryError:
                continue
            token = raw.split(b"\x00", 1)[0]
            if not token or any(ch < 0x20 or ch > 0x7E for ch in token):
                continue
            try:
                text = token.decode("ascii")
            except UnicodeDecodeError:
                continue
            if text in expected_names:
                return True, offset
        return False, None

    def probe_anchor(self, anchor: TypeInfoAnchor) -> AnchorProbe:
        try:
            rva = typeinfo_va_to_rva(anchor.preferred_va, self.fingerprint.pe_image_base,
                                     self.game_module.size)
            slot = self.game_module.base + rva
            raw = self.session.read_module_rva("GameAssembly.dll", rva, 8)
            class_ptr = struct.unpack("<Q", raw)[0]
            valid = CANONICAL_MIN <= class_ptr <= CANONICAL_MAX
            verified = False
            name_offset = None
            if valid:
                try:
                    verified, name_offset = self._verify_class_name(class_ptr, anchor.symbol)
                except RuntimeDiscoveryError:
                    verified = False
            if verified:
                note = f"TypeInfo slot and Il2CppClass name verified (name pointer at class+0x{name_offset:X})."
            elif valid:
                note = "Live slot contains a canonical pointer; class-name verification did not match."
            else:
                note = "Live slot read; pointer is null/non-canonical (class may not be initialized)."
            return AnchorProbe(anchor.symbol, anchor.preferred_va, rva, slot,
                               class_ptr if valid else None, valid, verified, name_offset, note)
        except (RuntimeDiscoveryError, struct.error) as exc:
            return AnchorProbe(anchor.symbol, anchor.preferred_va, None, None, None, False, False, None, str(exc))

    def probe_methods(self, names: Iterable[str] | None = None, length: int = 16) -> list[MethodProbe]:
        wanted = set(names) if names is not None else set(self.methods)
        rows: list[MethodProbe] = []
        for name in sorted(wanted):
            rva = self.methods.get(name)
            if rva is None:
                continue
            try:
                data = self.session.read_module_rva("GameAssembly.dll", rva, length)
                status = "readable"
                raw_hex = data.hex(" ")
            except RuntimeDiscoveryError as exc:
                status = f"unreadable: {exc}"
                raw_hex = ""
            rows.append(MethodProbe(name, rva, self.game_module.base + rva, raw_hex, status))
        return rows

    def resolve_getter_candidates(self, symbols: Iterable[str]) -> dict[str, list[GetterFieldCandidate]]:
        result: dict[str, list[GetterFieldCandidate]] = {}
        for name in symbols:
            rva = self.methods.get(name)
            if rva is None:
                result[name] = []
                continue
            code = self.session.read_module_rva("GameAssembly.dll", rva, 64)
            result[name] = analyze_simple_x64_getter(code)
        return result

    def corroborate_pointer_field(
        self, owner_objects: Iterable[int], getter_symbol: str, target_type_symbol: str,
        *, max_objects: int = 256,
    ) -> list[PointerFieldMatch]:
        """Correlate getter displacements with live object-to-object class pointers.

        A result is emitted only when owner+displacement contains a pointer whose
        first qword equals the independently verified target Il2CppClass pointer.
        This does not assume a field offset from the getter bytes alone.
        """
        anchors = {row.symbol: row for row in self.anchors}
        target_anchor = anchors.get(target_type_symbol)
        if target_anchor is None:
            return []
        target_probe = self.probe_anchor(target_anchor)
        if not target_probe.class_name_verified or not target_probe.class_pointer:
            return []
        candidates = self.resolve_getter_candidates([getter_symbol]).get(getter_symbol, [])
        pointer_candidates = [item for item in candidates if item.width == 8 and item.displacement >= 0]
        if not pointer_candidates:
            return []
        support: dict[int, list[int]] = {item.displacement: [] for item in pointer_candidates}
        for owner in list(owner_objects)[:max_objects]:
            if owner < CANONICAL_MIN or owner > CANONICAL_MAX:
                continue
            for candidate in pointer_candidates:
                field_address = owner + candidate.displacement
                if field_address > CANONICAL_MAX - 8:
                    continue
                try:
                    target = struct.unpack("<Q", self.session.read_address(field_address, 8))[0]
                    if not (CANONICAL_MIN <= target <= CANONICAL_MAX):
                        continue
                    target_class = struct.unpack("<Q", self.session.read_address(target, 8))[0]
                except (RuntimeDiscoveryError, struct.error):
                    continue
                if target_class == target_probe.class_pointer:
                    support[candidate.displacement].append(target)
        matches = [
            PointerFieldMatch(getter_symbol, target_type_symbol, displacement, len(targets), tuple(targets[:8]))
            for displacement, targets in support.items() if targets
        ]
        return sorted(matches, key=lambda item: (-item.support_count, item.displacement))

    def probe_core_anchors(self) -> list[AnchorProbe]:
        wanted = (
            "Game.Battle.BattleModel_TypeInfo",
            "Game.Battle.AimTargetModel_TypeInfo",
            "Game.Battle.BattleEntitiesModel_TypeInfo",
            "Models.Models.WorldEntities.WorldEntitiesModel_TypeInfo",
            "Game.Battle.BattleUpdater_TypeInfo",
            "Models.Models.PlayerBattle.PlayerBattleModel_TypeInfo",
            "Models.Models.BattleCharacter.BattleCharacterModel_TypeInfo",
            "Models.Models.Skeleton.SkeletonModel_TypeInfo",
            "Game.Battle.Entities.Player.Camera.BattleCameraModel_TypeInfo",
            "Game.Battle.Entities.Player.BattleAssistance.AimAssistModel_TypeInfo",
            "Game.Battle.EntityModel.Player.PlayerRotationInputModel_TypeInfo",
            "Game.Battle.Entities.Player.Updaters.BattleAimTargetUpdater_TypeInfo",
            "UnityEngine.Transform_TypeInfo",
            "UnityEngine.Animator_TypeInfo",
            "UnityEngine.GameObject_TypeInfo",
            "UnityEngine.Component_TypeInfo",
            "System.Collections.Generic.List_BattleCharacterModel__TypeInfo",
            "Framework.Core.Collections.ReadOnly.Dictionary_int__BattleCharacterModel__TypeInfo",
            "Models.Models.BattleCharacter.BattleCharacterModel[]_TypeInfo",
            "System.Collections.Generic.Dictionary_int__BattleCharacterModel__TypeInfo",
        )
        index = {row.symbol: row for row in self.anchors}
        return [self.probe_anchor(index[name]) for name in wanted if name in index]


def process_name_matches(process: object, expected_name: str | None) -> bool:
    """Match a process executable name without depending on its install path."""
    if expected_name is None or not str(expected_name).strip():
        return True
    actual = Path(str(getattr(process, "name", ""))).name.casefold()
    expected = Path(str(expected_name)).name.casefold()
    return bool(actual and expected and actual == expected)


def discover_gameassembly_processes(
    process_name: str | None = None,
) -> list[tuple[object, ModuleInfo]]:
    """Return GameAssembly.dll candidates, optionally limited to one executable."""
    from .runtime_discovery import enumerate_processes

    found: list[tuple[object, ModuleInfo]] = []
    for process in enumerate_processes():
        if not process_name_matches(process, process_name):
            continue
        try:
            with RuntimeSession(process) as session:
                modules = list(session.modules)
        except RuntimeDiscoveryError:
            continue
        for module in modules:
            if module.name.casefold() == "gameassembly.dll":
                found.append((process, module))
    return sorted(found, key=lambda item: (item[0].name.casefold(), item[0].pid))
