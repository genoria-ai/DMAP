# Redacted: proprietary SDK

The file `mgi_alphatool-1.4.11-py3-none-any.whl` (MGI's proprietary AlphaTool
device SDK) is intentionally **not** included in this public release.

- The adapter/compiler code in `skills/device-sop-to-alphatool/` is published in full.
- To run the AlphaTool device-export steps you must obtain the `mgi_alphatool`
  SDK (version 1.4.11) from MGI and place the wheel in this directory.
- The reported benchmark results in `results/` do **not** require this SDK to be
  re-scored; the SDK only affects re-execution of the device-export tasks.
- The withheld wheel's SHA-256 is recorded in `REDACTIONS.md` at the repository
  root so the original sealed build remains verifiable by anyone holding the SDK.
