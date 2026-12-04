#!/usr/bin/env python3
"""
Clean an antibody/Fab structure by selecting a residue range.

This script filters an antibody PDB file to retain only the variable region, typically
residues 1–120, which is most relevant for docking studies.

Usage:
    python step4_3_clean_fab.py <input_pdb> <output_pdb> [--residue-range START END]
    python step4_3_clean_fab.py antibody.pdb antibody_clean.pdb
    python step4_3_clean_fab.py antibody.pdb antibody_clean.pdb --residue-range 1 120
"""

import argparse
import sys
import warnings
from pathlib import Path

try:
    from Bio import BiopythonWarning
    from Bio.PDB import PDBParser, PDBIO, Select
except ImportError:
    print(
        "Error: Biopython is required. Install it with: pip install biopython",
        file=sys.stderr,
    )
    sys.exit(1)

# Suppress Biopython warnings.
warnings.filterwarnings("ignore", category=BiopythonWarning)
warnings.filterwarnings("ignore", module="Bio.PDB.PDBIO")


class ResidueRangeSelector(Select):
    """Select residues within a specified range."""

    def __init__(self, start: int = 1, end: int = 120):
        """
        Initialize the residue-range selector.

        Args:
            start: Inclusive starting residue number.
            end: Inclusive ending residue number.
        """
        self.start = start
        self.end = end

    def accept_residue(self, residue):
        """Accept residues within the configured range."""
        res_id = residue.id[1]  # Get the residue sequence number.
        return self.start <= res_id <= self.end


def clean_fab_structure(
    input_path: Path, output_path: Path, residue_start: int = 1, residue_end: int = 120
) -> None:
    """
    Clean a Fab/antibody structure by selecting variable-region residues.

    Args:
        input_path: Path to the input PDB file.
        output_path: Path to the output PDB file.
        residue_start: Starting residue number (default: 1).
        residue_end: Ending residue number (default: 120, a typical variable region).
    """
    if not input_path.exists():
        raise FileNotFoundError(f"Input PDB file not found: {input_path}")

    # Parse the input structure.
    parser = PDBParser(QUIET=True)
    structure = parser.get_structure("antibody", str(input_path))

    # Create the output directory if needed.
    output_path.parent.mkdir(parents=True, exist_ok=True)

    # Save the filtered structure.
    selector = ResidueRangeSelector(start=residue_start, end=residue_end)
    io = PDBIO()
    io.set_structure(structure)
    io.save(str(output_path), select=selector)

    print("Antibody structure cleaned successfully")
    print(f"Retained residues {residue_start}-{residue_end}")
    print(f"Output saved to: {output_path}")


def main():
    parser = argparse.ArgumentParser(
        description="Clean an antibody/Fab structure by selecting variable-region residues",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Clean with the default range (1–120, a typical variable region).
  python step4_3_clean_fab.py antibody.pdb antibody_clean.pdb
  
  # Clean with a custom residue range.
  python step4_3_clean_fab.py antibody.pdb antibody_clean.pdb --residue-range 1 150
  
  # Legacy workflow (for backward compatibility).
  python step4_3_clean_fab.py 7T0L_fab_raw.pdb 7T0L_fab_clean.pdb
        """,
    )

    parser.add_argument("input_pdb", type=Path, help="Path to the input antibody/Fab PDB file")
    parser.add_argument("output_pdb", type=Path, help="Path to the cleaned output PDB file")
    parser.add_argument(
        "--residue-range",
        nargs=2,
        type=int,
        metavar=("START", "END"),
        default=[1, 120],
        help="Residue range to retain (default: 1 120 for the variable region)",
    )

    args = parser.parse_args()

    try:
        clean_fab_structure(
            input_path=args.input_pdb,
            output_path=args.output_pdb,
            residue_start=args.residue_range[0],
            residue_end=args.residue_range[1],
        )
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
