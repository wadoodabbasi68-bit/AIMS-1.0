"""Dump-guided IL2CPP BattleCharacterModel collection discovery.

The resolver does not hard-code a WorldEntitiesModel/List<T> member offset. It
locates candidate references by inspecting a validated live collection object,
then accepts an array only when its first qword matches the independently
verified BattleCharacterModel[] Il2CppClass pointer. Array payload entries are
filtered against independently discovered BattleCharacterModel instances.

The IL2CPP SZ-array header is the only structural ABI assumption here:
Il2CppObject (16 bytes), bounds pointer (8), max_length (8), vector (8-byte
reference elements). This is not a game-specific RVA or member offset.
"""
from __future__ import annotations

import struct
from dataclasses import dataclass
from typing import Callable, Iterable


CANONICAL_MIN = 0x10000
CANONICAL_MAX = 0x00007FFFFFFFFFFF
IL2CPP_ARRAY_VECTOR_OFFSET = 0x20
IL2CPP_ARRAY_LENGTH_OFFSET = 0x18
DEFAULT_MAX_CHARACTERS = 4096
DEFAULT_OBJECT_SCAN_BYTES = 0x300


class CollectionIntrospectionError(RuntimeError):
    pass


@dataclass(frozen=True)
class CharacterArrayView:
    array_address: int
    count: int
    members: tuple[int, ...]
    source_collection: int | None
    source_field_offset: int | None
    direct_array: bool

    @property
    def matched_count(self) -> int:
        return len(self.members)


def _is_user_pointer(value: int) -> bool:
    return CANONICAL_MIN <= value <= CANONICAL_MAX and value % 8 == 0


def parse_character_array(
    array_address: int,
    *,
    expected_array_class: int,
    known_character_instances: Iterable[int],
    read_memory: Callable[[int, int], bytes],
    max_characters: int = DEFAULT_MAX_CHARACTERS,
) -> CharacterArrayView | None:
    """Validate and decode an IL2CPP BattleCharacterModel[] instance."""
    if not _is_user_pointer(array_address) or not _is_user_pointer(expected_array_class):
        return None
    try:
        header = read_memory(array_address, IL2CPP_ARRAY_VECTOR_OFFSET)
    except Exception:
        return None
    if len(header) != IL2CPP_ARRAY_VECTOR_OFFSET:
        return None
    class_pointer = struct.unpack_from("<Q", header, 0)[0]
    if class_pointer != expected_array_class:
        return None
    bounds_pointer = struct.unpack_from("<Q", header, 0x10)[0]
    if bounds_pointer and not _is_user_pointer(bounds_pointer):
        return None
    count = struct.unpack_from("<Q", header, IL2CPP_ARRAY_LENGTH_OFFSET)[0]
    if count > max_characters:
        return None
    if count == 0:
        return CharacterArrayView(array_address, 0, (), None, None, True)
    try:
        payload = read_memory(array_address + IL2CPP_ARRAY_VECTOR_OFFSET, count * 8)
    except Exception:
        return None
    if len(payload) != count * 8:
        return None

    known = set(known_character_instances)
    members: list[int] = []
    for (candidate,) in struct.iter_unpack("<Q", payload):
        if candidate == 0:
            continue
        if _is_user_pointer(candidate) and candidate in known:
            members.append(candidate)
    # A valid array object can still be an unrelated/empty collection. Require
    # at least one independently validated character instance for non-empty data.
    if count and not members:
        return None
    return CharacterArrayView(array_address, int(count), tuple(dict.fromkeys(members)), None, None, True)


def discover_character_arrays(
    collection_instances: Iterable[int],
    *,
    expected_array_class: int,
    known_character_instances: Iterable[int],
    read_memory: Callable[[int, int], bytes],
    object_scan_bytes: int = DEFAULT_OBJECT_SCAN_BYTES,
    max_characters: int = DEFAULT_MAX_CHARACTERS,
) -> list[CharacterArrayView]:
    """Find validated T[] arrays directly or through a List<T> backing field.

    Every aligned object reference is treated only as a candidate. The referenced
    object's header must match the verified array class and its entries must
    match known BattleCharacterModel instances.
    """
    known = tuple(known_character_instances)
    results: dict[int, CharacterArrayView] = {}
    for collection in dict.fromkeys(collection_instances):
        direct = parse_character_array(
            collection,
            expected_array_class=expected_array_class,
            known_character_instances=known,
            read_memory=read_memory,
            max_characters=max_characters,
        )
        if direct is not None:
            results[direct.array_address] = CharacterArrayView(
                direct.array_address, direct.count, direct.members,
                collection, 0, True,
            )
            continue
        if not _is_user_pointer(collection):
            continue
        try:
            body = read_memory(collection, object_scan_bytes)
        except Exception:
            continue
        for offset in range(0x10, len(body) - 7, 8):
            candidate = struct.unpack_from("<Q", body, offset)[0]
            if not _is_user_pointer(candidate):
                continue
            view = parse_character_array(
                candidate,
                expected_array_class=expected_array_class,
                known_character_instances=known,
                read_memory=read_memory,
                max_characters=max_characters,
            )
            if view is None:
                continue
            results.setdefault(candidate, CharacterArrayView(
                view.array_address, view.count, view.members,
                collection, offset, False,
            ))
    return sorted(results.values(), key=lambda row: (-row.matched_count, row.array_address))
