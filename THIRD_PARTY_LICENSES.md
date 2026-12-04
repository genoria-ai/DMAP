# Third-party components

The DMAP source code in this repository is released under the PolyForm
Noncommercial License 1.0.0 (see `LICENSE.md`). That license applies to the
code authored for this work. The components below are third-party and keep
their **own** upstream licenses; the DMAP license does not override them.

## Vendored tools (included in this repository)

| Component | Location | License | Notes |
|---|---|---|---|
| **Primerize** (Das lab, Stanford) | `skills/primerize-pca/vendor/primerize/` | MIT (`skills/primerize-pca/vendor/PRIMERIZE_LICENSE`) | Used for PCA oligo design. Redistributed verbatim. |
| **OMEGA** (RomeroLab) | `skills/omega-assembly/vendor/omega/` | GNU GPL-3.0 (`skills/omega-assembly/vendor/omega/LICENSE`) | Invoked as a **separate CLI subprocess** inside the sandbox; DMAP does not import it as a library. The only change from upstream v1.0.0 is a numpy-2 compatibility fix, documented in `skills/omega-assembly/vendor/NOTICE.md`. |

Because OMEGA is GPL-3.0 and is used as an independently invoked command-line
tool (mere aggregation), it is redistributed here under GPL-3.0 with its license
and change notice intact; it is not relicensed under the DMAP license.

## Withheld third-party binary

MGI's proprietary `mgi_alphatool` SDK wheel is **not** redistributed. See
`REDACTIONS.md`.

## Python dependencies

Runtime dependencies are declared in `pyproject.toml` and pinned in `uv.lock`.
They are fetched from their package indexes at install time and retain their
own licenses; they are not vendored into this repository.

## Skill assets

Some entries under `skills/` wrap external services or adapt openly published
tools and formats. Where a skill vendors upstream code, that code's license
file is kept alongside it in the skill directory.
