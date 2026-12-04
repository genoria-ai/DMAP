import os
import warnings
from Bio import BiopythonWarning
from Bio.PDB import PDBParser, PDBIO, Select

warnings.filterwarnings("ignore", category=BiopythonWarning)
warnings.filterwarnings("ignore", module="Bio.PDB.PDBIO")


class Alpha1Alpha2Select(Select):
    def accept_residue(self, residue):
        # The HLA-I α1/α2 domains are typically residues 1–180.
        return 1 <= residue.id[1] <= 180


parser = PDBParser(QUIET=True)

if not os.path.exists("hla_ectodomain.pdb"):
    print("Error: hla_ectodomain.pdb not found.")
    exit(1)
if not os.path.exists("hla_template.pdb"):
    print("Error: hla_template.pdb not found.")
    exit(1)

target_struct = parser.get_structure("target", "hla_ectodomain.pdb")
backbone_struct = parser.get_structure("backbone", "hla_template.pdb")

for target_chain in target_struct[0]:
    for backbone_chain in backbone_struct[0]:
        if target_chain.id == backbone_chain.id:
            target_residues = [res for res in target_chain if 1 <= res.id[1] <= 180]
            backbone_residues = [res for res in backbone_chain if 1 <= res.id[1] <= 180]

            if len(target_residues) == len(backbone_residues):
                for t_res, b_res in zip(target_residues, backbone_residues):
                    for atom in t_res:
                        if atom.name in b_res:
                            b_res[atom.name].coord = atom.coord

io = PDBIO()
io.set_structure(backbone_struct)
io.save("b0703_antigen.pdb")
print("Sequence graft complete; saved to b0703_antigen.pdb")
