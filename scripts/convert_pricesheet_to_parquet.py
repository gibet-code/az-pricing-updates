"""Stream price-sheet CSVs into a new Parquet file or directory.

Run as ``python -m scripts.convert_pricesheet_to_parquet INPUT OUTPUT`` or import
``convert_pricesheet_to_parquet``. A .parquet output combines inputs; other paths
produce one Parquet per CSV. Neither mode removes source CSVs or deduplicates.
"""

from __future__ import annotations

import sys
from pathlib import Path

if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core import pricesheet
from scripts._parquet_conversion import (
    DEFAULT_BLOCK_SIZE_MB,
    ContractSchema,
    ConversionResult,
    ConvertedFile,
    OutputType,
    conversion_main,
    convert_csvs,
)

__all__ = ["convert_pricesheet_to_parquet", "ConversionResult", "ConvertedFile", "main"]


def convert_pricesheet_to_parquet(
    input_path: str | Path,
    output_path: str | Path,
    block_size_mb: int = DEFAULT_BLOCK_SIZE_MB,
    row_group_size: int = 1_000_000,
    compression: str | None = "snappy",
    *,
    output_type: OutputType = "auto",
) -> ConversionResult:
    """Convert CSVs without analysis transformations, returning published paths.

    ``output_type`` is auto/file/directory. File mode requires .parquet and
    combines rows; directory mode preserves relative CSV paths. Loader schemas
    supply types and date formats. Inputs are never removed. Existing outputs
    raise FileExistsError; invalid data/options raise ValueError; I/O failures
    raise OSError. Failed jobs are retained under the output parent's .tmp.
    """
    schemas = {
        "ea": ContractSchema(
            pricesheet._PRICESHEET_EA_MARKER, pricesheet.EA_COLUMN_DTYPES,
            pricesheet.EA_COLUMN_SYNONYMS, (pricesheet.EA_DATE_FORMAT,),
        ),
        "mca": ContractSchema(
            pricesheet._PRICESHEET_MCA_MARKER, pricesheet.MCA_COLUMN_DTYPES,
            pricesheet.MCA_COLUMN_SYNONYMS, pricesheet.MCA_DATE_FORMATS,
        ),
    }
    return convert_csvs(
        input_path, output_path, schemas, output_type=output_type,
        block_size_mb=block_size_mb, row_group_size=row_group_size, compression=compression,
    )


def main(argv: list[str] | None = None) -> int:
    return conversion_main(convert_pricesheet_to_parquet, "Stream price-sheet CSVs to Parquet.", argv)


if __name__ == "__main__":
    sys.exit(main())
