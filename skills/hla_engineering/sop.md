HLA Demo Project SOP

Input: HLA allele (example: A\*01:01:01:01)

Step 1: Retrieve the HLA sequence (IMGT/HLA API)

Step 2: Model the structure (Swiss-Model) -> hla_model.pdb

Step 3: Select a grafting template
3.1 Search for a suitable HLA crystal-structure template (`search_pdb_structures`; use keywords such as "HLA-B complex" or "MHC class I antibody")
3.2 Select the best template (prioritize high resolution and a backbone structure close to the target allele)
3.3 Download the template into the sandbox (use `scripts/download_pdb.py` as a logic reference; write and run adapted code with correct file paths)

Step 4: Preprocess before docking (pdb-tools / Python)
4.1 Crop HLA -> hla_ectodomain.pdb (read `scripts/step4_1_crop_hla.py` as a reference, then write and run adapted code)
4.2 Graft HLA -> {allele}\_antigen.pdb (read `scripts/step4_2_graft_antigen.py` as a reference, then write and run adapted code using the template downloaded in Step 3)
4.3 Extract antibody components (read `scripts/extract_antibody.py` as a reference, then write and run adapted code; determine the antibody chain IDs first)
4.4 Clean the Fab -> antibody_clean.pdb (read `scripts/step4_3_clean_fab.py` as a reference, then write and run adapted code)

Step 5: Perform molecular docking (HDOCK) -> model_1.pdb

Step 6: Clean the post-docking structure (pdb-tools) -> model_1.clean.pdb (read `scripts/step6_clean_docking.py` as a reference, then write and run adapted code)

Step 7: Calculate affinity (PRODIGY) -> numeric output
