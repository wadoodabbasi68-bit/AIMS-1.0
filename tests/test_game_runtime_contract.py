import ctypes
import json
import unittest
from pathlib import Path

from aims_orbit_next.shared_runtime_channel import (
    _ReadRange, _ReadResult, _Request, _Response, _SharedChannel, _RegisterChannel,
    IOCTL_REGISTER_CHANNEL, IOCTL_UNREGISTER_CHANNEL, CHANNEL_VERSION, MAX_READS,
)

ROOT = Path(__file__).resolve().parents[1]
DRIVER = (ROOT / "driver/runtime/AimsOrbitGameRuntime.c").read_text(encoding="utf-8")
HEADER = (ROOT / "driver/runtime/include/AimsOrbitRuntimeProtocol.h").read_text(encoding="utf-8")
RUNTIME = (ROOT / "src/aims_orbit_next/game_runtime.py").read_text(encoding="utf-8")
SYMBOLS = json.loads((ROOT / "research/aim_runtime_symbols.json").read_text(encoding="utf-8"))


class GameRuntimeContractTests(unittest.TestCase):
    def test_shared_channel_abi_is_x64_stable(self):
        self.assertEqual(CHANNEL_VERSION, 2)
        self.assertEqual(MAX_READS, 128)
        self.assertEqual(ctypes.sizeof(_RegisterChannel), 32)
        self.assertEqual(ctypes.sizeof(_ReadRange), 16)
        self.assertEqual(ctypes.sizeof(_ReadResult), 8)
        self.assertEqual(ctypes.sizeof(_Request), 2096)
        self.assertEqual(ctypes.sizeof(_Response), 66616)
        self.assertEqual(ctypes.sizeof(_SharedChannel), 68720)
        self.assertEqual(IOCTL_REGISTER_CHANNEL, 0x8338A400)
        self.assertEqual(IOCTL_UNREGISTER_CHANNEL, 0x8338A404)

    def test_wdk_header_uses_kernel_types_and_current_v2_layout(self):
        self.assertNotIn("#include <stdint.h>", HEADER)
        self.assertNotIn("_Static_assert", HEADER)
        self.assertIn("typedef ULONGLONG  AIMS_UINT64", HEADER)
        self.assertIn("#define AIMS_RUNTIME_KERNEL_TYPES 1", DRIVER)
        self.assertIn("C_ASSERT(sizeof(AIMS_RUNTIME_REQUEST) == 2096)", DRIVER)
        self.assertIn("C_ASSERT(sizeof(AIMS_RUNTIME_RESPONSE) == 66616)", DRIVER)
        self.assertIn("C_ASSERT(sizeof(AIMS_RUNTIME_SHARED_CHANNEL) == 68720)", DRIVER)

    def test_kernel_header_declares_shared_channel_pointer_alias_used_by_driver(self):
        self.assertRegex(
            HEADER,
            r"}\s*AIMS_RUNTIME_SHARED_CHANNEL\s*,\s*\*PAIMS_RUNTIME_SHARED_CHANNEL\s*;",
        )
        self.assertIn("PAIMS_RUNTIME_SHARED_CHANNEL Shared;", DRIVER)

    def test_driver_discovers_gameassembly_from_image_load_callback(self):
        self.assertIn("PsSetLoadImageNotifyRoutine(AimsImageNotify)", DRIVER)
        self.assertIn("AimsIsGameAssemblyName(FullImageName)", DRIVER)
        self.assertIn("ImageInfo->ImageBase", DRIVER)
        self.assertIn("ImageInfo->ImageSize", DRIVER)
        self.assertIn("PsSetCreateProcessNotifyRoutineEx(AimsProcessNotify, FALSE)", DRIVER)

    def test_file_context_uses_remove_lock_for_inflight_ioctl_lifetime(self):
        self.assertIn("IO_REMOVE_LOCK RemoveLock", DRIVER)
        self.assertIn("IoInitializeRemoveLock(&context->RemoveLock", DRIVER)
        self.assertIn("IoAcquireRemoveLock(&context->RemoveLock, Irp)", DRIVER)
        self.assertIn("IoReleaseRemoveLock(&context->RemoveLock, Irp)", DRIVER)
        self.assertIn("IoReleaseRemoveLockAndWait(&context->RemoveLock, Irp)", DRIVER)
        cleanup = DRIVER[DRIVER.index("if (stack->MajorFunction == IRP_MJ_CLEANUP"):DRIVER.index("static NTSTATUS AimsDeviceControl")]
        self.assertLess(cleanup.index("IoAcquireRemoveLock(&context->RemoveLock, Irp)"),
                        cleanup.index("IoReleaseRemoveLockAndWait(&context->RemoveLock, Irp)"))

    def test_channel_resource_lifecycle_is_serialized_with_fast_mutex(self):
        self.assertIn("FAST_MUTEX ChannelMutex", DRIVER)
        self.assertIn("ExInitializeFastMutex(&context->ChannelMutex)", DRIVER)
        dispatch = DRIVER[DRIVER.index("static NTSTATUS AimsDeviceControl"):DRIVER.index("static NTSTATUS AimsUnsupported")]
        cleanup = DRIVER[DRIVER.index("static NTSTATUS AimsCreateClose"):DRIVER.index("static NTSTATUS AimsDeviceControl")]
        self.assertIn("ExAcquireFastMutex(&context->ChannelMutex)", dispatch)
        self.assertIn("ExReleaseFastMutex(&context->ChannelMutex)", dispatch)
        self.assertIn("ExAcquireFastMutex(&context->ChannelMutex)", cleanup)
        self.assertIn("ExReleaseFastMutex(&context->ChannelMutex)", cleanup)

    def test_driver_only_tracks_gameassembly_loaded_by_robrun(self):
        self.assertIn('L"robrun.exe"', DRIVER)
        self.assertIn('AimsIsRobRunName(CreateInfo->ImageFileName)', DRIVER)
        self.assertIn('AimsIsRobRunProcess(process)', DRIVER)
        self.assertIn('g_RobRunProcess == Process', DRIVER)
        self.assertIn('if (oldRobRun != NULL) ObDereferenceObject(oldRobRun)', DRIVER)

    def test_attach_validates_process_identity_and_module_tuple(self):
        self.assertIn("PsGetProcessCreateTimeQuadPart(Process)", DRIVER)
        self.assertIn("PsLookupProcessByProcessId", DRIVER)
        self.assertIn("lookup != candidate", DRIVER)
        self.assertIn("base != Request->ModuleBase", DRIVER)
        self.assertIn("size != Request->ModuleSize", DRIVER)
        self.assertIn("AimsClearProcessReferences(Process)", DRIVER)

    def test_data_plane_uses_mdl_shared_buffer_and_events(self):
        for token in (
            "MmProbeAndLockPages", "MmGetSystemAddressForMdlSafe",
            "PsCreateSystemThread", "KeWaitForMultipleObjects",
            "KeSetEvent(Context->ResponseEvent", "AIMS_RUNTIME_CMD_READ_BATCH",
        ):
            self.assertIn(token, DRIVER)
        self.assertIn("IOCTL_AIMS_RUNTIME_REGISTER_CHANNEL", HEADER)
        self.assertIn("IOCTL_AIMS_RUNTIME_UNREGISTER_CHANNEL", HEADER)
        self.assertNotIn("IOCTL_AIMS_RUNTIME_READ", HEADER)

    def test_read_path_is_bounded_and_read_only(self):
        self.assertIn("AIMS_RUNTIME_MAX_READS", DRIVER)
        self.assertIn("AIMS_RUNTIME_MAX_READ_BYTES", DRIVER)
        self.assertIn("AIMS_RUNTIME_MAX_BATCH_BYTES", DRIVER)
        self.assertIn("MmCopyMemory", DRIVER)
        self.assertNotIn("MmCopyVirtualMemory", DRIVER)
        self.assertNotIn("ZwWriteVirtualMemory", DRIVER)

    def test_unload_stops_worker_and_releases_active_channel(self):
        unload = DRIVER[DRIVER.index("static VOID AimsDriverUnload"):DRIVER.index("NTSTATUS DriverEntry")]
        self.assertIn("AimsFreeChannel(activeContext)", unload)
        self.assertIn("ExFreePoolWithTag(activeContext", unload)
        self.assertIn("PsRemoveLoadImageNotifyRoutine", unload)

    def test_aims_root_symbols_are_from_current_dump(self):
        methods = {item["symbol"]: item["value"] for item in SYMBOLS["method_rvas"]}
        self.assertEqual(methods["BattleModel.get_BattleEntitiesModel"], "0x7AAF90")
        self.assertEqual(methods["BattleModel.get_BattleCameraModel"], "0x93B120")
        self.assertEqual(methods["BattleEntitiesModel.get_WorldEntitiesModel"], "0x8E1B30")
        self.assertEqual(methods["WorldEntitiesModel.get_BattleCharacters"], "0x93B510")
        self.assertEqual(methods["BattleCharacterModel.get_SkeletonModel"], "0x926CA0")
        anchors = {item["symbol"]: item["value"] for item in SYMBOLS["typeinfo_anchors"]}
        self.assertEqual(anchors["Framework.Core.Collections.ReadOnly.Dictionary_int__BattleCharacterModel__TypeInfo"], "0x0000000188187538")
        self.assertEqual(anchors["System.Collections.Generic.Dictionary_int__BattleCharacterModel__TypeInfo"], "0x00000001881B9828")
        self.assertEqual(anchors["System.Collections.Generic.List_BattleCharacterModel__TypeInfo"], "0x0000000188186EE0")
        self.assertEqual(anchors["Models.Models.BattleCharacter.BattleCharacterModel[]_TypeInfo"], "0x00000001881A2128")

    def test_runtime_uses_verified_roots_before_field_correlation(self):
        self.assertIn("battle_model_probe.class_name_verified and battle_model_probe.class_pointer", RUNTIME)
        self.assertIn("corroborate_pointer_field", RUNTIME)
        self.assertIn("BattleModel.get_BattleEntitiesModel", RUNTIME)
        self.assertIn("BattleCharacterModel.get_SkeletonModel", RUNTIME)
        self.assertIn("WorldEntitiesModel.get_BattleCharacters", RUNTIME)
        self.assertIn("battle_character_collection_links", RUNTIME)
        self.assertIn("discover_character_arrays", RUNTIME)
        self.assertIn("active_battle_characters", RUNTIME)


    def test_driver_snapshots_writable_user_request_before_processing(self):
        source = (ROOT / "driver" / "runtime" / "AimsOrbitGameRuntime.c").read_text(encoding="utf-8")
        request_handler = source[source.index("static VOID AimsProcessSharedRequest"):source.index("static VOID AimsRuntimeWorker")]
        batch_reader = source[source.index("static NTSTATUS AimsReadBatch"):source.index("static VOID AimsProcessSharedRequest")]
        self.assertIn("RtlCopyMemory(&requestSnapshot, &shared->Request, sizeof(requestSnapshot))", request_handler)
        self.assertIn("AimsAttachGame(&requestSnapshot)", request_handler)
        self.assertIn("AimsReadBatch(&requestSnapshot, shared)", request_handler)
        self.assertIn("Request->Ranges[index]", batch_reader)
        self.assertNotIn("Shared->Request.Ranges", batch_reader)

    def test_gameassembly_candidate_is_rechecked_against_current_robrun_under_lock(self):
        source = (ROOT / "driver" / "runtime" / "AimsOrbitGameRuntime.c").read_text(encoding="utf-8")
        candidate = source[source.index("static VOID AimsSetGameAssemblyCandidate"):source.index("static VOID AimsClearProcessReferences")]
        self.assertIn("if (g_RobRunProcess != Process)", candidate)
        self.assertLess(candidate.index("KeAcquireSpinLock(&g_GameLock"), candidate.index("if (g_RobRunProcess != Process)"))
        self.assertIn("ObDereferenceObject(Process)", candidate)


    def test_new_robrun_process_invalidates_previous_candidate_and_target(self):
        callback = DRIVER[DRIVER.index("static VOID AimsProcessNotify"):DRIVER.index("static VOID AimsImageNotify")]
        self.assertIn("oldCandidate = g_GameAssemblyProcess", callback)
        self.assertIn("oldTarget = g_TargetProcess", callback)
        self.assertIn("g_GameAssemblyProcess = NULL", callback)
        self.assertIn("g_TargetProcess = NULL", callback)
        self.assertIn("g_GameAssemblyBase = 0", callback)
        self.assertIn("g_TargetModuleBase = 0", callback)
        self.assertIn("ObDereferenceObject(oldCandidate)", callback)
        self.assertIn("ObDereferenceObject(oldTarget)", callback)


if __name__ == "__main__":
    unittest.main()
