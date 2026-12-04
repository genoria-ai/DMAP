# Redactions in this public release

This repository is the public, documented release of DMAP. To respect
third-party intellectual property, exactly one file from the original build was
withheld. Nothing else was removed from the source tree.

## Withheld file

| Path (in the original build) | What it is | SHA-256 |
|---|---|---|
| `skills/device-sop-to-alphatool/scripts/vendor/mgi_alphatool-1.4.11-py3-none-any.whl` | MGI's proprietary AlphaTool device SDK (binary wheel, v1.4.11) | `824f3017eec76be5b476752f50432bb95091b58e83761d3ddadcf3ac60e865a1` |

### Why
The AlphaTool SDK is proprietary to MGI and cannot be redistributed publicly.
All of the DMAP code that *uses* the SDK (the device-SOP-to-script adapter in
`skills/device-sop-to-alphatool/`) is published in full; only the vendored
binary wheel is withheld.

### Effect on reproducibility
- The reported benchmark results in `results/` were scored from recorded run
  outputs and **do not require the SDK** to be re-verified.
- Re-executing the device-export tasks (the AlphaTool script-generation steps)
  does require the SDK. Obtain `mgi_alphatool==1.4.11` from MGI and place the
  wheel at the path above.
- The SHA-256 above lets anyone who holds the SDK confirm they have the exact
  wheel from the original sealed build.

## Relationship to the sealed build
The benchmark in `results/` was produced by a sealed build recorded in
`results/AIO_R02/00_run_manifest/release_lock.json` (Git commit `af03f88f…`
plus 38 files pinned by SHA-256). The source in this repository is the
**cleaned, documented final version** of that build: build artifacts
(`__pycache__`, `.pyc`) were removed and documentation added, but no executable
logic was changed. The per-file hashes in `release_lock.json` identify the
original build bytes.
