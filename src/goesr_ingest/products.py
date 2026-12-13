"""GOES-R ABI CMIP filename and AWIPS SCMI product metadata.

The values in this module come from the AWIPS Ground Segment to AWIPS ICD and
from the Unidata ``awips2-goesr`` sector/product description files.  They are
deliberately static: EDEX matches on ``product_name`` and uses the fixed grid
geometry, so these strings need to be exact.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Mapping

UTC = timezone.utc

# Standard ABI band central wavelengths used by AWIPS/motherlode, in microns.
# The values in the AWS ``band_wavelength`` variable are the *measured*
# channel wavelengths (e.g. 0.87 for C03); AWIPS uses the nominal table below.
CENTRAL_WAVELENGTH_UM: Mapping[int, float] = {
    1: 0.47,
    2: 0.64,
    3: 0.865,
    4: 1.378,
    5: 1.61,
    6: 2.25,
    7: 3.9,
    8: 6.19,
    9: 6.95,
    10: 7.34,
    11: 8.5,
    12: 9.61,
    13: 10.35,
    14: 11.2,
    15: 12.3,
    16: 13.3,
}


@dataclass(frozen=True)
class Sector:
    key: str
    product_code: str
    s3_code: str
    scene_id: str
    east_prefix: str
    west_prefix: str
    periodicity: float
    # Title suffix (M6 for CONUS/full disk, empty for mesoscale).
    mode_suffix: str
    # resolution km -> (tile height, tile width).  Mesoscale is computed from
    # the actual grid and therefore has no fixed entry.
    tile_sizes: Mapping[float, tuple[int, int]]

    def prefix(self, longitude: float) -> str:
        return self.west_prefix if longitude < -100.0 else self.east_prefix


SECTORS: Mapping[str, Sector] = {
    "conus": Sector(
        key="conus",
        product_code="C",
        s3_code="C",
        scene_id="CONUS",
        east_prefix="ECONUS",
        west_prefix="WCONUS",
        periodicity=5.0,
        mode_suffix="M6",
        tile_sizes={
            0.5: (2048, 2048),
            1.0: (1024, 1024),
            2.0: (512, 512),
        },
    ),
    "fd": Sector(
        key="fd",
        product_code="F",
        s3_code="F",
        scene_id="FullDisk",
        east_prefix="EFD",
        west_prefix="WFD",
        periodicity=10.0,
        mode_suffix="M6",
        tile_sizes={
            0.5: (5424, 7248),
            1.0: (2712, 3624),
            2.0: (1356, 1812),
        },
    ),
    "meso1": Sector(
        key="meso1",
        product_code="M1",
        s3_code="M",
        scene_id="Mesoscale-1",
        east_prefix="EMESO",
        west_prefix="WMESO",
        periodicity=0.5,
        mode_suffix="",
        tile_sizes={},
    ),
    "meso2": Sector(
        key="meso2",
        product_code="M2",
        s3_code="M",
        scene_id="Mesoscale-2",
        east_prefix="EMESO",
        west_prefix="WMESO",
        periodicity=0.5,
        mode_suffix="",
        tile_sizes={},
    ),
}

SECTOR_BY_CODE: Mapping[str, Sector] = {s.product_code: s for s in SECTORS.values()}

RAW_FILENAME_RE = re.compile(
    r"^OR_ABI-L2-CMIP(?P<code>C|F|M1|M2)-M(?P<mode>\d)C(?P<channel>\d{2})_"
    r"(?P<satellite>G\d{2})_s(?P<start>\d{14})_e(?P<end>\d{14})_c(?P<created>\d{14})\.nc$"
)

# Example SCMI filename produced by motherlode.
SCMI_FILENAME_TEMPLATE = (
    "OR_ABI-L2-CMIP{code}-M{mode}C{channel:02d}_{satellite}_"
    "s{scan}_e{end}_c{created}.nc"
)


@dataclass(frozen=True)
class SourceFile:
    name: str
    satellite: str
    sector: Sector
    mode: int
    channel: int
    scan_start: datetime
    scan_end: datetime
    created: datetime


def parse_scan_time(value: str) -> datetime:
    """Parse the 14-digit ``sYYYYJJJHHMMSSf`` GOES timestamp (UTC)."""
    if len(value) != 14 or not value.isdigit():
        raise ValueError(f"not a 14-digit GOES scan timestamp: {value!r}")
    year = int(value[0:4])
    day_of_year = int(value[4:7])
    hour = int(value[7:9])
    minute = int(value[9:11])
    second = int(value[11:13])
    tenths = int(value[13])
    base = datetime(year, 1, 1, tzinfo=UTC)
    return base + timedelta(
        days=day_of_year - 1,
        hours=hour,
        minutes=minute,
        seconds=second,
        microseconds=tenths * 100_000,
    )


def parse_filename(name: str) -> SourceFile:
    match = RAW_FILENAME_RE.match(name)
    if not match:
        raise ValueError(f"not a GOES ABI L2 CMIP filename: {name!r}")
    sector = SECTOR_BY_CODE[match.group("code")]
    return SourceFile(
        name=name,
        satellite=match.group("satellite"),
        sector=sector,
        mode=int(match.group("mode")),
        channel=int(match.group("channel")),
        scan_start=parse_scan_time(match.group("start")),
        scan_end=parse_scan_time(match.group("end")),
        created=parse_scan_time(match.group("created")),
    )


def scan_time_14(value: datetime) -> str:
    """Format the 14-digit SCMI filename token ``YYYYJJJHHMMSSf``.

    motherlode floors the scan start to the whole second and uses a tenths
    digit of ``0`` in the output filename, so ``...s20263192306177`` (AWS)
    becomes ``...s20263192306170`` (SCMI).
    """
    truncated = value.astimezone(UTC).replace(microsecond=0)
    return truncated.strftime("%Y%j%H%M%S") + "0"


def start_date_time(value: datetime) -> str:
    """Format the SCMI global ``start_date_time`` as ``YYYYJJJHHMMSS``.

    This is the 13-digit form without the tenths digit.  It is a global
    attribute, not the filename token, and the two intentionally differ by one
    character.
    """
    return value.astimezone(UTC).strftime("%Y%j%H%M%S")


def scmi_filename(
    source: SourceFile,
    *,
    preserve_source_times: bool = False,
) -> str:
    """Build the AWIPS SCMI filename for a source file.

    By default motherlode's convention is used: the scan start second (with a
    zero tenths digit) is repeated in all three time fields.  With
    ``preserve_source_times`` the AWS end/creation seconds are kept, still in
    the 14-digit filename form.
    """
    scan = scan_time_14(source.scan_start)
    end = (
        scan_time_14(source.scan_end) if preserve_source_times else scan
    )
    created = (
        scan_time_14(source.created) if preserve_source_times else scan
    )
    return SCMI_FILENAME_TEMPLATE.format(
        code=source.sector.product_code,
        mode=source.mode,
        channel=source.channel,
        satellite=source.satellite,
        scan=scan,
        end=end,
        created=created,
    )


def central_wavelength(channel: int) -> float:
    try:
        return CENTRAL_WAVELENGTH_UM[channel]
    except KeyError as exc:
        raise ValueError(f"unsupported ABI channel: {channel}") from exc


def bit_depth(valid_max: int) -> int:
    return max(1, int(math.ceil(math.log2(valid_max + 1))))


def resolution_code(resolution_km: float) -> str:
    # AWIPS encodes tenths of a kilometre: 0.5 -> 005, 1 -> 010, 2 -> 020.
    return f"{int(round(resolution_km * 10)):03d}"


def resolution_from_step(step_radians: float, satellite_height_m: float) -> float:
    """Estimate the nadir resolution (km) from the fixed-grid spacing."""
    km = abs(step_radians) * satellite_height_m / 1000.0
    for candidate in (0.5, 1.0, 2.0, 4.0, 6.0):
        if abs(km - candidate) <= 0.15:
            return candidate
    # Fall back to the nearest half kilometre.
    return round(km * 2.0) / 2.0


def product_name(
    source: SourceFile,
    *,
    longitude: float,
    resolution_km: float,
    bits: int,
) -> str:
    prefix = source.sector.prefix(longitude)
    return (
        f"{prefix}-{resolution_code(resolution_km)}-B{bits:02d}-"
        f"M{source.mode}C{source.channel:02d}"
    )


def product_title(source: SourceFile, *, longitude: float) -> str:
    prefix = source.sector.prefix(longitude)
    return (
        "Sectorized Cloud and Moisture Imagery for the "
        f"{prefix}{source.sector.mode_suffix} region."
    )


def tile_geometry(
    sector: Sector,
    resolution_km: float,
    rows: int,
    columns: int,
) -> tuple[int, int, int]:
    """Return ``(tile_width, tile_height, number_of_tiles)``.

    Mesoscale sectors are a single tile.  CONUS/full-disk use the AWIPS ICD
    nominal tile sizes; the final row/column tile may be smaller, which is
    normal and is why the tile count is computed from the grid size.
    """
    if sector.key.startswith("meso"):
        return columns, rows, 1

    tile = sector.tile_sizes.get(resolution_km)
    if tile is None:
        # Unknown resolution: use a single tile rather than inventing geometry.
        return columns, rows, 1

    tile_height, tile_width = tile
    n_tiles = math.ceil(columns / tile_width) * math.ceil(rows / tile_height)
    return tile_width, tile_height, n_tiles


def satellite_id(satellite: str) -> str:
    """``G19`` -> ``GOES-19``."""
    if not re.fullmatch(r"G\d{2}", satellite):
        return satellite
    return f"GOES-{satellite[1:]}"


def parse_channel_list(value: str) -> set[int]:
    """Parse ``all``, ``3``, ``2,3,8``, or ``1-16``."""
    text = value.strip().lower()
    if text in {"all", "*"}:
        return set(range(1, 17))

    result: set[int] = set()
    for part in text.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            start_text, end_text = part.split("-", 1)
            start, end = int(start_text), int(end_text)
            if start > end:
                start, end = end, start
            result.update(range(start, end + 1))
        else:
            result.add(int(part))

    invalid = sorted(ch for ch in result if ch < 1 or ch > 16)
    if invalid:
        raise ValueError(f"ABI channels must be 1-16, got {invalid}")
    return result
