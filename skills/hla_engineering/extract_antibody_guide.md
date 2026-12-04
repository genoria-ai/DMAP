# Guide to Extracting Antibodies from Dynamic Templates

This guide explains how to extract antibody chains from dynamically selected HLA-antibody complex templates.

## Background

Previously, the workflow used a fixed 7T0L template stored on the tool server. It now supports dynamic template selection:

- **Step 3**: Search the RCSB PDB for a suitable HLA-antibody complex template and download it.
- **Step 4.3**: Extract the antibody chains from the downloaded template.

## Core Script: `extract_antibody.py`

### Purpose

Extract specified chains (antibody heavy and light chains) from an mmCIF or PDB structure file.

### Usage

```bash
# Basic usage: extract antibody chains
python scripts/extract_antibody.py <input_cif> <output_pdb> --chains <chain_ids>

# Example: extract chains G, H, K, and L from a template
python scripts/extract_antibody.py hla_template.cif antibody.pdb --chains G H K L

# Extract only one Fab fragment (one heavy chain and one light chain)
python scripts/extract_antibody.py hla_template.cif fab1.pdb --chains G K
```

### Parameters

- `input_cif`: Path to the input mmCIF file downloaded in Step 3.
- `output_pdb`: Path to the output PDB file.
- `--chains`: **Required.** Space-separated list of chain IDs to extract.
- `--altloc`: Alternate-location handling strategy (`A` or `occupancy`; default: `A`).
- `--keep-hetatm`: Retain HETATM records (default: remove them).
- `--keep-water`: Retain water molecules (default: remove them).
- `--verbose`: Display Biopython parser warnings.

### Important: Identifying Chain IDs

**The most important challenge is determining which chains in the template are antibody chains.**

Common approaches include:

1. **Manual inspection**: Download the template and inspect its structure.
2. **PDB metadata**: Review the chain descriptions on the PDB entry page.
3. **Heuristics**:
   - Antibody heavy chains are typically about 450 amino acid residues long.
   - Light chains are typically about 220 amino acid residues long.
   - They usually occur in pairs (H+L).

For the original 7T0L template:

- Heavy chains: G, H
- Light chains: K, L
- Full antibody: G, H, K, L
- Fab fragments: G+K or H+L

### Example Workflow

```bash
# Step 3.3: Download the template (assuming the PDB ID is 7T0L)
python scripts/download_pdb.py 7T0L hla_template.cif

# Step 4.3: Extract the antibody (chain IDs must be known)
python scripts/extract_antibody.py hla_template.cif antibody.pdb --chains G H K L

# Step 4.4: Clean the antibody (retain the variable regions)
python scripts/step4_3_clean_fab.py antibody.pdb antibody_clean.pdb
```

## Migrating from the Legacy Workflow

### Legacy Workflow (Fixed 7T0L Template)

```python
# Invoke the tool
result = cif_explor_all()
# Returns: {"IgG2a_Fab_1": "/tmp/path/to/fab1.pdb", ...}
# Use download_file_from_server_to_sandbox to download the file
```

### New Workflow (Dynamic Template)

```bash
# Run the script with the appropriate chain IDs
python scripts/extract_antibody.py hla_template.cif antibody.pdb --chains G H K L
```

## Chain ID Discovery Strategies

When using a new template structure, you must identify the antibody chains.

### Strategy 1: Inspect the PDB Website

- Go to `https://www.rcsb.org/structure/<PDB_ID>`.
- Review the "Macromolecules" section.
- Look for entries labeled "Immunoglobulin," "Antibody," "Heavy chain," or "Light chain."

### Strategy 2: Analyze the Downloaded CIF File

```python
from Bio.PDB import MMCIFParser

parser = MMCIFParser()
structure = parser.get_structure("template", "hla_template.cif")

for model in structure:
    for chain in model:
        num_residues = len(list(chain.get_residues()))
        print(f"Chain {chain.id}: {num_residues} residues")
```

Expected pattern:

- MHC alpha chain: ~275 residues
- Beta-2 microglobulin: ~100 residues
- Antigenic peptide: ~10 residues
- Antibody heavy chain: ~450 residues
- Antibody light chain: ~220 residues

### Strategy 3: Use the `search_pdb_structures` Tool Output

Some PDB entries include chain information in their metadata, which may be available through the search results.

## Falling Back to the Legacy Workflow

If the dynamic template does not contain antibody chains, you can still use the deprecated `cif_explor_all()` tool to extract them from the fixed 7T0L template:

```python
# This still works, but it is deprecated
pdb_paths = cif_explor_all()
# Use IgG2a_Fab_1 or IgG2a_Fab_2
```

## Troubleshooting

### Issue: "Requested chains not found"

**Cause**: The chain IDs are incorrect, or the template does not contain antibody chains.

**Solutions**:

1. Verify the chain IDs through the PDB website or a Biopython analysis.
2. Confirm that the downloaded template is an HLA-antibody complex.
3. Consider another template from the Step 3 search results.

### Issue: "No antibody chains in template"

**Cause**: The selected template contains HLA but is not an HLA-antibody complex.

**Solutions**:

1. Refine the Step 3 search query to explicitly include "antibody" or "immunoglobulin."
2. Select a different PDB entry from the search results.
3. As a fallback, use the legacy 7T0L workflow.

## Best Practices

1. **Always verify chain IDs**: Confirm the chain IDs in the PDB metadata before running the extraction.
2. **Prefer high-resolution structures**: Higher-quality templates produce better docking results.
3. **Check the antibody type**: Ensure that the antibody type (IgG, IgM, Fab, and so on) meets your research needs.
4. **Record chain mappings**: If you identify the chain IDs for a new template, record them for future use.
