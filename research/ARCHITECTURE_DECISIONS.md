# AIMS ORBIT architecture decisions — 0.2

1. **Source of offsets:** only the current AIMS `AllDumpedRVA.txt` and `TYPEINFO_DUMP.txt` files. RRTool offsets and rig palette indices are excluded.
2. **Native loader:** new C++ Win32 bootstrapper; no RRTool loader/mapper technique.
3. **Isolation:** private Hyper-V VM is an optional lab boundary; Windows Job Object constrains the local core process. Neither provides absolute secrecy from the host administrator.
4. **No privilege contest:** AIMS will not seek to run “above” EAC. It will run as a normal, signed and observable component and use vendor-supported integration points when EAC is introduced.
5. **Data layers:** dump metadata, verified build metadata, runtime telemetry and derived geometry remain distinct. An RVA is not a field offset; a TypeInfo dump address is not assumed to be a live pointer.
6. **Rig mapping:** define an AIMS-specific named rig schema from the game's own assets/build data. Do not reuse the other tool's numerical palette.
7. **Aim math:** make geometry and smoothing deterministic and testable against offline snapshots before connecting it to game input. Keep user-facing accessibility/aim-assist settings separate from target acquisition and output adapters.
