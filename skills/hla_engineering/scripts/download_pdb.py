#!/usr/bin/env python3
"""
Download a PDB structure file from the RCSB PDB database.

Usage:
    python download_pdb.py <pdb_id> [output_path]

Examples:
    python download_pdb.py 7T0L
    python download_pdb.py 7T0L hla_template.pdb
"""

import sys
import requests


def download_pdb(pdb_id: str, output_path: str = "") -> str:
    """Download a protein structure file from RCSB PDB.

    Args:
        pdb_id: PDB ID, for example "7T0L".
        output_path: Optional output path; defaults to "{pdb_id}.pdb".

    Returns:
        Path to the downloaded file.
    """
    pdb_id = pdb_id.strip().upper()

    if not output_path:
        output_path = f"{pdb_id}.pdb"

    download_url = f"https://files.rcsb.org/download/{pdb_id}.pdb"

    print(f"Downloading PDB structure: {pdb_id}")
    print(f"URL: {download_url}")

    try:
        resp = requests.get(download_url, timeout=60)
        resp.raise_for_status()

        with open(output_path, "wb") as f:
            f.write(resp.content)

        file_size = len(resp.content)
        print(f"Download complete: {pdb_id} ({file_size} bytes) -> {output_path}")
        return output_path

    except requests.exceptions.HTTPError as e:
        if e.response.status_code == 404:
            print(f"Error: PDB structure {pdb_id} was not found")
        else:
            print(f"Error: HTTP {e.response.status_code}")
        sys.exit(1)
    except requests.exceptions.RequestException as e:
        print(f"Error: download failed - {e}")
        sys.exit(1)


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(1)

    pdb_id = sys.argv[1]
    output_path = sys.argv[2] if len(sys.argv) > 2 else ""

    download_pdb(pdb_id, output_path)
