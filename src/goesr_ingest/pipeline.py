"""Fetch and continuous-watch orchestration for GOES-R CMIP -> SCMI."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Iterable

from . import aws, products, scmi

UTC = timezone.utc
Log = Callable[[str], None]


@dataclass
class BatchResult:
    processed: list[scmi.ConversionResult] = field(default_factory=list)
    skipped: list[scmi.ConversionResult] = field(default_factory=list)
    failures: list[tuple[products.SourceFile, str]] = field(default_factory=list)

    @property
    def total_seen(self) -> int:
        return len(self.processed) + len(self.skipped) + len(self.failures)


def parse_timestamp(value: str) -> datetime:
    """Parse an ISO-8601 timestamp, defaulting to UTC when no zone is given."""
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"not an ISO-8601 timestamp: {value!r}") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _output_name(
    source: products.SourceFile, preserve_source_times: bool
) -> str:
    return scmi.scmi_filename(
        source, preserve_source_times=preserve_source_times
    )


def fetch_range(
    *,
    satellite: str,
    sector: products.Sector,
    channels: Iterable[int],
    start: datetime,
    end: datetime,
    out_dir: str | Path,
    raw_dir: str | Path | None = None,
    edex_drop: str | Path | None = None,
    keep_raw: bool = False,
    overwrite: bool = False,
    preserve_source_times: bool = False,
    compression_level: int = 4,
    timeout: float = 120.0,
    dry_run: bool = False,
    log: Log = print,
) -> BatchResult:
    """Find and convert every matching CMIP scan whose start is in the window."""
    out_dir = Path(out_dir)
    raw_dir = Path(raw_dir) if raw_dir is not None else out_dir / "raw"
    channels = set(channels)
    result = BatchResult()

    start = start.astimezone(UTC)
    end = end.astimezone(UTC)
    if end < start:
        raise ValueError("end time is before start time")

    log(
        f"Searching {satellite} {sector.key} channels "
        f"{','.join(str(ch) for ch in sorted(channels))} "
        f"from {start.isoformat()} to {end.isoformat()}"
    )
    sources = aws.list_cmip(
        satellite,
        sector,
        start,
        end,
        channels,
        timeout=timeout,
    )
    log(f"Found {len(sources)} scan/channel file(s)")

    if dry_run:
        for source in sources:
            log(
                f"  {source.name} -> "
                f"{_output_name(source, preserve_source_times)}"
            )
        return result

    bucket = aws.bucket_for(satellite)
    total = len(sources)
    for index, source in enumerate(sources, start=1):
        output_name = _output_name(source, preserve_source_times)
        output_path = out_dir / output_name
        prefix = f"[{index}/{total}] C{source.channel:02d} {source.scan_start.isoformat()}"

        if output_path.exists() and not overwrite:
            if edex_drop is not None:
                try:
                    scmi.copy_to_edex(output_path, edex_drop)
                except OSError as exc:
                    result.failures.append(
                        (source, f"could not copy existing output to EDEX: {exc}")
                    )
                    log(f"{prefix} existing output, EDEX copy failed: {exc}")
                    continue
            result.skipped.append(
                scmi.ConversionResult(
                    raw_dir / source.name, output_path, source, False
                )
            )
            log(f"{prefix} already converted, skipping")
            continue

        raw_path = raw_dir / source.name
        try:
            if not raw_path.exists() or raw_path.stat().st_size == 0:
                log(f"{prefix} downloading {source.name}")
                aws.download_object(
                    bucket,
                    aws.key_for(source),
                    raw_path,
                    timeout=timeout,
                )
            else:
                log(f"{prefix} using cached {source.name}")

            conversion = scmi.convert(
                raw_path,
                out_dir,
                edex_drop=edex_drop,
                overwrite=overwrite,
                preserve_source_times=preserve_source_times,
                compression_level=compression_level,
            )
            result.processed.append(conversion)
            log(f"{prefix} wrote {conversion.output.name}")
        except Exception as exc:  # keep the batch going on per-file failures
            result.failures.append((source, str(exc)))
            log(f"{prefix} FAILED: {exc}")
            continue

        if not keep_raw:
            try:
                raw_path.unlink()
            except FileNotFoundError:
                pass

    return result


def watch(
    *,
    satellite: str,
    sector: products.Sector,
    channels: Iterable[int],
    out_dir: str | Path,
    raw_dir: str | Path | None = None,
    edex_drop: str | Path | None = None,
    initial_minutes: float = 15.0,
    lookback_minutes: float = 5.0,
    poll_seconds: float = 60.0,
    keep_raw: bool = False,
    preserve_source_times: bool = False,
    compression_level: int = 4,
    timeout: float = 120.0,
    log: Log = print,
    stop_event=None,
) -> None:
    """Poll S3 forever, converting new scans as they appear.

    ``initial_minutes`` controls the first backfill window.  On later polls a
    ``lookback_minutes`` overlap is re-listed, so objects that appear a little
    late are still picked up; already-converted outputs are skipped.
    """
    start = datetime.now(UTC) - timedelta(minutes=initial_minutes)
    log(
        f"Watching {satellite} {sector.key} every {poll_seconds:g}s "
        f"(initial backfill {initial_minutes:g} minute(s), "
        f"lookback {lookback_minutes:g} minute(s))"
    )

    while True:
        if stop_event is not None and stop_event.is_set():
            return

        end = datetime.now(UTC)
        try:
            batch = fetch_range(
                satellite=satellite,
                sector=sector,
                channels=channels,
                start=start,
                end=end,
                out_dir=out_dir,
                raw_dir=raw_dir,
                edex_drop=edex_drop,
                keep_raw=keep_raw,
                overwrite=False,
                preserve_source_times=preserve_source_times,
                compression_level=compression_level,
                timeout=timeout,
                log=log,
            )
            if batch.failures:
                log(f"Batch finished with {len(batch.failures)} failure(s)")
        except Exception as exc:
            log(f"Poll failed: {exc}")

        # Start the next window slightly before this poll ended so files that
        # arrived while the batch was running are not missed.
        start = end - timedelta(minutes=lookback_minutes)

        if stop_event is not None:
            if stop_event.wait(poll_seconds):
                return
        else:
            time.sleep(poll_seconds)


def summarize(batch: BatchResult) -> str:
    return (
        f"converted={len(batch.processed)} skipped={len(batch.skipped)} "
        f"failed={len(batch.failures)}"
    )


def parse_channels(value: str) -> set[int]:
    return products.parse_channel_list(value)


def resolve_window(
    *,
    minutes: float,
    start_text: str | None,
    end_text: str | None,
    now: datetime | None = None,
) -> tuple[datetime, datetime]:
    now = (now or datetime.now(UTC)).astimezone(UTC)
    end = parse_timestamp(end_text) if end_text else now
    if start_text:
        start = parse_timestamp(start_text)
    else:
        start = end - timedelta(minutes=minutes)
    return start, end
