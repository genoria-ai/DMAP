---
name: excel-to-fasta
description: "Convert uploaded Excel/CSV sequence order sheets into FASTA plus validation JSON. Use for expert tool 1 when customer order tables contain gene/protein names and DNA or amino-acid sequences."
---

# Excel To FASTA Skill

Convert tabular customer order inputs into FASTA records for downstream search,
optimization, complexity evaluation, and assembly design.

## Script Usage

```bash
python /home/user/skills/excel-to-fasta/scripts/excel_to_fasta.py \
  --input /home/user/bucket/uploads/order.xlsx \
  --output /home/user/bucket/order_sequences.fasta \
  --name-col gene_name \
  --seq-col sequence \
  --type-col sequence_type
```

## Contract

- Output FASTA records are sanitized and line-wrapped.
- The JSON stdout contains record counts, skipped rows, validation warnings,
  and the generated FASTA path.
- DNA and AA rows may be mixed; downstream codon optimization must only consume
  DNA or confirmed protein inputs according to its own contract.

## Dependencies

- `pandas`
- `openpyxl` for `.xlsx`
- `biopython` is optional; the script writes FASTA itself.
