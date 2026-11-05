"""Shared streaming conversion and transactional publication for billing CSVs."""

from __future__ import annotations

import argparse
import csv
import ctypes
import glob
import logging
import os
import shutil
import sys
from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from time import perf_counter
from typing import Literal
from uuid import uuid4

import pandas as pd
import pyarrow as pa
import pyarrow.csv as pacsv
import pyarrow.parquet as pq

from core.commons import resolve_column_name
from scripts._staging_cleanup import remove_staging_directory


OutputType = Literal["auto", "file", "directory"]
ContractType = Literal["ea", "mca"]
_NULL_VALUES = ["", "null", "NaN", "nan"]
_COMPRESSIONS = ("snappy", "zstd", "gzip", "brotli", "lz4", "none")
# Arrow's background CSV I/O can queue multiple blocks even in single-threaded mode.
DEFAULT_BLOCK_SIZE_MB = 4


@dataclass(frozen=True)
class ConvertedFile:
    """A published Parquet file and the CSVs contributing its rows."""

    path: Path
    row_count: int
    source_files: tuple[Path, ...]


@dataclass(frozen=True)
class ConversionResult:
    """Published absolute paths, contract type and validated row counts."""

    output_path: Path
    output_type: Literal["file", "directory"]
    contract_type: ContractType
    files: tuple[ConvertedFile, ...]

    @property
    def total_rows(self) -> int:
        return sum(file.row_count for file in self.files)


@dataclass(frozen=True)
class ContractSchema:
    marker: str
    dtypes: Mapping[str, object]
    synonyms: dict[str, list[str]]
    date_formats: tuple[str, ...]


@dataclass(frozen=True)
class _Source:
    path: Path
    relative_path: Path
    contract: ContractType
    schema: pa.Schema
    keys: tuple[str, ...]
    date_formats: tuple[str, ...]

    @property
    def relative_output(self) -> Path:
        return self.relative_path.with_suffix(".parquet")


def _absolute(path: str | Path) -> Path:
    if isinstance(path, str) and not path:
        raise ValueError("Input and output paths must not be empty")
    return Path(os.path.abspath(path))


def _require_new(path: Path) -> None:
    if os.path.lexists(path):
        raise FileExistsError(f"Output destination already exists: '{path}'; choose a new destination")


def _resolve_sources(input_path: str | Path) -> tuple[tuple[Path, ...], Path]:
    path = _absolute(input_path)
    if path.is_file():
        sources = [path]
        root = path.parent
    elif path.is_dir():
        root = path
        sources = []

        def fail(error: OSError) -> None:
            raise error

        for directory, subdirectories, filenames in os.walk(root, onerror=fail):
            subdirectories[:] = [name for name in subdirectories if name.casefold() != ".tmp"]
            sources.extend(Path(directory) / name for name in filenames if Path(name).suffix.casefold() == ".csv")
    elif glob.has_magic(str(path)):
        root = path
        while glob.has_magic(str(root)):
            root = root.parent
        sources = [
            _absolute(name) for name in glob.glob(str(path), recursive=True)
            if Path(name).is_file()
            and Path(name).suffix.casefold() == ".csv"
            and ".tmp" not in {part.casefold() for part in _absolute(name).relative_to(root).parts[:-1]}
        ]
    else:
        raise FileNotFoundError(f"CSV input does not exist: '{path}'")
    if not sources:
        raise ValueError(f"No CSV files found for '{path}'")
    if any(source.suffix.casefold() != ".csv" for source in sources):
        raise ValueError("Converters accept CSV input only")
    return tuple(sorted(set(sources), key=lambda source: (str(source).casefold(), str(source)))), root


def _read_header(path: Path) -> list[str]:
    try:
        with path.open(encoding="utf-8-sig", newline="") as handle:
            header = next(csv.reader(handle, strict=True), [])
    except csv.Error as exc:
        raise ValueError(f"Cannot read CSV header in '{path}': {exc}") from exc
    if not header or any(not name.strip() for name in header):
        raise ValueError(f"Missing or empty CSV header in '{path}'")
    if len({name.casefold() for name in header}) != len(header):
        raise ValueError(f"Duplicate or ambiguous CSV column names in '{path}'")
    return header


def _arrow_type(dtype: object) -> pa.DataType:
    if isinstance(dtype, str):
        if dtype == "parse_date":
            return pa.timestamp("us")
        if dtype == "str":
            return pa.string()
        if dtype == "category":
            return pa.dictionary(pa.int32(), pa.string())
    if isinstance(dtype, pd.Float64Dtype):
        return pa.float64()
    raise ValueError(f"Unsupported loader dtype: {dtype!r}")


def _inspect_source(path: Path, root: Path, schemas: Mapping[ContractType, ContractSchema]) -> _Source:
    relative = path.relative_to(root)
    header = _read_header(path)
    names = {name.casefold() for name in header}
    detected = [contract for contract, schema in schemas.items() if schema.marker.casefold() in names]
    if not detected:
        detected = [
            contract for contract, schema in schemas.items()
            if resolve_column_name(schema.marker, header, schema.synonyms) is not None
        ]
    if len(detected) != 1:
        markers = ", ".join(schema.marker for schema in schemas.values())
        raise ValueError(f"Cannot determine EA/MCA contract for '{path}'; expected exactly one marker: {markers}")
    contract = detected[0]
    definition = schemas[contract]
    fields: list[pa.Field] = []
    keys: list[str] = []
    unknown: list[str] = []
    for name in header:
        canonical = resolve_column_name(name, list(definition.dtypes), definition.synonyms)
        key = (canonical or name).casefold()
        if key in keys:
            raise ValueError(f"Ambiguous columns resolving to '{canonical or name}' in '{path}'")
        keys.append(key)
        if canonical is None:
            unknown.append(name)
            dtype = pa.string()
        else:
            dtype = _arrow_type(definition.dtypes[canonical])
        fields.append(pa.field(name, dtype))
    if unknown:
        logging.warning("Unknown columns in '%s' preserved as strings: %s", relative, ", ".join(unknown))
    return _Source(
        path, relative,
        contract, pa.schema(fields), tuple(keys), definition.date_formats,
    )


def _publish_new(source: Path, output: Path) -> None:
    _require_new(output)
    if os.name == "nt":
        os.rename(source, output)
    elif source.is_file():
        os.link(source, output)
        source.unlink()
    else:
        # POSIX rename alone can replace a concurrently created empty directory.
        library = ctypes.CDLL(None, use_errno=True)
        if sys.platform == "linux":
            rename = getattr(library, "renameat2", None)
            if rename is None:
                raise OSError("Atomic no-replace directory publication requires renameat2 support")
            rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
            rename.restype = ctypes.c_int
            result = rename(-100, os.fsencode(source), -100, os.fsencode(output), 1)
        elif sys.platform == "darwin":
            rename = getattr(library, "renamex_np", None)
            if rename is None:
                raise OSError("Atomic no-replace directory publication requires renamex_np support")
            rename.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
            rename.restype = ctypes.c_int
            result = rename(os.fsencode(source), os.fsencode(output), 4)
        else:
            raise OSError(f"Atomic no-replace directory publication is unsupported on {sys.platform}")
        if result != 0:
            error = ctypes.get_errno()
            raise OSError(error, os.strerror(error), str(output))


@contextmanager
def _staging(output: Path, directory: bool) -> Generator[Path, None, None]:
    _require_new(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    root = output.parent / ".tmp"
    if root.is_symlink():
        raise ValueError(f"Temporary staging directory must not be a link: '{root}'")
    root.mkdir(exist_ok=True)
    job = root / f"{output.name}.{uuid4().hex}.part"
    job.mkdir()
    completed = False
    probe_target = output.parent / f".{output.name}.{uuid4().hex}.probe"
    probe_published = False
    try:
        probe = job / "probe"
        if directory:
            probe.mkdir()
            (probe / "write-check").write_bytes(b"0")
            (probe / "write-check").unlink()
        else:
            probe.write_bytes(b"0")
        _publish_new(probe, probe_target)
        probe_published = True
        if directory:
            remove_staging_directory(probe_target)
        else:
            probe_target.unlink()
        probe_published = False
        yield job
        completed = True
    finally:
        if probe_published:
            try:
                if directory:
                    remove_staging_directory(probe_target)
                else:
                    probe_target.unlink()
            except OSError as exc:
                logging.warning("Cannot remove temporary access-check '%s': %s", probe_target, exc)
        if completed:
            try:
                remove_staging_directory(job)
            except OSError as exc:
                raise OSError(f"Output published, but temporary files could not be removed from '{job}': {exc}") from exc
        else:
            logging.warning("Conversion not completed; temporary files retained at %s", job)


def _validate_parquet(path: Path, schema: pa.Schema, rows: int) -> None:
    with pq.ParquetFile(path) as file:
        if not file.schema_arrow.equals(schema) or file.metadata.num_rows != rows:
            raise ValueError(f"Parquet schema/row-count validation failed for '{path}'")
        decoded = 0
        for group in range(file.metadata.num_row_groups):
            for batch in file.iter_batches(batch_size=65_536, row_groups=[group], use_threads=False):
                decoded += batch.num_rows
        if decoded != rows:
            raise ValueError(f"Parquet readback row-count validation failed for '{path}'")


def _write_parquet(
    sources: Sequence[_Source], output: Path, block_bytes: int,
    row_group_size: int, compression: str | None,
) -> int:
    schema = sources[0].schema
    keys = sources[0].keys
    buffered: list[pa.RecordBatch] = []
    buffered_rows = buffered_bytes = total_rows = 0
    output.parent.mkdir(parents=True, exist_ok=True)

    with pq.ParquetWriter(output, schema, compression=compression) as writer:
        def flush() -> None:
            nonlocal buffered_rows, buffered_bytes
            if not buffered:
                return
            table = pa.Table.from_batches(buffered, schema=schema)
            free = shutil.disk_usage(output.parent).free
            if table.nbytes > free:
                raise OSError(f"Not enough disk space for the next Parquet row group: need {table.nbytes} bytes, available {free}")
            writer.write_table(table, row_group_size=row_group_size)
            buffered.clear()
            buffered_rows = buffered_bytes = 0

        for source in sources:
            logging.info("Converting CSV %s", source.relative_path)
            # Parse strings first; categorical dictionaries must cover only bounded chunks.
            types = {
                field.name: pa.string() if pa.types.is_dictionary(field.type) else field.type
                for field in source.schema
            }
            options = pacsv.ConvertOptions(
                column_types=types, timestamp_parsers=list(source.date_formats),
                null_values=_NULL_VALUES, strings_can_be_null=True,
            )
            try:
                with pacsv.open_csv(
                    source.path, read_options=pacsv.ReadOptions(block_size=block_bytes, use_threads=False),
                    parse_options=pacsv.ParseOptions(newlines_in_values=True),
                    convert_options=options,
                ) as reader:
                    if reader.schema.names != source.schema.names:
                        raise ValueError(f"CSV header changed during conversion: '{source.path}'")
                    indices = [source.keys.index(key) for key in keys]
                    for batch in reader:
                        ordered = pa.RecordBatch.from_arrays(
                            [batch.column(index) for index in indices], names=schema.names,
                        )
                        offset = 0
                        while offset < ordered.num_rows:
                            count = min(row_group_size, ordered.num_rows - offset)
                            part = ordered.slice(offset, count)
                            while count > 1 and part.nbytes > block_bytes:
                                count = max(1, count // 2)
                                part = ordered.slice(offset, count)
                            if buffered and (
                                buffered_rows + count > row_group_size
                                or buffered_bytes + part.nbytes > block_bytes
                            ):
                                flush()
                            part = part.cast(schema)
                            buffered.append(part)
                            buffered_rows += count
                            buffered_bytes += part.nbytes
                            total_rows += count
                            offset += count
                            if buffered_rows >= row_group_size or buffered_bytes >= block_bytes:
                                flush()
            except (pa.ArrowInvalid, pa.ArrowNotImplementedError) as exc:
                raise ValueError(f"Cannot convert CSV '{source.path}': {exc}") from exc
        flush()
    _validate_parquet(output, schema, total_rows)
    return total_rows


def convert_csvs(
    input_path: str | Path, output_path: str | Path,
    schemas: Mapping[ContractType, ContractSchema], *,
    output_type: OutputType = "auto", block_size_mb: int = DEFAULT_BLOCK_SIZE_MB,
    row_group_size: int = 1_000_000, compression: str | None = "snappy",
) -> ConversionResult:
    for name, value in (("block_size_mb", block_size_mb), ("row_group_size", row_group_size)):
        if type(value) is not int or value <= 0:
            raise ValueError(f"{name} must be a positive integer")
    if output_type not in ("auto", "file", "directory"):
        raise ValueError("output_type must be auto, file or directory")
    if compression == "none":
        compression = None
    if compression is not None and (compression not in _COMPRESSIONS or not pa.Codec.is_available(compression)):
        raise ValueError(f"Unsupported or unavailable Parquet compression: {compression}")
    output = _absolute(output_path)
    mode: Literal["file", "directory"] = (
        "file" if output_type == "auto" and output.suffix.casefold() == ".parquet"
        else "directory" if output_type == "auto" else output_type
    )
    if mode == "file" and output.suffix.casefold() != ".parquet":
        raise ValueError("File output must have a .parquet extension")
    if output.name.casefold() == ".tmp":
        raise ValueError("Output name .tmp is reserved for temporary staging; choose another destination")
    _require_new(output)
    paths, root = _resolve_sources(input_path)
    sources = tuple(_inspect_source(path, root, schemas) for path in paths)
    if any(source.contract != sources[0].contract for source in sources):
        raise ValueError("Cannot convert mixed EA and MCA inputs in one operation")
    if mode == "file":
        reference = dict(zip(sources[0].keys, sources[0].schema.types))
        for source in sources[1:]:
            if dict(zip(source.keys, source.schema.types)) != reference:
                raise ValueError(f"Column schema mismatch in '{source.path}'")
    else:
        relative = [str(source.relative_output).casefold() for source in sources]
        relative_set = set(relative)
        if len(relative_set) != len(relative):
            raise ValueError("Input filenames collide after conversion to .parquet")
        for name in relative:
            if any(str(parent).casefold() in relative_set for parent in Path(name).parents):
                raise ValueError("Input filenames create a file/directory output collision")
    started = perf_counter()
    results: list[ConvertedFile] = []
    with _staging(output, mode == "directory") as job:
        contents = job / ("contents" if mode == "directory" else "contents.parquet")
        if mode == "file":
            rows = _write_parquet(sources, contents, block_size_mb * 1024**2, row_group_size, compression)
            results.append(ConvertedFile(output, rows, paths))
        else:
            contents.mkdir()
            for source in sources:
                rows = _write_parquet(
                    (source,), contents / source.relative_output,
                    block_size_mb * 1024**2, row_group_size, compression,
                )
                results.append(ConvertedFile(output / source.relative_output, rows, (source.path,)))
        _publish_new(contents, output)
    result = ConversionResult(output, mode, sources[0].contract, tuple(results))
    logging.info("Converted %d Parquet file(s), %d row(s) to %s in %.1fs", len(results), result.total_rows, output, perf_counter() - started)
    return result


def conversion_main(
    convert: Callable[..., ConversionResult], description: str, argv: list[str] | None,
) -> int:
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("input", help="CSV file, recursive CSV directory, or glob.")
    parser.add_argument("output", help="New .parquet file or new directory; must not exist.")
    parser.add_argument("--output-type", choices=("auto", "file", "directory"), default="auto",
                        help="Auto: .parquet destination combines inputs; otherwise one file per CSV in a directory.")
    parser.add_argument("--block-size-mb", type=int, default=DEFAULT_BLOCK_SIZE_MB,
                        help=f"CSV block and buffered row-group byte budget in MiB (default: {DEFAULT_BLOCK_SIZE_MB}).")
    parser.add_argument("--row-group-size", type=int, default=1_000_000,
                        help="Maximum rows per row group; byte budget may flush earlier (default: 1000000).")
    parser.add_argument("--compression", choices=_COMPRESSIONS, default="snappy")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO, format="%(levelname)s: %(message)s")
    try:
        convert(args.input, args.output, output_type=args.output_type, block_size_mb=args.block_size_mb,
                row_group_size=args.row_group_size, compression=args.compression)
    except KeyboardInterrupt:
        logging.warning("Conversion interrupted; source CSVs have not been removed")
        return 130
    except (OSError, ValueError, pa.ArrowException) as exc:
        logging.error("%s", exc)
        return 1
    return 0
