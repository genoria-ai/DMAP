import warnings
from Bio import BiopythonWarning
from Bio.PDB import PDBParser, PDBIO

warnings.filterwarnings("ignore", category=BiopythonWarning)
warnings.filterwarnings("ignore", module="Bio.PDB.PDBIO")

parser = PDBParser(QUIET=True)
structure = parser.get_structure("model", "model_1.pdb")
io = PDBIO()
io.set_structure(structure)
io.save("model_1.clean.pdb")
print("Docking-result cleanup complete; saved to model_1.clean.pdb")
