# Manifest SHA-256 failure on Windows checkouts

## Root cause

The launcher manifest hashes raw file bytes. Git for Windows can check out text files with CRLF when `core.autocrlf` is enabled, while the committed manifest was generated from LF bytes. That makes many otherwise identical files fail SHA-256 verification on Windows. Two dump text files were also originally CRLF and needed canonical LF content before generating the manifest.

## Fix included

- `.gitattributes` sets `* text=auto eol=lf` so tracked text files have stable LF bytes on Windows and Unix.
- `data/dumps/AllDumpedRVA.txt` and `data/dumps/TYPEINFO_DUMP.txt` are normalized to LF without changing their text content.
- The catalog's `rva_file_sha256` and `typeinfo_file_sha256` values were updated to the normalized dump bytes, then `dump_validation_report.json` was regenerated before the manifest. This prevents the dump audit test from changing a manifest-covered report during the test suite.
- The manifest was regenerated from the normalized project tree.
- `test_manifest_integrity.py` now checks both manifest hashes and the LF checkout policy.
- The GitHub workflow checks `git check-attr` before tests and is triggered by changes to `.gitattributes` and `manifest.sha256`.

## Apply to an existing GitHub repository

Copy the complete project tree from this package into the repository root. Commit `.gitattributes` and all normalized files together, then push. If working in an existing clone with an old line-ending configuration, run `git add --renormalize .` before committing. GitHub Actions must run on the commit containing `.gitattributes`; an older workflow run cannot pick it up.

## Verification performed here

- `python tools/audit_manifest.py`: passed (103/103 entries).
- Full Python unittest suite: see the accompanying build status report.
- A Git clone simulation with `core.autocrlf=true`: 103/103 manifest entries verified and all 200 unittest cases passed.

A Windows WDK build is a separate check and is not claimed by this report.
