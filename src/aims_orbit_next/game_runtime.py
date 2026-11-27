"""GameAssembly runtime built on the AIMS shared-memory driver channel.

The routine follows RRTool's useful sequencing (discover roots -> validate
IL2CPP class pointers -> correlate game-specific getter fields -> sample live
objects), but uses AIMS dump symbols and a different data transport. It never
imports RRTool RVAs or assumes its IL2CPP field offsets.
"""
from __future__ import annotations

import ctypes
import struct
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

from .runtime_discovery import (
    ModuleInfo, ProcessInfo, PointerScanResult, RuntimeDiscoveryError,
    RuntimeSession, module_rva_address,
)
from .shared_runtime_channel import (
    SharedMemoryRuntimeChannel, RuntimeChannelError,
    MAX_READS, MAX_READ_BYTES, MAX_BATCH_BYTES,
)
from .live_introspection import LiveGameAssemblyInspector, AnchorProbe, PointerFieldMatch
from .collection_introspection import CharacterArrayView, discover_character_arrays
from .dictionary_introspection import DictionaryEntryView, discover_dictionary_entries


@dataclass(frozen=True)
class RuntimeCandidate:
    process: ProcessInfo
    module: ModuleInfo


@dataclass(frozen=True)
class RootChainReport:
    probes: tuple[AnchorProbe, ...]
    battle_model_instances: tuple[int, ...]
    battle_entities_links: tuple[PointerFieldMatch, ...]
    world_entities_links: tuple[PointerFieldMatch, ...]
    battle_character_collection_links: tuple[PointerFieldMatch, ...]
    character_collection_views: tuple[CharacterArrayView, ...]
    active_battle_characters: tuple[int, ...]
    camera_links: tuple[PointerFieldMatch, ...]
    character_instances: tuple[int, ...]
    skeleton_links: tuple[PointerFieldMatch, ...]
    skeleton_animation_links: tuple[PointerFieldMatch, ...]
    animator_links: tuple[PointerFieldMatch, ...]
    scans: tuple[PointerScanResult, ...]
    dictionary_views: tuple[DictionaryEntryView, ...] = ()


class DriverBackedRuntimeSession:
    """RuntimeSession-compatible view whose byte reads use shared memory.

    PSAPI/VirtualQueryEx remain metadata operations. Actual target bytes are
    obtained in bounded batches through AimsOrbitGameRuntime's pinned buffer.
    """

    def __init__(
        self,
        process: ProcessInfo,
        expected_module: ModuleInfo,
        channel: SharedMemoryRuntimeChannel,
        *,
        owns_channel: bool = False,
    ):
        self.metadata = RuntimeSession(process)
        self.channel = channel
        self.owns_channel = owns_channel
        self.process = self.metadata.process
        self.modules = list(self.metadata.modules)
        self._closed = False
        module = next((m for m in self.modules if m.name.casefold() == "gameassembly.dll"), None)
        if module is None:
            self.metadata.close()
            raise RuntimeDiscoveryError("GameAssembly.dll disappeared before driver attachment.")
        if module.base != expected_module.base or module.size != expected_module.size:
            self.metadata.close()
            raise RuntimeDiscoveryError("GameAssembly.dll base/size changed; refresh candidates.")
        if self.process.creation_time is None:
            self.metadata.close()
            raise RuntimeDiscoveryError("Process creation time is unavailable; refusing PID-only attachment.")
        if module.pid != self.process.pid:
            self.metadata.close()
            raise RuntimeDiscoveryError("Module PID does not match the selected process.")
        try:
            state = self.channel.attach_game(
                self.process.pid, self.process.creation_time, module.base, module.size
            )
            if not state.target_attached or state.process_id != self.process.pid:
                raise RuntimeDiscoveryError("Driver did not confirm the selected GameAssembly process.")
        except Exception:
            self.metadata.close()
            if owns_channel:
                self.channel.close()
            raise
        self.game_module = module

    @property
    def attached(self) -> bool:
        if self._closed:
            return False
        try:
            state = self.channel.query_status()
            return state.target_attached and state.process_id == self.process.pid
        except RuntimeChannelError:
            return False

    def refresh_modules(self) -> list[ModuleInfo]:
        self.modules = self.metadata.refresh_modules()
        return list(self.modules)

    def read_address(self, address: int, length: int) -> bytes:
        if self._closed:
            raise RuntimeDiscoveryError("The shared-memory game runtime is closed.")
        try:
            # The kernel holds the exact referenced EPROCESS and revalidates its
            # lifetime on every batch. Avoid a separate QUERY_STATUS round-trip
            # for every scan chunk; that would double the mailbox traffic.
            return self.channel.read_address(address, length)
        except RuntimeChannelError as exc:
            raise RuntimeDiscoveryError(str(exc)) from exc

    def read_many(self, ranges: Iterable[tuple[int, int]]) -> list[bytes | None]:
        """Read many small fields with one shared-channel exchange per 128-range protocol cap.

        A failed batch is retried as individual reads so one stale actor pointer
        cannot discard otherwise-valid results from the same sample. This is the
        main latency optimization used by the external snapshot sampler.
        """
        if self._closed:
            raise RuntimeDiscoveryError("The shared-memory game runtime is closed.")
        requested = [(int(address), int(length)) for address, length in ranges]
        if any(address < 0x10000 or length <= 0 or length > MAX_READ_BYTES
               for address, length in requested):
            raise ValueError("Batched reads require user addresses and 1..4096 bytes per range.")
        results: list[bytes | None] = [None] * len(requested)
        cursor = 0
        while cursor < len(requested):
            batch: list[tuple[int, int]] = []
            total = 0
            while cursor < len(requested) and len(batch) < MAX_READS:
                item = requested[cursor]
                if batch and total + item[1] > MAX_BATCH_BYTES:
                    break
                batch.append(item)
                total += item[1]
                cursor += 1
            start = cursor - len(batch)
            try:
                values = self.channel.read_batch(batch)
                if len(values) != len(batch):
                    raise RuntimeChannelError("Driver returned an incomplete batch result.")
                for index, value in enumerate(values):
                    if len(value) == batch[index][1]:
                        results[start + index] = value
            except RuntimeChannelError:
                for index, (address, length) in enumerate(batch):
                    try:
                        value = self.channel.read_address(address, length)
                        if len(value) == length:
                            results[start + index] = value
                    except RuntimeChannelError:
                        results[start + index] = None
        return results

    def read_module_rva(self, module_name: str, rva: int, length: int = 16) -> bytes:
        module = next((m for m in self.modules if m.name.casefold() == module_name.casefold()), None)
        if module is None:
            raise RuntimeDiscoveryError(f"Module {module_name} is not loaded.")
        address = module_rva_address(module, rva, length)
        return self.read_address(address, length)

    def scan_pointer_instances(
        self,
        pointer: int,
        *,
        max_bytes: int = 512 * 1024 * 1024,
        max_hits: int = 10000,
        chunk_size: int = 64 * 1024,
    ) -> PointerScanResult:
        """Search readable private regions using driver-backed 4 KiB read batches."""
        if self._closed or not self.attached:
            raise RuntimeDiscoveryError("The shared-memory game runtime is detached.")
        if pointer < 0x10000 or pointer > 0x00007FFFFFFFFFFF:
            raise RuntimeDiscoveryError("Class pointer is not a canonical user-mode address.")
        if max_bytes < 8 or max_bytes > 2 * 1024 * 1024 * 1024:
            raise ValueError("max_bytes must be between 8 bytes and 2 GiB")
        if not 1 <= max_hits <= 100000:
            raise ValueError("max_hits must be between 1 and 100000")
        if not 0x1000 <= chunk_size <= 1024 * 1024:
            raise ValueError("chunk_size must be between 4 KiB and 1 MiB")

        from .runtime_discovery import _MEMORY_BASIC_INFORMATION

        MEM_COMMIT = 0x1000
        MEM_PRIVATE = 0x20000
        PAGE_NOACCESS = 0x01
        PAGE_GUARD = 0x100
        readable = {0x02, 0x04, 0x08, 0x20, 0x40, 0x80}
        pattern = struct.pack("<Q", pointer)
        cursor = 0x10000
        address_limit = 0x00007FFFFFFFFFFF
        total = regions = failures = 0
        hits: list[int] = []
        truncated = False
        handle = self.metadata._handle
        kernel32 = self.metadata._kernel32

        while cursor < address_limit and total < max_bytes and len(hits) < max_hits:
            mbi = _MEMORY_BASIC_INFORMATION()
            queried = kernel32.VirtualQueryEx(
                handle, ctypes.c_void_p(cursor),
                ctypes.byref(mbi), ctypes.sizeof(mbi),
            )
            if not queried:
                break
            base = int(mbi.BaseAddress or 0)
            size = int(mbi.RegionSize or 0)
            end = base + size
            if not size or end <= cursor:
                cursor += 0x10000
                continue
            protect = int(mbi.Protect)
            base_protect = protect & 0xFF
            can_read = (protect & PAGE_GUARD) == 0 and base_protect != PAGE_NOACCESS and base_protect in readable
            if int(mbi.State) == MEM_COMMIT and int(mbi.Type) == MEM_PRIVATE and can_read:
                regions += 1
                pos = max(cursor, base)
                carry = b""
                while pos < end and total < max_bytes and len(hits) < max_hits:
                    amount = min(chunk_size, end - pos, max_bytes - total)
                    if amount < 8:
                        break
                    try:
                        chunk = self.read_address(pos, amount)
                        failures_here = False
                    except RuntimeDiscoveryError:
                        failures += 1
                        failures_here = True
                        chunk = b""
                    total += amount
                    if not failures_here:
                        scan = carry + chunk
                        scan_base = pos - len(carry)
                        at = 0
                        while True:
                            found = scan.find(pattern, at)
                            if found < 0:
                                break
                            address = scan_base + found
                            if address >= 0x10000 and address % 8 == 0:
                                hits.append(address)
                                if len(hits) >= max_hits:
                                    break
                            at = found + 8
                        carry = scan[-7:]
                    else:
                        carry = b""
                    pos += amount
                if total >= max_bytes or len(hits) >= max_hits:
                    truncated = pos < end or cursor < address_limit
                    break
            cursor = end

        return PointerScanResult(pointer, tuple(hits), total, regions, failures, truncated)

    def close(self) -> None:
        if self._closed:
            return
        try:
            self.channel.detach_game()
        except RuntimeChannelError:
            pass
        self.metadata.close()
        if self.owns_channel:
            self.channel.close()
        self._closed = True

    def __enter__(self) -> "DriverBackedRuntimeSession":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()


class AimsGameRuntime:
    """Orchestrates process discovery, driver attach, and dump-driven IL2CPP probes."""

    def __init__(self, typeinfo_dump: Path, symbol_map: Path):
        self.typeinfo_dump = Path(typeinfo_dump)
        self.symbol_map = Path(symbol_map)

    @staticmethod
    def discover() -> list[RuntimeCandidate]:
        from .live_introspection import discover_gameassembly_processes
        return [RuntimeCandidate(process, module)
                for process, module in discover_gameassembly_processes()]

    def attach(
        self,
        candidate: RuntimeCandidate,
        *,
        channel: SharedMemoryRuntimeChannel | None = None,
    ) -> tuple[DriverBackedRuntimeSession, LiveGameAssemblyInspector]:
        owns_channel = channel is None
        selected_channel = channel or SharedMemoryRuntimeChannel()
        session: DriverBackedRuntimeSession | None = None
        try:
            selected_channel.ping()
            session = DriverBackedRuntimeSession(
                candidate.process, candidate.module, selected_channel,
                owns_channel=owns_channel,
            )
            inspector = LiveGameAssemblyInspector(session, self.typeinfo_dump, self.symbol_map)
            if inspector.game_module.base != candidate.module.base:
                raise RuntimeDiscoveryError("GameAssembly image changed during driver-backed attach.")
            return session, inspector
        except Exception:
            # If the kernel accepted ATTACH_GAME but later PE/dump validation
            # fails, always release the target reference, including when the
            # channel is owned by the caller/UI.
            if session is not None:
                session.close()
            elif owns_channel:
                selected_channel.close()
            raise

    def resolve_root_chain(
        self,
        inspector: LiveGameAssemblyInspector,
        session: DriverBackedRuntimeSession,
        *,
        max_scan_bytes: int = 128 * 1024 * 1024,
    ) -> RootChainReport:
        """Resolve AIMS-specific root links by correlating dump getters with live classes.

        This does not import RRTool RVAs/field offsets. It scans only after a
        TypeInfo slot's live Il2CppClass name has been verified.
        """
        probes = tuple(inspector.probe_core_anchors())
        by_name = {row.symbol: row for row in probes}
        scans: list[PointerScanResult] = []

        battle_model_sym = "Game.Battle.BattleModel_TypeInfo"
        character_sym = "Models.Models.BattleCharacter.BattleCharacterModel_TypeInfo"
        battle_model_probe = by_name.get(battle_model_sym)
        character_probe = by_name.get(character_sym)

        battle_models: tuple[int, ...] = ()
        battle_entities_links: tuple[PointerFieldMatch, ...] = ()
        world_entities_links: tuple[PointerFieldMatch, ...] = ()
        battle_character_collection_links: tuple[PointerFieldMatch, ...] = ()
        character_collection_views: tuple[CharacterArrayView, ...] = ()
        active_battle_characters: tuple[int, ...] = ()
        camera_links: tuple[PointerFieldMatch, ...] = ()
        character_instances: tuple[int, ...] = ()
        skeleton_links: tuple[PointerFieldMatch, ...] = ()
        skeleton_animation_links: tuple[PointerFieldMatch, ...] = ()
        animator_links: tuple[PointerFieldMatch, ...] = ()

        if battle_model_probe and battle_model_probe.class_name_verified and battle_model_probe.class_pointer:
            scan = session.scan_pointer_instances(
                battle_model_probe.class_pointer, max_bytes=max_scan_bytes, max_hits=1500
            )
            scans.append(scan)
            battle_models = scan.instances
            battle_entities_links = tuple(inspector.corroborate_pointer_field(
                battle_models, "BattleModel.get_BattleEntitiesModel",
                "Game.Battle.BattleEntitiesModel_TypeInfo", max_objects=256,
            ))
            camera_links = tuple(inspector.corroborate_pointer_field(
                battle_models, "BattleModel.get_BattleCameraModel",
                "Game.Battle.Entities.Player.Camera.BattleCameraModel_TypeInfo", max_objects=256,
            ))

            entity_objects = tuple(dict.fromkeys(
                ptr for link in battle_entities_links for ptr in link.sample_targets
            ))
            if entity_objects:
                world_entities_links = tuple(inspector.corroborate_pointer_field(
                    entity_objects, "BattleEntitiesModel.get_WorldEntitiesModel",
                    "Models.Models.WorldEntities.WorldEntitiesModel_TypeInfo", max_objects=256,
                ))
                world_objects = tuple(dict.fromkeys(
                    ptr for link in world_entities_links for ptr in link.sample_targets
                ))
                if world_objects:
                    collection_symbols = (
                        "Framework.Core.Collections.ReadOnly.Dictionary_int__BattleCharacterModel__TypeInfo",
                        "System.Collections.Generic.Dictionary_int__BattleCharacterModel__TypeInfo",
                        "System.Collections.Generic.List_BattleCharacterModel__TypeInfo",
                        "Models.Models.BattleCharacter.BattleCharacterModel[]_TypeInfo",
                    )
                    collection_matches: list[PointerFieldMatch] = []
                    for collection_symbol in collection_symbols:
                        collection_matches.extend(inspector.corroborate_pointer_field(
                            world_objects, "WorldEntitiesModel.get_BattleCharacters",
                            collection_symbol, max_objects=256,
                        ))
                    battle_character_collection_links = tuple(sorted(
                        collection_matches, key=lambda item: (-item.support_count, item.displacement, item.target_type_symbol)
                    ))

        if character_probe and character_probe.class_name_verified and character_probe.class_pointer:
            scan = session.scan_pointer_instances(
                character_probe.class_pointer, max_bytes=max_scan_bytes, max_hits=5000
            )
            scans.append(scan)
            character_instances = scan.instances
            skeleton_links = tuple(inspector.corroborate_pointer_field(
                character_instances, "BattleCharacterModel.get_SkeletonModel",
                "Models.Models.Skeleton.SkeletonModel_TypeInfo", max_objects=512,
            ))
            skeleton_animation_links = tuple(inspector.corroborate_pointer_field(
                character_instances, "BattleCharacterModel.get_SkeletonAnimationModel",
                "Models.Models.SkeletonAnimation.SkeletonAnimationModel_TypeInfo", max_objects=512,
            ))
            animator_links = tuple(inspector.corroborate_pointer_field(
                character_instances, "BattleCharacterModel.get_Animator",
                "UnityEngine.Animator_TypeInfo", max_objects=512,
            ))

        # Resolve the roster only when the dump's array TypeInfo slot has been
        # independently verified. The collection's backing-array member offset
        # is discovered by scanning candidate references in the live instance.
        array_probe = by_name.get("Models.Models.BattleCharacter.BattleCharacterModel[]_TypeInfo")
        dictionary_views: list[DictionaryEntryView] = []
        if character_instances and battle_character_collection_links:
            collection_instances = tuple(dict.fromkeys(
                ptr for link in battle_character_collection_links for ptr in link.sample_targets
            ))
            if array_probe and array_probe.class_name_verified and array_probe.class_pointer:
                character_collection_views = tuple(discover_character_arrays(
                    collection_instances,
                    expected_array_class=array_probe.class_pointer,
                    known_character_instances=character_instances,
                    read_memory=session.read_address,
                ))
            # The game dump exposes both generic and read-only Dictionary<int,
            # BattleCharacterModel> TypeInfos. Its entry-array pointer/stride/value
            # slot are discovered from live contents, not copied from RRTool.
            for link in battle_character_collection_links:
                if "Dictionary" not in link.target_type_symbol:
                    continue
                for dictionary_obj in link.sample_targets:
                    dictionary_views.extend(discover_dictionary_entries(
                        dictionary_obj,
                        known_character_instances=character_instances,
                        read_memory=session.read_address,
                    ))
            active_battle_characters = tuple(dict.fromkeys(
                [ptr for view in character_collection_views for ptr in view.members]
                + [ptr for view in dictionary_views for ptr in view.members]
            ))

        return RootChainReport(
            probes, battle_models, battle_entities_links, world_entities_links,
            battle_character_collection_links, character_collection_views,
            active_battle_characters, camera_links, character_instances, skeleton_links,
            skeleton_animation_links, animator_links, tuple(scans), tuple(dictionary_views),
        )
