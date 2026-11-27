# AIMS ORBIT native Windows components

- `AIMSOrbitLoader`: existing native GUI bootstrapper for the Python application.
- `AIMSOrbitDriverHost`: new native SCM controller for `AimsOrbitMonitor.sys`.

Build both from the repository root:

```powershell
cmake -S native -B native/build -A x64
cmake --build native/build --config Release
```

The driver itself is a separate WDK WDM project in `driver/AimsOrbitMonitor.vcxproj`.

The driver host supports `install <sys>`, `start`, `stop`, `status` and `remove`. It uses normal Windows driver services and does not manually map a kernel PE image.
