import os
import warnings
from Bio import BiopythonWarning
from Bio.PDB import PDBParser, PDBIO, Select

warnings.filterwarnings("ignore", category=BiopythonWarning)
warnings.filterwarnings("ignore", module="Bio.PDB.PDBIO")


class DomainSelect(Select):
    def accept_residue(self, residue):
        # The HLA-I ectodomain is typically residues 1–275.
        return 1 <= residue.id[1] <= 275


parser = PDBParser(QUIET=True)
if not os.path.exists("hla_model.pdb"):
    print("Error: hla_model.pdb not found.")
    exit(1)

structure = parser.get_structure("HLA", "hla_model.pdb")
io = PDBIO()
io.set_structure(structure)
io.save("hla_ectodomain.pdb", select=DomainSelect())
print("Cropping complete; saved to hla_ectodomain.pdb")
