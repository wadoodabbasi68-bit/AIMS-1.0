"""Runtime-validated IL2CPP ``Dictionary<int, BattleCharacterModel>`` reader.

No game-specific Dictionary member offset is baked in. The live dictionary
object is scanned for an entry-array reference; array capacity, entry stride,
value slot, live object identity and entry occupancy are cross-checked against
BattleCharacterModel instances independently validated by their Il2CppClass.
"""
from __future__ import annotations

import struct
from dataclasses import dataclass
from typing import Callable, Iterable

CANONICAL_MIN = 0x10000
CANONICAL_MAX = 0x00007FFFFFFFFFFF
ARRAY_DATA_OFFSET = 0x20
ARRAY_LENGTH_OFFSET = 0x18
DEFAULT_SCAN_BYTES = 0x180
DEFAULT_MAX_CAPACITY = 8192


@dataclass(frozen=True)
class DictionaryEntryView:
    dictionary_address: int
    entries_array: int
    capacity: int
    active_count: int
    members: tuple[int, ...]
    source_field_offset: int
    entry_stride: int
    value_offset: int
    support_ratio: float
    entries_array_class: int = 0


def _ptr(value: int) -> bool:
    return CANONICAL_MIN <= value <= CANONICAL_MAX and (value & 7) == 0


def _array_header(address: int, read: Callable[[int, int], bytes], max_capacity: int):
    if not _ptr(address):
        return None
    try:
        raw = read(address, ARRAY_DATA_OFFSET)
    except Exception:
        return None
    if len(raw) != ARRAY_DATA_OFFSET:
        return None
    klass, bounds, capacity = struct.unpack_from("<QQQ", raw, 0)
    if not _ptr(klass) or (bounds and not _ptr(bounds)):
        return None
    if capacity < 1 or capacity > max_capacity:
        return None
    return int(klass), int(capacity)


def discover_dictionary_entries(
    dictionary_address: int,
    *,
    known_character_instances: Iterable[int],
    read_memory: Callable[[int, int], bytes],
    object_scan_bytes: int = DEFAULT_SCAN_BYTES,
    max_capacity: int = DEFAULT_MAX_CAPACITY,
    minimum_support: int = 2,
) -> list[DictionaryEntryView]:
    """Find one or more entry arrays whose live values match known character objects.

    This deliberately does not assume a fixed Dictionary layout. It checks
    plausible IL2CPP generic entry layouts and only emits values present in the
    independently validated character-instance set.
    """
    if not _ptr(dictionary_address):
        return []
    known = {int(x) for x in known_character_instances if _ptr(int(x))}
    if not known:
        return []
    try:
        body = read_memory(dictionary_address, object_scan_bytes)
    except Exception:
        return []
    if len(body) != object_scan_bytes:
        return []

    found: dict[tuple[int, int, int], DictionaryEntryView] = {}
    # A managed object begins with two pointer-sized header fields. Any aligned
    # pointer after that is only a candidate until its array and entries validate.
    for field_offset in range(0x10, len(body) - 7, 8):
        array_ptr = struct.unpack_from("<Q", body, field_offset)[0]
        header = _array_header(array_ptr, read_memory, max_capacity)
        if header is None:
            continue
        _array_class, capacity = header
        # The array can hold 0x18..0x30 byte entries. Bound reads even when the
        # capacity is stale or corrupt; failed candidate parses are discarded.
        for stride in (0x18, 0x20, 0x28, 0x30):
            payload_size = capacity * stride
            if payload_size > 512 * 1024:
                continue
            try:
                payload = read_memory(array_ptr + ARRAY_DATA_OFFSET, payload_size)
            except Exception:
                continue
            if len(payload) != payload_size:
                continue
            for value_offset in (8, 0x10, 0x18, 0x20):
                if value_offset + 8 > stride:
                    continue
                members: list[int] = []
                for index in range(capacity):
                    base = index * stride
                    hash_code = struct.unpack_from("<i", payload, base)[0]
                    # Dictionary entries mark unused slots with a negative hash.
                    if hash_code < 0:
                        continue
                    value = struct.unpack_from("<Q", payload, base + value_offset)[0]
                    if value in known:
                        members.append(value)
                unique = tuple(dict.fromkeys(members))
                if len(unique) < min(minimum_support, len(known)):
                    continue
                ratio = len(unique) / max(1, len(known))
                key = (int(array_ptr), stride, value_offset)
                found[key] = DictionaryEntryView(
                    dictionary_address=dictionary_address,
                    entries_array=int(array_ptr),
                    capacity=capacity,
                    active_count=len(unique),
                    members=unique,
                    source_field_offset=field_offset,
                    entry_stride=stride,
                    value_offset=value_offset,
                    support_ratio=min(1.0, ratio),
                    entries_array_class=int(_array_class),
                )
    return sorted(
        found.values(),
        key=lambda row: (-row.active_count, -row.support_ratio, row.entry_stride, row.value_offset),
    )



def refresh_dictionary_entries(
    view: DictionaryEntryView,
    *,
    character_class: int,
    read_memory: Callable[[int, int], bytes],
    read_many: Callable[[Iterable[tuple[int, int]]], list[bytes | None]] | None = None,
    max_capacity: int = DEFAULT_MAX_CAPACITY,
) -> tuple[int, ...] | None:
    """Refresh members from the dictionary's current entries array.

    Returns ``None`` when the dictionary/array no longer validates, and a tuple
    (possibly empty) when it is a valid live dictionary. The current array pointer
    is reread through the previously discovered member displacement, so a resize
    or rehash does not leave the sampler using the old backing array.
    """
    if not _ptr(view.dictionary_address) or not _ptr(character_class):
        return None
    if view.source_field_offset < 0 or view.source_field_offset > 0x400:
        return None
    raw_ptr = None
    try:
        raw_ptr = read_memory(view.dictionary_address + view.source_field_offset, 8)
    except Exception:
        return None
    if raw_ptr is None or len(raw_ptr) != 8:
        return None
    array_ptr = struct.unpack("<Q", raw_ptr)[0]
    header = _array_header(array_ptr, read_memory, max_capacity)
    if header is None:
        return None
    array_class, capacity = header
    if view.entries_array_class and array_class != view.entries_array_class:
        return None
    if view.entry_stride not in (0x18, 0x20, 0x28, 0x30):
        return None
    if view.value_offset < 8 or view.value_offset + 8 > view.entry_stride:
        return None
    payload_size = capacity * view.entry_stride
    if payload_size > 512 * 1024:
        return None
    try:
        payload = read_memory(array_ptr + ARRAY_DATA_OFFSET, payload_size)
    except Exception:
        return None
    if len(payload) != payload_size:
        return None

    candidates: list[int] = []
    for index in range(capacity):
        base = index * view.entry_stride
        hash_code = struct.unpack_from("<i", payload, base)[0]
        if hash_code < 0:
            continue
        value = struct.unpack_from("<Q", payload, base + view.value_offset)[0]
        if _ptr(value):
            candidates.append(int(value))
    candidates = list(dict.fromkeys(candidates))
    if not candidates:
        return ()

    class_rows: list[bytes | None] = []
    if read_many is not None:
        try:
            class_rows = list(read_many([(value, 8) for value in candidates]))
        except Exception:
            class_rows = []
    if len(class_rows) != len(candidates):
        class_rows = []
        for value in candidates:
            try:
                raw = read_memory(value, 8)
            except Exception:
                raw = None
            class_rows.append(raw if raw is not None and len(raw) == 8 else None)
    members = []
    for value, klass in zip(candidates, class_rows):
        if klass is not None and len(klass) == 8 and struct.unpack("<Q", klass)[0] == character_class:
            members.append(value)
    return tuple(members)
