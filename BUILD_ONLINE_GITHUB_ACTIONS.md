# Build AIMS ORBIT driver online (no local Visual Studio / WDK download)

This project now includes a GitHub Actions workflow that builds the WDM x64 driver on a hosted Windows runner. The user's PC only needs a browser for the cloud-build step.

## What is included

- `.github/workflows/build-driver.yml`: starts the cloud build on push to `main` or manually from GitHub Actions.
- `packages.config`: restores Microsoft's native C++ Windows SDK and WDK NuGet packages.
- `Directory.Build.props`: imports the restored SDK/WDK build targets for the x64 driver project.
- The workflow builds `driver/runtime/AimsOrbitGameRuntime.vcxproj` in Release/x64 and uploads the resulting `.sys` as a downloadable artifact.

The workflow uses Microsoft's documented `windows-2025-vs2026` runner and restores the WDK/SDK NuGet packages pinned at `10.0.28000.2526`. The packages are restored on the cloud runner; they are not downloaded to the user's computer.

## Steps

1. Create a **private** repository on GitHub.
2. Upload the contents of this project folder to the repository root. Preserve `.github/workflows/build-driver.yml`, `packages.config`, `Directory.Build.props`, and the `driver/` directory structure.
3. Open the repository's **Actions** tab. Enable Actions if GitHub prompts you.
4. Select **Build AIMS ORBIT Game Runtime Driver** in the left sidebar.
5. Select **Run workflow** and choose the `main` branch.
6. Wait for the job to finish. Open the completed run and download **AIMS-ORBIT-GameRuntime-x64-Release** under Artifacts.
7. Extract the artifact. It contains `AimsOrbitGameRuntime.sys` (and a PDB if emitted by the build).

## Build output

The workflow expects:

`bin/runtime/Release/AimsOrbitGameRuntime.sys`

The workflow fails if that file is missing and prints its SHA-256 hash when present.

## Important notes

- This workflow compiles the current source; it does not load or test the driver.
- A successful cloud build does not prove runtime compatibility with the target Windows version or EAC. Test only in a disposable VM first.
- GitHub Actions does not execute the kernel driver on the hosted runner. Driver loading and live game integration remain a separate Windows test.
- The workflow is based on Microsoft's WDK NuGet and GitHub Actions guidance:
  - https://learn.microsoft.com/windows-hardware/drivers/install-the-wdk-using-nuget
  - https://github.com/microsoft/Windows-driver-samples/blob/main/.github/Build-with-GitHub.md
  - https://techcommunity.microsoft.com/blog/WindowsDriverDev/building-windows-driver-projects-with-ci-and-cd/4379200
