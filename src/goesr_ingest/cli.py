"""Command line interface for goesr-ingest."""

from __future__ import annotations

import argparse
import pprint
import sys
from pathlib import Path

from . import __version__, aws, pipeline, products, scmi


def _add_common_source_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--sector",
        choices=sorted(products.SECTORS),
        default="conus",
        help="GOES sector to fetch (default: conus)",
    )
    parser.add_argument(
        "--channels",
        default="2,3,8,13",
        help="ABI channels, e.g. '3', '2,3,8,13', '1-16', or 'all' "
        "(default: 2,3,8,13)",
    )
    parser.add_argument(
        "--satellite",
        choices=sorted(aws.BUCKETS),
        default="G19",
        help="GOES satellite bucket (default: G19)",
    )


def _add_output_args(
    parser: argparse.ArgumentParser,
    *,
    include_raw: bool = True,
    include_keep_raw: bool = True,
) -> None:
    parser.add_argument(
        "--out",
        type=Path,
        default=Path("./goesr-out"),
        help="directory for converted SCMI files (default: ./goesr-out)",
    )
    if include_raw:
        parser.add_argument(
            "--raw-dir",
            type=Path,
            default=None,
            help="cache directory for raw AWS files (default: OUT/raw)",
        )
    if include_keep_raw:
        parser.add_argument(
            "--keep-raw",
            action="store_true",
            help="keep the downloaded AWS file after a successful conversion",
        )
    parser.add_argument(
        "--edex-drop",
        type=Path,
        default=None,
        help="also copy finished files into this EDEX ingest directory, "
        "e.g. /awips2/data_store/ingest",
    )
    parser.add_argument(
        "--keep-source-name",
        action="store_true",
        help="keep the AWS end/creation times in the output filename "
        "(the scan start is still truncated to 14 digits)",
    )


def _add_time_window_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--minutes",
        type=float,
        default=15.0,
        help="look back this many minutes (default: 15)",
    )
    parser.add_argument(
        "--start",
        default=None,
        help="explicit window start (ISO-8601); overrides --minutes",
    )
    parser.add_argument(
        "--end",
        default=None,
        help="explicit window end (ISO-8601; default: now)",
    )


def _build_fetch_parser(subparsers) -> None:
    parser = subparsers.add_parser(
        "fetch",
        help="fetch and convert scans from the last N minutes",
    )
    _add_common_source_args(parser)
    _add_output_args(parser)
    _add_time_window_args(parser)
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="reconvert files even when the output already exists",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="list matching files without downloading or converting",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=120.0,
        help="S3 request timeout in seconds (default: 120)",
    )
    parser.set_defaults(handler=_handle_fetch)


def _build_watch_parser(subparsers) -> None:
    parser = subparsers.add_parser(
        "watch",
        help="continuously poll S3 and convert new scans",
    )
    _add_common_source_args(parser)
    _add_output_args(parser)
    parser.add_argument(
        "--minutes",
        type=float,
        default=15.0,
        help="initial backfill window in minutes (default: 15)",
    )
    parser.add_argument(
        "--poll-seconds",
        type=float,
        default=60.0,
        help="seconds between S3 polls (default: 60)",
    )
    parser.add_argument(
        "--lookback-minutes",
        type=float,
        default=5.0,
        help="overlap between polls to catch late objects (default: 5)",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=120.0,
        help="S3 request timeout in seconds (default: 120)",
    )
    parser.set_defaults(handler=_handle_watch)


def _build_convert_parser(subparsers) -> None:
    parser = subparsers.add_parser(
        "convert",
        help="convert local AWS CMIP files to SCMI",
    )
    parser.add_argument(
        "files",
        nargs="+",
        type=Path,
        help="AWS OR_ABI-L2-CMIP*.nc file(s)",
    )
    _add_output_args(
        parser, include_raw=False, include_keep_raw=False
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="reconvert files even when the output already exists",
    )
    parser.add_argument(
        "--compression-level",
        type=int,
        default=4,
        choices=range(0, 10),
        metavar="0-9",
        help="NetCDF zlib compression level (default: 4)",
    )
    parser.set_defaults(handler=_handle_convert)


def _build_inspect_parser(subparsers) -> None:
    parser = subparsers.add_parser(
        "inspect",
        help="print the metadata and grid layout of a CMIP/SCMI file",
    )
    parser.add_argument("file", type=Path, help="NetCDF file to inspect")
    parser.add_argument(
        "--json",
        action="store_true",
        help="emit JSON instead of a Python-style summary",
    )
    parser.set_defaults(handler=_handle_inspect)


def _build_verify_parser(subparsers) -> None:
    parser = subparsers.add_parser(
        "verify",
        help="compare a produced SCMI file with a reference file",
    )
    parser.add_argument("produced", type=Path, help="converted SCMI file")
    parser.add_argument(
        "reference",
        type=Path,
        help="reference SCMI file, e.g. a motherlode download",
    )
    parser.add_argument(
        "--tolerance",
        type=float,
        default=0.02,
        help="coordinate tolerance in microradians (default: 0.02)",
    )
    parser.set_defaults(handler=_handle_verify)


def _handle_fetch(args: argparse.Namespace) -> int:
    sector = products.SECTORS[args.sector]
    channels = products.parse_channel_list(args.channels)
    start, end = pipeline.resolve_window(
        minutes=args.minutes, start_text=args.start, end_text=args.end
    )
    batch = pipeline.fetch_range(
        satellite=args.satellite,
        sector=sector,
        channels=channels,
        start=start,
        end=end,
        out_dir=args.out,
        raw_dir=args.raw_dir,
        edex_drop=args.edex_drop,
        keep_raw=args.keep_raw,
        overwrite=args.overwrite,
        preserve_source_times=args.keep_source_name,
        timeout=args.timeout,
        dry_run=args.dry_run,
    )
    print(pipeline.summarize(batch))
    for source, message in batch.failures:
        print(f"FAILED {source.name}: {message}", file=sys.stderr)
    return 1 if batch.failures else 0


def _handle_watch(args: argparse.Namespace) -> int:
    sector = products.SECTORS[args.sector]
    channels = products.parse_channel_list(args.channels)
    try:
        pipeline.watch(
            satellite=args.satellite,
            sector=sector,
            channels=channels,
            out_dir=args.out,
            raw_dir=args.raw_dir,
            edex_drop=args.edex_drop,
            initial_minutes=args.minutes,
            lookback_minutes=args.lookback_minutes,
            poll_seconds=args.poll_seconds,
            keep_raw=args.keep_raw,
            preserve_source_times=args.keep_source_name,
            timeout=args.timeout,
        )
    except KeyboardInterrupt:
        print("\nStopped.")
    return 0


def _handle_convert(args: argparse.Namespace) -> int:
    failures = 0
    for path in args.files:
        try:
            result = scmi.convert(
                path,
                args.out,
                edex_drop=args.edex_drop,
                overwrite=args.overwrite,
                preserve_source_times=args.keep_source_name,
                compression_level=args.compression_level,
            )
        except Exception as exc:
            failures += 1
            print(f"FAILED {path}: {exc}", file=sys.stderr)
            continue
        if result.converted:
            print(f"wrote {result.output}")
        else:
            print(f"exists {result.output}")
    return 1 if failures else 0


def _handle_inspect(args: argparse.Namespace) -> int:
    summary = scmi.inspect_file(args.file)
    if args.json:
        import json

        print(json.dumps(summary, indent=2, default=_json_default))
    else:
        pprint.pprint(summary, sort_dicts=False)
    return 0


def _json_default(value):
    if hasattr(value, "item"):
        return value.item()
    return str(value)


def _handle_verify(args: argparse.Namespace) -> int:
    ok, messages = scmi.compare_files(
        args.produced,
        args.reference,
        tolerance=args.tolerance,
    )
    for message in messages:
        print(message)
    print("PASS" if ok else "FAIL")
    return 0 if ok else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="goesr-ingest",
        description=(
            "Fetch NOAA GOES-R ABI Cloud and Moisture Imagery from AWS and "
            "convert it to AWIPS II EDEX Sectorized CMI NetCDF."
        ),
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    _build_fetch_parser(subparsers)
    _build_watch_parser(subparsers)
    _build_convert_parser(subparsers)
    _build_inspect_parser(subparsers)
    _build_verify_parser(subparsers)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.handler(args))
    except KeyboardInterrupt:
        print("\nStopped.")
        return 130
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
