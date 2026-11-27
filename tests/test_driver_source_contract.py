import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DRIVER = (ROOT / "driver" / "AimsOrbitMonitor.c").read_text(encoding="utf-8")
HEADER = (ROOT / "driver" / "include" / "AimsOrbitIoctl.h").read_text(encoding="utf-8")
PROJECT = (ROOT / "driver" / "AimsOrbitMonitor.vcxproj").read_text(encoding="utf-8")


class DriverSourceContractTests(unittest.TestCase):
    def test_registers_and_removes_process_thread_image_callbacks(self):
        self.assertIn("PsSetCreateProcessNotifyRoutineEx(AimsProcessNotify, FALSE)", DRIVER)
        self.assertIn("PsSetCreateThreadNotifyRoutine(AimsThreadNotify)", DRIVER)
        self.assertIn("PsSetLoadImageNotifyRoutine(AimsImageNotify)", DRIVER)
        self.assertIn("PsSetCreateProcessNotifyRoutineEx(AimsProcessNotify, TRUE)", DRIVER)
        self.assertIn("PsRemoveCreateThreadNotifyRoutine(AimsThreadNotify)", DRIVER)
        self.assertIn("PsRemoveLoadImageNotifyRoutine(AimsImageNotify)", DRIVER)

    def test_object_callbacks_audit_and_filter_process_thread_handles(self):
        self.assertIn("ObRegisterCallbacks(&registration, &g_ObRegistrationHandle)", DRIVER)
        self.assertIn("ObUnRegisterCallbacks(g_ObRegistrationHandle)", DRIVER)
        self.assertIn("OB_OPERATION_HANDLE_CREATE | OB_OPERATION_HANDLE_DUPLICATE", DRIVER)
        self.assertIn("AIMS_POLICY_PROTECT_PROCESS_HANDLES", DRIVER)
        self.assertIn("AIMS_POLICY_PROTECT_THREAD_HANDLES", DRIVER)
        self.assertIn("AIMS_EVENT_FLAG_PROTECTION_APPLIED", DRIVER)

    def test_selected_process_is_pinned_and_creation_time_checked(self):
        self.assertIn("PEPROCESS g_TargetProcess = NULL", DRIVER)
        self.assertIn("PsLookupProcessByProcessId", DRIVER)
        self.assertIn("PsGetProcessCreateTimeQuadPart(nextProcess)", DRIVER)
        self.assertIn("ObDereferenceObject(oldProcess)", DRIVER)
        self.assertIn("g_TargetProcess == Process", DRIVER)

    def test_image_events_include_base_and_size(self):
        self.assertIn("event.ImageBase = (ULONGLONG)(ULONG_PTR)ImageInfo->ImageBase", DRIVER)
        self.assertIn("event.ImageSize = (ULONGLONG)ImageInfo->ImageSize", DRIVER)
        self.assertIn("unsigned long long ImageBase", HEADER)

    def test_copy_image_name_happens_before_queue_spin_lock(self):
        self.assertIn("AimsCopyImageName(event.ImageName, CreateInfo->ImageFileName)", DRIVER)
        self.assertIn("AimsCopyImageName(event.ImageName, FullImageName)", DRIVER)
        record = DRIVER[DRIVER.index("static VOID AimsRecordEvent"):DRIVER.index("static NTSTATUS AimsSetTargetPid")]
        self.assertIn("KeAcquireSpinLock", record)
        self.assertNotIn("AimsCopyImageName", record)

    def test_ring_buffer_is_bounded_and_counts_drops(self):
        self.assertIn("#define AIMS_EVENT_CAPACITY    512", DRIVER)
        self.assertIn("g_WriteSequence - g_ReadSequence >= AIMS_EVENT_CAPACITY", DRIVER)
        self.assertIn("InterlockedIncrement(&g_DroppedEvents)", DRIVER)

    def test_process_callback_integrity_flag_is_requested(self):
        self.assertIn("/INTEGRITYCHECK", PROJECT)

    def test_driver_handles_cleanup_irp(self):
        self.assertIn("MajorFunction[IRP_MJ_CLEANUP] = AimsCreateClose", DRIVER)

    def test_no_arbitrary_memory_transport_is_exposed(self):
        self.assertNotIn("MmCopyVirtualMemory", DRIVER)
        self.assertNotIn("ZwWriteVirtualMemory", DRIVER)
        self.assertNotIn("ZwReadVirtualMemory", DRIVER)


if __name__ == "__main__":
    unittest.main()
