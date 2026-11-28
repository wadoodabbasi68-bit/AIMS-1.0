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


def _decode_modrm_operand(code: bytes, offset: int, rex: int | None, address_override: bool) -> tuple[int, int, str | None, int | None] | None:
    """Decode the ModRM/SIB/displacement portion of one common x64 instruction.

    Returns ``(next_offset, modrm, base_register, displacement)``. Complex
    SIB-based operands are decoded for instruction length but deliberately do
    not produce a simple owner+offset candidate.
    """
    if offset >= len(code):
        return None
    modrm = code[offset]
    pos = offset + 1
    mod, rm = modrm >> 6, modrm & 7
    rex_b = (rex or 0) & 0x01
    base_register = None
    displacement = 0
    has_sib = mod != 3 and rm == 4

    if mod != 3:
        if has_sib:
            if pos >= len(code):
                return None
            sib = code[pos]
            pos += 1
            base = sib & 7
            if mod == 0 and base == 5:
                if pos + 4 > len(code):
                    return None
                displacement = struct.unpack_from("<i", code, pos)[0]
                pos += 4
            elif mod == 1:
                if pos + 1 > len(code):
                    return None
                displacement = struct.unpack_from("<b", code, pos)[0]
                pos += 1
            elif mod == 2:
                if pos + 4 > len(code):
                    return None
                displacement = struct.unpack_from("<i", code, pos)[0]
                pos += 4
        else:
            if mod == 0 and rm == 5:
                if pos + 4 > len(code):
                    return None
                displacement = struct.unpack_from("<i", code, pos)[0]
                pos += 4
            elif mod == 1:
                if pos + 1 > len(code):
                    return None
                displacement = struct.unpack_from("<b", code, pos)[0]
                pos += 1
            elif mod == 2:
                if pos + 4 > len(code):
                    return None
                displacement = struct.unpack_from("<i", code, pos)[0]
                pos += 4
            if not rex_b and rm == 1:
                base_register = "rcx"
            elif not rex_b and rm == 2:
                base_register = "rdx"
    return pos, modrm, base_register, displacement


def _decode_x64_instruction(code: bytes, offset: int) -> tuple[int, dict[str, object]] | None:
    """Decode enough x64 instruction forms to walk ordinary IL2CPP getters.

    This is intentionally a conservative length decoder, not a general-purpose
    disassembler. Unknown opcodes stop the scan. That is safer than searching
    arbitrary immediate/displacement bytes for patterns that merely resemble
    MOV instructions or RET opcodes.
    """
    pos = offset
    prefixes: set[int] = set()
    rex: int | None = None
    address_override = False
    operand_override = False
    while pos < len(code):
        byte = code[pos]
        if byte in (0xF0, 0xF2, 0xF3, 0x2E, 0x36, 0x3E, 0x26, 0x64, 0x65):
            prefixes.add(byte)
            pos += 1
            continue
        if byte == 0x66:
            prefixes.add(byte)
            operand_override = True
            pos += 1
            continue
        if byte == 0x67:
            prefixes.add(byte)
            address_override = True
            pos += 1
            continue
        if 0x40 <= byte <= 0x4F:
            rex = byte
            pos += 1
            continue
        break
    if pos >= len(code):
        return None

    opcode = code[pos]
    pos += 1
    opcode2: int | None = None
    if opcode == 0x0F:
        if pos >= len(code):
            return None
        opcode2 = code[pos]
        pos += 1
        if opcode2 in range(0x80, 0x90):
            immediate = 2 if operand_override else 4
            if pos + immediate > len(code):
                return None
            return pos + immediate - offset, {"opcode": (0x0F, opcode2), "prefixes": prefixes}
        if opcode2 in (0x38, 0x3A):
            # Three-byte maps are outside the getter subset. Fail closed rather
            # than guessing their instruction length.
            return None
        modrm_opcodes = (
            set(range(0x10, 0x18)) | set(range(0x28, 0x30)) |
            set(range(0x40, 0x50)) | set(range(0x54, 0x60)) |
            {0x1E, 0x1F, 0x2E, 0x2F, 0x6F, 0x7F, 0xAF, 0xB6, 0xB7, 0xBE, 0xBF,
             0xA3, 0xAB, 0xB3, 0xBB, 0xC2, 0xC7, 0xD6}
        )
        if opcode2 not in modrm_opcodes:
            return None
        modrm_info = _decode_modrm_operand(code, pos, rex, address_override)
        if modrm_info is None:
            return None
        pos, modrm, base_register, displacement = modrm_info
        if opcode2 in (0xC2,):
            if pos + 1 > len(code):
                return None
            pos += 1
        detail = {"opcode": (0x0F, opcode2), "prefixes": prefixes,
                  "modrm": modrm, "base_register": base_register,
                  "displacement": displacement, "rex": rex}
        return pos - offset, detail

    # No-ModRM instructions common in compiler-generated getter prologues.
    if opcode in (0xC3, 0x90, 0xCC, 0xC9, 0x9C, 0x9D) or 0x50 <= opcode <= 0x5F:
        return pos - offset, {"opcode": (opcode,), "prefixes": prefixes}
    if opcode == 0xC2:
        if pos + 2 > len(code):
            return None
        return pos + 2 - offset, {"opcode": (opcode,), "prefixes": prefixes}
    if opcode in (0xE8, 0xE9):
        if pos + 4 > len(code):
            return None
        return pos + 4 - offset, {"opcode": (opcode,), "prefixes": prefixes}
    if opcode in (0xEB,) or 0x70 <= opcode <= 0x7F:
        if pos + 1 > len(code):
            return None
        return pos + 1 - offset, {"opcode": (opcode,), "prefixes": prefixes}
    if opcode in (0x68,):
        immediate = 2 if operand_override else 4
        if pos + immediate > len(code):
            return None
        return pos + immediate - offset, {"opcode": (opcode,), "prefixes": prefixes}
    if opcode in (0x6A,):
        if pos + 1 > len(code):
            return None
        return pos + 1 - offset, {"opcode": (opcode,), "prefixes": prefixes}
    if 0xB8 <= opcode <= 0xBF:
        immediate = 8 if rex is not None and (rex & 0x08) else (2 if operand_override else 4)
        if pos + immediate > len(code):
            return None
        return pos + immediate - offset, {"opcode": (opcode,), "prefixes": prefixes}

    # Instructions with a ModRM operand used by normal C/C++ getter code.
    modrm_opcodes = {
        0x01, 0x03, 0x09, 0x0B, 0x21, 0x23, 0x29, 0x2B, 0x31, 0x33,
        0x39, 0x3B, 0x63, 0x80, 0x81, 0x82, 0x83, 0x84, 0x85,
        0x88, 0x89, 0x8A, 0x8B, 0x8D, 0xC0, 0xC1, 0xC6, 0xC7,
        0xD0, 0xD1, 0xD2, 0xD3, 0xF6, 0xF7, 0xFE, 0xFF,
    }
    if opcode not in modrm_opcodes:
        return None
    modrm_info = _decode_modrm_operand(code, pos, rex, address_override)
    if modrm_info is None:
        return None
    pos, modrm, base_register, displacement = modrm_info
    group = (modrm >> 3) & 7
    immediate = 0
    if opcode in (0x80, 0x82, 0x83, 0xC0, 0xC1, 0xC6):
        immediate = 1
    elif opcode in (0x81, 0xC7):
        immediate = 2 if operand_override else 4
    elif opcode == 0xF6 and group in (0, 1):
        immediate = 1
    elif opcode == 0xF7 and group in (0, 1):
        immediate = 2 if operand_override else 4
    if pos + immediate > len(code):
        return None
    pos += immediate
    detail = {"opcode": (opcode,), "prefixes": prefixes,
              "modrm": modrm, "base_register": base_register,
              "displacement": displacement, "rex": rex, "group": group}
    return pos - offset, detail


def analyze_simple_x64_getter(code: bytes) -> list[GetterFieldCandidate]:
    """Recognize direct owner-relative loads in a conservatively decoded x64 getter.

    The walker respects instruction boundaries and stops at the first decoded RET.
    It never treats a byte inside an immediate or displacement as an opcode. Only
    simple RCX/RDX-based loads are returned; callers must still corroborate them
    against live object data and class/type checks before accepting an offset.
    """
    out: list[GetterFieldCandidate] = []
    limit = min(len(code), 96)
    offset = 0
    while offset < limit:
        decoded = _decode_x64_instruction(code[:limit], offset)
        if decoded is None:
            break
        length, detail = decoded
        if length <= 0 or offset + length > limit:
            break
        opcode = detail.get("opcode")
        prefixes = detail.get("prefixes", set())
        base_register = detail.get("base_register")
        displacement = detail.get("displacement")
        modrm = detail.get("modrm")
        width = 0
        kind = ""
        if isinstance(modrm, int) and (modrm >> 6) != 3 and base_register in ("rcx", "rdx"):
            if opcode == (0x8B,):
                rex = detail.get("rex")
                if isinstance(rex, int) and (rex & 0x08):
                    width, kind = 8, "qword"
                else:
                    width, kind = 4, "dword"
            elif opcode == (0x63,):
                width, kind = 4, "dword"
            elif opcode in ((0x0F, 0x10), (0x0F, 0x28)):
                if opcode == (0x0F, 0x28):
                    # MOVAPS/MOVAPD always transfers a full 128-bit value.
                    width, kind = 16, "vector128"
                elif 0xF3 in prefixes:
                    width, kind = 4, "float32"
                elif 0xF2 in prefixes:
                    width, kind = 8, "float64"
                else:
                    width, kind = 16, "vector128"
            elif opcode == (0x0F, 0xB6):
                width, kind = 1, "byte"
            elif opcode == (0x80,) and detail.get("group") == 7:
                # CMP byte ptr [owner+disp], imm8 is a common bool getter form.
                width, kind = 1, "byte"
        if width and isinstance(displacement, int):
            if 0 <= displacement <= 0x1000 and displacement % min(width, 8) == 0:
                instruction = code[offset:offset + length]
                out.append(GetterFieldCandidate(
                    int(displacement), width, offset, instruction.hex(" "), kind,
                    str(base_register),
                ))
        # A decoded RET is the actual function boundary. Opcode-looking bytes
        # in operands have already been consumed as part of their instruction.
        if opcode in ((0xC3,), (0xC2,)):
            break
        offset += length

    unique: dict[tuple[int, int, str], GetterFieldCandidate] = {}
    for item in sorted(out, key=lambda value: (value.instruction_offset, value.base_register)):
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
        # A normal reference-returning instance getter receives `this` in RCX.
        # RDX is only expected for hidden structure-return buffers; accepting it
        # here can mistake an unrelated argument/return slot for the field.
        pointer_candidates = [item for item in candidates
                              if item.width == 8 and item.displacement >= 0
                              and item.base_register == "rcx"]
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
