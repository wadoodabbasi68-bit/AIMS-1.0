# Build AIMS ORBIT driver online with GitHub Actions

This workflow compiles the x64 WDM driver on a hosted Windows runner and then **separately test-signs** the resulting `.sys` using a temporary CI code-signing certificate.

## What was corrected

- `SignMode=Off` is now a real MSBuild project property, placed in a `PropertyGroup` after the C++ targets import. It is also passed explicitly as `/p:SignMode=Off` in both the GitHub workflow and the local PowerShell build script. This prevents the WDK's implicit signing task from running during compilation.
- `FileDigestAlgorithm` is explicitly set to `sha256` in the driver's `DriverSign` settings.
- The workflow then calls `signtool sign /fd SHA256` explicitly. It exports the public `.cer` certificate and verifies the embedded signature with the kernel policy before uploading artifacts.

## GitHub procedure

1. Upload the **contents of this project directory** to the repository root. The repository root must directly contain `.github`, `driver`, `packages.config`, `Directory.Build.props`, and `build_game_runtime.ps1`.
2. Push the changes to `main`, or open **Actions → Build AIMS ORBIT Game Runtime Driver → Run workflow**.
3. Wait for both **Compile** and **Test-sign** steps to pass.
4. Download the artifact named `AIMS-ORBIT-GameRuntime-x64-Release`.

The artifact contains:

- `AimsOrbitGameRuntime.sys` — test-signed x64 driver.
- `AimsOrbitGameRuntime-TestSigning.cer` — public certificate matching this exact build.
- `BUILD-AND-SIGN-REPORT.txt` — compile/sign/verification result and driver SHA-256.
- `AimsOrbitGameRuntime.pdb` — included if emitted by the build.

## Important signing distinction

The CI certificate is generated fresh for each workflow run. It is a **development/test certificate**, not a Microsoft production signature. The matching `.cer` is public and does not contain the private signing key. Import the certificate on the dedicated test machine before attempting to load that build. Because the certificate is regenerated on each run, import the `.cer` from the same artifact as the `.sys` you are testing.

For a disposable test VM, open an Administrator PowerShell in the extracted artifact folder and run:

```powershell
Import-Certificate -FilePath .\AimsOrbitGameRuntime-TestSigning.cer -CertStoreLocation Cert:\LocalMachine\Root
Import-Certificate -FilePath .\AimsOrbitGameRuntime-TestSigning.cer -CertStoreLocation Cert:\LocalMachine\TrustedPublisher
bcdedit /set testsigning on
Restart-Computer
```

Windows test-signing mode may be blocked while Secure Boot is enabled. Use a disposable test VM configured for driver testing; do not weaken Secure Boot or other protections on your everyday machine just to test this driver. After reboot, confirm the Windows desktop displays **Test Mode** before proceeding.

This workflow validates compilation and the signature. It does **not** load the driver, connect to `robrun.exe`, or prove live game compatibility. Those require separate testing on the matching game build.
