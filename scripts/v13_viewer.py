"""Read the active site-state release in Parcel History Studio."""
from pathlib import Path
from tempfile import TemporaryDirectory

import duckdb


def prepare_search(release: Path):
    """Build search from the eligible PINs. The former review sample is never a roster."""
    inputs = release / "inputs"
    with TemporaryDirectory(dir=inputs) as scratch, duckdb.connect(
        config={"threads": 1, "memory_limit": "650MB", "temp_directory": scratch,
                "preserve_insertion_order": "false"}
    ) as db:
        catalog = (inputs / "catalog.duckdb").as_posix().replace("'", "''")
        db.execute(f"ATTACH '{catalog}' AS county (READ_ONLY)")
        db.read_parquet(str(inputs / "plots.parquet")).create_view("eligible")
        # Choose the most recent property address per PIN within the study period.
        # Include plots with no recorded address for direct plot ID and PIN searches.
        db.execute("""
            CREATE TEMP TABLE latest AS
            SELECT _pin10 AS pin10,
                   arg_min(prop_address_full, (-_year_parsed, prop_address_full)) AS address
            FROM county.addresses SEMI JOIN (SELECT unnest(member_pins) AS wanted FROM eligible)
                ON _pin10 = wanted
            WHERE _year_parsed BETWEEN 2010 AND 2025 AND nullif(trim(prop_address_full),'') IS NOT NULL
            GROUP BY _pin10
        """)
        result = db.sql("""
            WITH members AS (
                SELECT plot_id, unnest(member_pins) AS pin10 FROM eligible
            ), by_plot AS (
                SELECT plot_id, string_agg(DISTINCT address, ' / ' ORDER BY address) AS address
                FROM members JOIN latest USING(pin10) GROUP BY plot_id
            )
            SELECT plot_id, array_to_string(member_pins, ' | ') AS member_pins,
                   len(member_pins) AS member_count, coalesce(address,'') AS address, in_paper
            FROM eligible LEFT JOIN by_plot USING(plot_id)
            ORDER BY plot_id
        """)
        result.write_parquet(str(inputs / "search.parquet"), compression="zstd", row_group_size=16384)
