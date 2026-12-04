---
name: fluorescence-quant
description: "ImageJ-style fluorescence quantification of plate/colony images: per-image or per-well (plate grid) background-subtracted integrated density, mean intensity, and Otsu signal area, for a chosen channel (green=GFP, red=mCherry). Use to quantify expression from fluorescence images in the data-analysis stage."
---

# Fluorescence Quantification Skill

Quantifies fluorescence signal from plate/colony images (the paper uses ImageJ for
this; Figures 3D/3E). Measures background-subtracted **integrated density**, mean
intensity, and Otsu-threshold **signal area** for the GFP (green) or mCherry (red)
channel — per whole image or per well on a plate grid. PIL + numpy only.

## When to Use

- Data-analysis stage: quantify GFP/mCherry expression from a plate or colony image.
- Pairs with `colony-pcr-eval` (assembly success) and `sequencing-analysis` (base-level).

## Script Usage

```bash
python /home/user/skills/fluorescence-quant/scripts/fluorescence_quant.py \
  --input <ws>/plate.png [--channel green] [--grid 8x12] [--background auto] \
  --output-dir <ws>/fq
```

| Argument       | Required | Default | Description                                   |
| -------------- | -------- | ------- | --------------------------------------------- |
| `--input`      | Yes      | -       | fluorescence image (PNG/JPG/TIFF)             |
| `--channel`    | No       | green   | red / green / blue / gray                     |
| `--grid`       | No       | (whole) | `ROWSxCOLS` to quantify per well, e.g. `8x12` |
| `--background` | No       | auto    | `auto` (border estimate), `none`, or a number |
| `--output-dir` | No       | ./fq    | output dir for `fluorescence_report.json`     |

### Output (stdout, <2KB)

```json
{
  "status": "success",
  "summary": "green channel: bgsub_mean=41.2, integrated_density=1730421.0, signal_area=18.4%",
  "output_files": {"fluorescence_report_json": "<ws>/fq/fluorescence_report.json"},
  "error": null
}
```

`fluorescence_report.json` has per-well (grid) or whole-image metrics:
`integrated_density` (RawIntDen-style, background-subtracted), `bgsub_mean`,
`mean_intensity`, `max_intensity`, `signal_area_px`, `signal_fraction`.

## Notes

- Background is auto-estimated from the image border (median) unless overridden.
- Otsu threshold defines the signal area; use `--grid` for 96-well plates to get a
  per-well expression table (normalize to a control well downstream if needed).
- For robust segmentation of irregular colonies, provide a pre-cropped ROI image.
