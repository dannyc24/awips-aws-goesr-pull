"""Minimal S3 client for the public NOAA GOES Open Data buckets.

Only the ListObjectsV2 and GetObject operations are needed, so this module uses
``urllib`` from the standard library rather than adding boto3 as a dependency.
"""

from __future__ import annotations

import os
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Iterator

from .products import Sector, SourceFile, parse_filename

UTC = timezone.utc
AWS_ENDPOINT = "https://{bucket}.s3.amazonaws.com/"
USER_AGENT = "goesr-ingest/0.1 (+https://www.noaa.gov/)"

BUCKETS = {
    "G16": "noaa-goes16",
    "G17": "noaa-goes17",
    "G18": "noaa-goes18",
    "G19": "noaa-goes19",
}


@dataclass(frozen=True)
class S3Object:
    key: str
    size: int
    last_modified: datetime


def bucket_for(satellite: str) -> str:
    try:
        return BUCKETS[satellite.upper()]
    except KeyError as exc:
        raise ValueError(
            f"unsupported satellite {satellite!r}; expected one of {sorted(BUCKETS)}"
        ) from exc


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _child_text(element: ET.Element, name: str) -> str | None:
    for child in element:
        if _local_name(child.tag) == name:
            return child.text
    return None


def list_objects(
    bucket: str,
    prefix: str,
    *,
    timeout: float = 60.0,
) -> Iterator[S3Object]:
    """Yield every object under ``prefix``, following continuation tokens."""
    token: str | None = None
    while True:
        params = {
            "list-type": "2",
            "prefix": prefix,
            "max-keys": "1000",
        }
        if token:
            params["continuation-token"] = token

        url = AWS_ENDPOINT.format(bucket=bucket) + "?" + urllib.parse.urlencode(params)
        request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(request, timeout=timeout) as response:
            payload = response.read()

        root = ET.fromstring(payload)
        for element in root:
            if _local_name(element.tag) != "Contents":
                continue
            key = _child_text(element, "Key")
            if not key:
                continue
            size_text = _child_text(element, "Size") or "0"
            modified_text = _child_text(element, "LastModified") or ""
            try:
                modified = datetime.fromisoformat(modified_text.replace("Z", "+00:00"))
            except ValueError:
                modified = datetime.min.replace(tzinfo=UTC)
            yield S3Object(key=key, size=int(size_text), last_modified=modified)

        truncated = (_child_text(root, "IsTruncated") or "").lower() == "true"
        if not truncated:
            return
        token = _child_text(root, "NextContinuationToken")
        if not token:
            return


def iter_hour_prefixes(
    s3_code: str,
    start: datetime,
    end: datetime,
) -> Iterator[str]:
    current = start.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
    last = end.astimezone(UTC)
    while current <= last:
        yield (
            f"ABI-L2-CMIP{s3_code}/"
            f"{current.year:04d}/{current.timetuple().tm_yday:03d}/{current.hour:02d}/"
        )
        current += timedelta(hours=1)


def list_cmip(
    satellite: str,
    sector: Sector,
    start: datetime,
    end: datetime,
    channels: Iterable[int],
    *,
    timeout: float = 60.0,
) -> list[SourceFile]:
    """Find CMIP objects for ``sector`` whose scan start is in the window."""
    wanted_channels = set(channels)
    bucket = bucket_for(satellite)
    seen: set[str] = set()
    found: list[SourceFile] = []

    for prefix in iter_hour_prefixes(sector.s3_code, start, end):
        for obj in list_objects(bucket, prefix, timeout=timeout):
            name = obj.key.rsplit("/", 1)[-1]
            if name in seen:
                continue
            seen.add(name)
            try:
                source = parse_filename(name)
            except ValueError:
                continue
            if source.satellite != satellite:
                continue
            if source.sector.key != sector.key:
                continue
            if source.channel not in wanted_channels:
                continue
            if not (start <= source.scan_start <= end):
                continue
            found.append(source)

    found.sort(key=lambda item: (item.scan_start, item.channel))
    return found


def object_url(bucket: str, key: str) -> str:
    # Quote each path segment, but keep the slashes.
    quoted = urllib.parse.quote(key, safe="/")
    return AWS_ENDPOINT.format(bucket=bucket) + quoted


def key_for(source: SourceFile) -> str:
    """Return the S3 key for a parsed CMIP filename."""
    start = source.scan_start.astimezone(UTC)
    return (
        f"ABI-L2-CMIP{source.sector.s3_code}/"
        f"{start.year:04d}/{start.timetuple().tm_yday:03d}/{start.hour:02d}/"
        f"{source.name}"
    )


def download_object(
    bucket: str,
    key: str,
    destination: Path,
    *,
    timeout: float = 120.0,
    retries: int = 3,
) -> Path:
    """Download ``key`` atomically to ``destination``."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    temp = destination.with_name(destination.name + ".part")

    for attempt in range(1, retries + 1):
        try:
            request = urllib.request.Request(
                object_url(bucket, key),
                headers={"User-Agent": USER_AGENT},
            )
            with urllib.request.urlopen(request, timeout=timeout) as response:
                expected = response.headers.get("Content-Length")
                with temp.open("wb") as handle:
                    while True:
                        block = response.read(1024 * 1024)
                        if not block:
                            break
                        handle.write(block)
                    handle.flush()
                    os.fsync(handle.fileno())

            actual = temp.stat().st_size
            if expected is not None and actual != int(expected):
                raise IOError(
                    f"short download for {key}: got {actual} bytes, "
                    f"expected {expected}"
                )
            os.replace(temp, destination)
            return destination
        except (urllib.error.URLError, OSError, IOError) as exc:
            try:
                temp.unlink()
            except FileNotFoundError:
                pass
            if attempt >= retries:
                raise
            delay = min(30.0, 2.0 ** attempt)
            time.sleep(delay)
            _ = exc

    raise AssertionError("unreachable")
