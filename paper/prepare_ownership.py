"""Project the name-bearing replication extracts onto the public ownership schema."""

import argparse
from contextlib import ExitStack
import csv
from pathlib import Path
import re
from tempfile import NamedTemporaryFile


PACKET = Path(__file__).resolve().parent / "replication"
ACCOUNT_FIELDS = (
    "plot_id", "original_pin10", "pin10", "tax_pin", "owner_name_type",
    "is_cha_exempt_owner", "owner_address_name_type", "last_buyer_type",
    "last_deed", "city_inventory_2025", "certificate_dec_2025",
)
WILCOX_FIELDS = (
    "plot_id", "pin", "public_owner_on_2025_roll", "forfeited_certificate_dec_2025",
    "boundary_wkt",
)


def owner_type(value):
    """Classify frozen roll and buyer strings using the original five-inventory rules."""
    if " | " in value:
        kinds = {owner_type(part) for part in value.split(" | ")} - {"unknown"}
        return kinds.pop() if len(kinds) == 1 else "unknown"
    name = " ".join(re.sub(r"[^A-Z0-9 ]", " ", value.upper()).split())
    if name in {
        "CHICAGO CITY OF", "CITY OF CHICAGO", "CITY OF CHICAGO DHED", "CHICAGO DEPT OF TRANS",
        "CITY OF CHICAGO DEPARTMENT OF HOUSING", "CITY OF CHICAGO DEPARTMENT OF PLANNING AND DEVELOPMENT",
    }:
        return "city"
    if re.fullmatch(
        r"(COOK COUNTY|COUNTY OF COOK)( LAND BANK( AUTHORITY)?| D B A (C|COOK|COOK COUNTY LAND BANK AUTHORITY)| ILLINOI[S]?| ILLINOS)?",
        name,
    ):
        return "county"
    if re.match(
        r"^(CHICAGO (HSING AUTH|HOUSING AUTH|BOARD OF ED|PARK DIST|TRANSIT AUTH|PUB BLDG COMM|STATE UNIVERSI)|"
        r"COOK COUNTY (FOREST PRE|HSING AUTH|HOUSING AUTH)|RTA METRA|METROPOLITAN WATER RECL|"
        r"BOARD OF (EDUCATION|TRUSTEES OF THE UNIVERSITY OF ILLINOIS)|ILLINOIS DEPARTMENT OF|"
        r"IL DEPT TRANSPORT|STATE OF ILLINOIS|COMMUNITY COLLEGE DISTRICT 508|"
        r"UNITED STATES (AMER|OF AMER|POSTAL)|PUBLIC BUILDING COMMISSION|CITY COLLEGES OF CHICAGO|"
        r"FOREST PRESERVE DIST|CHICAGO PUBLIC SCHOOLS|DEPT NAT RES DIV REAL|F S L I C ORE DEPT)", name,
    ):
        return "other_public"
    if not name or name.isdigit() or name in {
        "OWNER", "STREET", "ALLEY", "NONE", "N A", "NA", "UNIDENTIFIED", "RAILROAD", "PROPERTY OWNER",
        "OWNER TAXPAYER", "REAL ESTATE TAXPAYER", "PROPERTY TAX DEPT", "CHICAGO HOUSING ADMINISTRATION LLC",
    } or re.match(
        r"^(TAX ?PAY|CURRENT (OWNER|TAX|RESIDENT)|OWNER OF|OCCUPANT|EXEMPT|UNKNOWN|"
        r"NOT AVAILABLE|NO NAME|UNAVAILABLE|VACANT LOT|DEPT O[FD] |VARIOUS OWNERS|"
        r"ADDRESS UNKNOWN|NAME UNKNOWN|NAME NOT|SEE RECORD|MULTIPLE OWNERS)", name,
    ):
        return "unknown"
    return "private"


def export(source_dir, output_dir):
    if output_dir.resolve().is_relative_to(PACKET.resolve()):
        raise ValueError("Write ownership extracts outside the frozen replication folder.")
    if source_dir.resolve() == output_dir.resolve():
        raise ValueError("Choose a separate output directory to preserve the source extracts.")
    output_dir.mkdir(parents=True, exist_ok=True)
    schemas = {
        "ownership_records_2025.csv": ACCOUNT_FIELDS,
        "wilcox_plots.csv": WILCOX_FIELDS,
        "public_seller_deeds.csv": ("pin", "doc_no", "sale_year", "seller_agency"),
    }
    with ExitStack() as cleanup:
        staged = {}
        for name, fields in schemas.items():
            with (source_dir / name).open(encoding="utf-8-sig", newline="") as source, NamedTemporaryFile(
                mode="w", dir=output_dir, encoding="utf-8", newline="", delete=False
            ) as target:
                staged[name] = Path(target.name)
                cleanup.callback(staged[name].unlink, missing_ok=True)
                writer = csv.DictWriter(target, fieldnames=fields, lineterminator="\n")
                writer.writeheader()
                for row in csv.DictReader(source):
                    if name == "ownership_records_2025.csv":
                        for field in ("owner_name", "owner_address_name", "last_buyer"):
                            category = owner_type(row[field])
                            if row.get(field + "_type", category) != category:
                                raise ValueError(f"Ownership category differs from the source for {row['plot_id']}.")
                            row[field + "_type"] = category
                        row["is_cha_exempt_owner"] = bool(re.match(r"CHICAGO (?:HSING|HOUSING) AUTH", row["owner_name"]))
                    elif name == "public_seller_deeds.csv":
                        # Input is the study's preselected City / Land Bank seller extract.
                        seller = " ".join(row["seller_name"].upper().split())
                        if "COOK COUNTY LAND BANK" in seller:
                            row["seller_agency"] = "Land Bank"
                        elif seller in {"CITY OF CHICAGO", "THE CITY OF CHICAGO"}:
                            row["seller_agency"] = "City"
                        else:
                            raise ValueError("Unexpected seller in the public-agency deed extract.")
                    writer.writerow({field: row[field] for field in fields})
        for name, path in staged.items():
            path.replace(output_dir / name)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source_dir", type=Path)
    parser.add_argument("output_dir", type=Path)
    args = parser.parse_args()
    export(args.source_dir, args.output_dir)
