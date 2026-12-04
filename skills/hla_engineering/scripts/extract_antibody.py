#!/usr/bin/env python3
"""

Extract antibody chains from a CIF file and export them as a PDB file.

This script extracts specified chains, such as antibody heavy and light chains, from an
mmCIF structure and saves them as a PDB file.


Usage:
    python extract_antibody.py <input_cif> <output_pdb> --chains G H K L
    python extract_antibody.py hla_template.cif antibody.pdb --chains G H K L --altloc A
"""

import argparse
import sys
from pathlib import Path
from typing import List, Set, Literal

try:
    from Bio.PDB import MMCIFParser, PDBIO, Select
    from Bio.PDB.Structure import Structure
except ImportError:
    print(
        "Error: Biopython is required. Install it with: pip install biopython",
        file=sys.stderr,
    )
    sys.exit(1)


AltlocPolicy = Literal["A", "occupancy"]


class ChainSelector(Select):
    """Select specific chains and filter altloc/HETATM records."""

    def __init__(
        self,
        chain_ids: Set[str],
        altloc_policy: AltlocPolicy = "A",
        keep_hetatm: bool = False,
        keep_water: bool = False,
    ):
        self.chain_ids = chain_ids
        self.altloc_policy = altloc_policy
        self.keep_hetatm = keep_hetatm
        self.keep_water = keep_water

    def accept_chain(self, chain):
        """Accept only the specified chains."""
        return chain.id in self.chain_ids

    def accept_residue(self, residue):
        """Filter residues according to HETATM and water settings."""
        hetflag, resseq, icode = residue.id

        # Handle water.
        if hetflag.strip() == "W":
            return self.keep_water

        # Handle HETATM records.
        if hetflag.strip() and hetflag.strip() != " ":
            return self.keep_hetatm

        # Accept standard residues.
        return True

    def accept_atom(self, atom):
        """Handle altloc (alternative-location) atoms."""
        altloc = atom.get_altloc()

        # Always accept atoms without an altloc.
        if altloc == " ":
            return True

        # Policy: select altloc 'A'.
        if self.altloc_policy == "A":
            return altloc == "A"

        # Policy: select by occupancy (accept all and let Biopython handle it).
        if self.altloc_policy == "occupancy":
            # Biopython's default disordered-atom handling already selects the atom
            # with the highest occupancy.
            return True

        return True


def extract_chains_from_cif(
    cif_path: Path,
    output_path: Path,
    chain_ids: List[str],
    altloc_policy: AltlocPolicy = "A",
    keep_hetatm: bool = False,
    keep_water: bool = False,
    quiet: bool = True,
) -> None:
    """
    Extract specified chains from a CIF file and save them as a PDB.

    Args:
        cif_path: Path to the input CIF file.
        output_path: Path to the output PDB file.
        chain_ids: Chain IDs to extract, for example ['G', 'H', 'K', 'L'].
        altloc_policy: How to handle altloc atoms ('A' or 'occupancy').
        keep_hetatm: Whether to retain HETATM records.
        keep_water: Whether to retain water.
        quiet: Whether to suppress parser warnings.
    """
    if not cif_path.exists():
        raise FileNotFoundError(f"Input CIF file not found: {cif_path}")

    # Parse the CIF file.
    parser = MMCIFParser(QUIET=quiet)
    structure: Structure = parser.get_structure("structure", str(cif_path))

    # Verify that the requested chains exist.
    available_chains = set()
    for model in structure:
        for chain in model:
            available_chains.add(chain.id)

    requested_chains = set(chain_ids)
    missing_chains = requested_chains - available_chains
    if missing_chains:
        raise ValueError(
            f"Requested chains {missing_chains} were not found in the structure. "
            f"Available chains: {sorted(available_chains)}"
        )

    # Create the output directory if needed.
    output_path.parent.mkdir(parents=True, exist_ok=True)

    # Export the selected chains as PDB.
    selector = ChainSelector(
        chain_ids=requested_chains,
        altloc_policy=altloc_policy,
        keep_hetatm=keep_hetatm,
        keep_water=keep_water,
    )

    io = PDBIO()
    io.set_structure(structure)
    io.save(str(output_path), select=selector)

    print(f"Successfully extracted chains {sorted(chain_ids)} from {cif_path.name}")
    print(f"Output saved to: {output_path}")


def main():
    parser = argparse.ArgumentParser(
        description="Extract antibody chains from a CIF file and export them as PDB",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Extract typical antibody heavy/light chains.
  python extract_antibody.py template.cif antibody.pdb --chains G H K L
  
  # Extract only a Fab fragment (one heavy chain and one light chain).
  python extract_antibody.py template.cif fab.pdb --chains G K
  
  # Retain HETATM records and select altloc atoms by occupancy.
  python extract_antibody.py template.cif antibody.pdb --chains G H K L \\
      --keep-hetatm --altloc occupancy
        """,
    )

    parser.add_argument("input_cif", type=Path, help="Path to the input mmCIF file")
    parser.add_argument("output_pdb", type=Path, help="Path to the output PDB file")
    parser.add_argument(
        "--chains",
        nargs="+",
        required=True,
        help="Chain IDs to extract (for example, G H K L for an antibody)",
    )
    parser.add_argument(
        "--altloc",
        choices=["A", "occupancy"],
        default="A",
        help="Altloc policy: 'A' (select altloc A) or 'occupancy' (select by occupancy)",
    )
    parser.add_argument("--keep-hetatm", action="store_true", help="Retain HETATM records")
    parser.add_argument("--keep-water", action="store_true", help="Retain water")
    parser.add_argument(
        "--verbose", action="store_true", help="Show Biopython parser warnings"
    )

    args = parser.parse_args()

    try:
        extract_chains_from_cif(
            cif_path=args.input_cif,
            output_path=args.output_pdb,
            chain_ids=args.chains,
            altloc_policy=args.altloc,
            keep_hetatm=args.keep_hetatm,
            keep_water=args.keep_water,
            quiet=not args.verbose,
        )
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
