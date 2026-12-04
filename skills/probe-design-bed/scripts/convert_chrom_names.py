#!/usr/bin/env python3
"""
Convert chromosome names in BED file between NCBI and UCSC formats.

NCBI format: NC_000001.11, NC_000002.11, ...
UCSC format: chr1, chr2, chr3, ...

This script uses an assembly report file to create the mapping.
"""

import argparse
import gzip
import os
from urllib.request import urlretrieve


def download_assembly_report(assembly_accession: str, output_dir: str = ".") -> str:
    """
    Download NCBI assembly report file.

    Args:
        assembly_accession: e.g., "GCF_000001405.25" for GRCh37.p13
        output_dir: directory to save the file

    Returns:
        Path to downloaded assembly report file
    """
    base_url = "https://ftp.ncbi.nlm.nih.gov/genomes/all"

    # Convert assembly accession to path format
    parts = assembly_accession.split("_")
    if len(parts) < 2:
        raise ValueError(f"Invalid assembly accession: {assembly_accession}")

    # Build path: GCF/000/001/405/GCF_000001405.25_GRCh37.p13
    acc_part = parts[1]
    path_parts = [acc_part[i:i+3] for i in range(0, len(acc_part), 3)]
    path_parts = [acc_part[i:i+3] for i in range(0, min(9, len(acc_part)), 3)]

    url = f"{base_url}/GCF/{path_parts[0]}/{path_parts[1]}/{path_parts[2]}/{assembly_accession}"
    list_file = f"{output_dir}/assembly_report_list.txt"

    # Try to get the full directory name
    try:
        urlretrieve(f"{url}/", list_file)
        with open(list_file, "r") as f:
            content = f.read()

        # Find the assembly report file name
        for line in content.split("\n"):
            if "assembly_report.txt" in line:
                report_file = line.split('"')[1] if '"' in line else line.split()[-1]
                report_url = f"{url}/{report_file}"
                output_path = os.path.join(output_dir, os.path.basename(report_file))

                print(f"[DOWNLOAD] Fetching assembly report from: {report_url}")
                urlretrieve(report_url, output_path)
                print(f"[DOWNLOAD] Saved to: {output_path}")
                return output_path
    except Exception as e:
        print(f"[WARNING] Could not auto-detect assembly report: {e}")
        print("[INFO] Please download manually from NCBI FTP")

    return None


def parse_assembly_report(report_path: str) -> dict:
    """
    Parse assembly report to create chromosome name mapping.

    Returns:
        Dictionary mapping NCBI accession to UCSC name
    """
    mapping = {}

    # Open file (handle gzip)
    opener = gzip.open if report_path.endswith(".gz") else open

    with opener(report_path, "rt", encoding="utf-8") as f:
        for line in f:
            if line.startswith("#"):
                continue

            parts = line.strip().split("\t")
            if len(parts) < 10:
                continue

            # Column 7: RefSeq-Accn (e.g., NC_000007.13)
            # Column 10: UCSC-style-name (e.g., chr7)
            refseq_acc = parts[6]
            ucsc_name = parts[9]

            if refseq_acc.startswith("NC_") and ucsc_name.startswith("chr"):
                mapping[refseq_acc] = ucsc_name

    print(f"[INFO] Loaded {len(mapping)} chromosome mappings")
    return mapping


def convert_bed_file(input_bed: str, output_bed: str, chrom_mapping: dict):
    """
    Convert chromosome names in BED file.

    Args:
        input_bed: input BED file path
        output_bed: output BED file path
        chrom_mapping: dictionary of old_name -> new_name
    """
    converted = 0
    skipped = 0
    total = 0

    with open(input_bed, "r", encoding="utf-8") as infile, \
         open(output_bed, "w", encoding="utf-8") as outfile:

        for line in infile:
            if line.startswith("#") or line.strip() == "":
                outfile.write(line)
                continue

            parts = line.strip().split("\t")
            if len(parts) < 3:
                outfile.write(line)
                continue

            total += 1
            chrom = parts[0]

            if chrom in chrom_mapping:
                parts[0] = chrom_mapping[chrom]
                converted += 1
            else:
                skipped += 1

            outfile.write("\t".join(parts) + "\n")

    print(f"[OK] Converted {converted}/{total} chromosomes")
    if skipped > 0:
        print(f"[INFO] Skipped {skipped} chromosomes (not in mapping)")


def main():
    ap = argparse.ArgumentParser(
        description="Convert chromosome names between NCBI and UCSC formats"
    )

    ap.add_argument("--input-bed", required=True,
                    help="Input BED file")
    ap.add_argument("--output-bed", required=True,
                    help="Output BED file")
    ap.add_argument("--assembly-report",
                    help="NCBI assembly report file (auto-download if not provided)")
    ap.add_argument("--assembly-accession",
                    help="NCBI assembly accession (e.g., GCF_000001405.25 for GRCh37.p13)")
    ap.add_argument("--download-dir", default=".",
                    help="Directory to download assembly report (default: current directory)")

    args = ap.parse_args()

    # Get assembly report
    if args.assembly_report:
        report_path = args.assembly_report
        print(f"[INFO] Using assembly report: {report_path}")
    elif args.assembly_accession:
        print(f"[INFO] Downloading assembly report for: {args.assembly_accession}")
        report_path = download_assembly_report(args.assembly_accession, args.download_dir)
        if not report_path:
            print("[ERROR] Failed to download assembly report")
            return
    else:
        print("[ERROR] Must provide either --assembly-report or --assembly-accession")
        print("[INFO] Common assemblies:")
        print("       GRCh37.p13: GCF_000001405.25")
        print("       GRCh38.p14: GCF_000001405.40")
        return

    # Parse mapping
    chrom_mapping = parse_assembly_report(report_path)

    # Convert BED file
    convert_bed_file(args.input_bed, args.output_bed, chrom_mapping)
    print(f"[OK] Output written to: {args.output_bed}")


if __name__ == "__main__":
    main()
