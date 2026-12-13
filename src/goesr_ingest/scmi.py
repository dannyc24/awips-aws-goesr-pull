"""Convert NOAA GOES-R ABI CMIP NetCDF into AWIPS II EDEX SCMI NetCDF.

The AWS ``ABI-L2-CMIP*`` products already carry calibrated imagery in the
``CMI`` variable with the scale factor, offset, fill value, and valid range
used by AWIPS.  motherlode/IDD ``CloudAndMoistureImagery`` files are those same
pixels repackaged with the AWIPS "Sectorized CMI" metadata.  This module does
exactly that repackaging; it never recalibrates or resamples the imagery.

The one non-obvious requirement is that ``x`` and ``y`` must be stored as
packed ``int16`` coordinates.  EDEX's ``DimensionEnvelopeFactory`` reads the
raw coordinate integers plus ``scale_factor``/``add_offset`` to rebuild the
sector envelope, so writing unpacked floating point coordinates produces an
ingestable file that cannot be geolocated.
"""

from __future__ import annotations

import math
import os
import shutil
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path

import netCDF4
import numpy as np
from pyproj import CRS, Transformer

from . import products

UTC = timezone.utc
EPOCH = datetime(2017, 1, 1, tzinfo=UTC)
ICD_VERSION = (
    "GROUND SEGMENT (GS) TO ADVANCED WEATHER INTERACTIVE PROCESSING SYSTEM "
    "(AWIPS) INTERFACE CONTROL DOCUMENT (ICD) Revision B"
)
COORDINATE_UNITS = "microradian"


@dataclass(frozen=True)
class ConversionResult:
    source: Path
    output: Path
    source_file: products.SourceFile
    converted: bool

    @property
    def name(self) -> str:
        return self.output.name


def _attribute(variable: netCDF4.Variable, name: str, default=None):
    try:
        return variable.getncattr(name)
    except AttributeError:
        return default


def _raw_values(variable: netCDF4.Variable) -> np.ndarray:
    variable.set_auto_maskandscale(False)
    values = variable[:]
    if np.ma.isMaskedArray(values):
        values = values.filled(getattr(variable, "_FillValue", 0))
    return np.asarray(values)


def _resolution_km(source: netCDF4.Dataset, satellite_height: float) -> float:
    """Return the nadir resolution in km from the fixed grid spacing."""
    for name in ("x", "y"):
        variable = source.variables.get(name)
        if variable is None:
            continue
        step = abs(float(variable.scale_factor))
        if step > 0:
            return products.resolution_from_step(step, satellite_height)
    raise ValueError("source file has no usable x/y coordinate scale")


def _coordinate_encoding(
    source: netCDF4.Dataset,
    name: str,
) -> tuple[float, float, int]:
    """Return ``(first_urad, step_urad, length)`` for an x/y variable."""
    variable = source.variables[name]
    raw = _raw_values(variable)
    if raw.size == 0:
        raise ValueError(f"source {name} coordinate is empty")
    scale_rad = float(variable.scale_factor)
    offset_rad = float(variable.add_offset)
    first_urad = (float(raw[0]) * scale_rad + offset_rad) * 1.0e6
    step_urad = scale_rad * 1.0e6
    return first_urad, step_urad, int(raw.size)


@lru_cache(maxsize=16)
def _geos_transformer(
    height: float,
    longitude: float,
    semi_major: float,
    semi_minor: float,
) -> Transformer:
    crs = CRS.from_proj4(
        "+proj=geos"
        f" +h={height!r}"
        f" +lon_0={longitude!r}"
        " +sweep=x"
        f" +a={semi_major!r}"
        f" +b={semi_minor!r}"
        " +units=m +no_defs"
    )
    return Transformer.from_crs(crs, "EPSG:4326", always_xy=True)


def _product_center(
    *,
    height: float,
    longitude: float,
    semi_major: float,
    semi_minor: float,
    x_first: float,
    x_step: float,
    columns: int,
    y_first: float,
    y_step: float,
    rows: int,
) -> tuple[float, float]:
    """Return ``(latitude, longitude)`` at the center of the fixed grid."""
    x_urad = x_first + x_step * (columns - 1) / 2.0
    y_urad = y_first + y_step * (rows - 1) / 2.0
    x_m = x_urad * 1.0e-6 * height
    y_m = y_urad * 1.0e-6 * height
    transformer = _geos_transformer(
        float(height), float(longitude), float(semi_major), float(semi_minor)
    )
    lon, lat = transformer.transform(x_m, y_m)
    if not (math.isfinite(lat) and math.isfinite(lon)):
        return 0.0, float(longitude)
    return float(lat), float(lon)


def _central_wavelength(channel: int) -> float:
    return products.central_wavelength(channel)


def _is_reflective(channel: int) -> bool:
    return channel <= 6


def _data_metadata(channel: int) -> tuple[str, str]:
    if _is_reflective(channel):
        return "toa_bidirectional_reflectance", "1"
    return "brightness_temperature", "kelvin"


def _scan_seconds(scan_start: datetime) -> int:
    truncated = scan_start.astimezone(UTC).replace(microsecond=0)
    return int((truncated - EPOCH).total_seconds())


def scmi_filename(
    source: products.SourceFile,
    *,
    preserve_source_times: bool = False,
) -> str:
    """Build the AWIPS SCMI filename for a source file."""
    return products.scmi_filename(
        source, preserve_source_times=preserve_source_times
    )


def convert(
    source_path: str | os.PathLike[str],
    out_dir: str | os.PathLike[str],
    *,
    edex_drop: str | os.PathLike[str] | None = None,
    overwrite: bool = False,
    preserve_source_times: bool = False,
    compression_level: int = 4,
) -> ConversionResult:
    """Convert one AWS CMIP file into an EDEX-ready SCMI file.

    The output is written atomically.  If ``edex_drop`` is given the finished
    file is also copied atomically into that directory (normally
    ``/awips2/data_store/ingest``).
    """
    source_path = Path(source_path)
    out_dir = Path(out_dir)
    source_file = products.parse_filename(source_path.name)

    output_name = scmi_filename(
        source_file, preserve_source_times=preserve_source_times
    )
    output_path = out_dir / output_name

    if output_path.exists() and not overwrite:
        if edex_drop is not None:
            copy_to_edex(output_path, edex_drop)
        return ConversionResult(source_path, output_path, source_file, False)

    out_dir.mkdir(parents=True, exist_ok=True)
    temp_path = out_dir / f".{output_name}.{os.getpid()}.tmp"

    try:
        _write_scmi(
            source_path,
            temp_path,
            source_file,
            compression_level=compression_level,
        )
        os.replace(temp_path, output_path)
    except BaseException:
        try:
            temp_path.unlink()
        except FileNotFoundError:
            pass
        raise

    if edex_drop is not None:
        copy_to_edex(output_path, edex_drop)

    return ConversionResult(source_path, output_path, source_file, True)


def _write_scmi(
    source_path: Path,
    output_path: Path,
    source_file: products.SourceFile,
    *,
    compression_level: int,
) -> None:
    with netCDF4.Dataset(source_path, "r") as src:
        if "CMI" not in src.variables:
            raise ValueError(
                f"{source_path.name} is not an ABI CMIP file (no CMI variable)"
            )

        projection = src.variables["goes_imager_projection"]
        height = float(projection.perspective_point_height)
        semi_major = float(projection.semi_major_axis)
        semi_minor = float(projection.semi_minor_axis)
        longitude = float(projection.longitude_of_projection_origin)
        latitude_origin = float(
            _attribute(projection, "latitude_of_projection_origin", 0.0)
        )
        sweep = str(_attribute(projection, "sweep_angle_axis", "x"))

        x_first, x_step, columns = _coordinate_encoding(src, "x")
        y_first, y_step, rows = _coordinate_encoding(src, "y")

        cmi = src.variables["CMI"]
        if tuple(cmi.shape) != (rows, columns):
            raise ValueError(
                f"{source_path.name}: CMI shape {cmi.shape} does not match "
                f"x/y length ({rows}, {columns})"
            )

        scale_factor = float(cmi.scale_factor)
        add_offset = float(cmi.add_offset)
        fill_value = int(_attribute(cmi, "_FillValue", -1))
        valid_range = _attribute(cmi, "valid_range", None)
        if valid_range is not None:
            valid_min = int(np.min(valid_range))
            valid_max = int(np.max(valid_range))
        else:
            valid_min = 0
            valid_max = 16383 if source_file.channel == 7 else 4095

        resolution_km = _resolution_km(src, height)
        bits = products.bit_depth(valid_max)
        product_name = products.product_name(
            source_file,
            longitude=longitude,
            resolution_km=resolution_km,
            bits=bits,
        )
        title = products.product_title(source_file, longitude=longitude)
        center_lat, center_lon = _product_center(
            height=height,
            longitude=longitude,
            semi_major=semi_major,
            semi_minor=semi_minor,
            x_first=x_first,
            x_step=x_step,
            columns=columns,
            y_first=y_first,
            y_step=y_step,
            rows=rows,
        )
        tile_width, tile_height, tile_count = products.tile_geometry(
            source_file.sector, resolution_km, rows, columns
        )
        standard_name, units = _data_metadata(source_file.channel)

        with netCDF4.Dataset(output_path, "w", format="NETCDF4") as dst:
            dst.createDimension("y", rows)
            dst.createDimension("x", columns)

            time_var = dst.createVariable("time", "i4")
            time_var.units = "seconds since 2017-01-01"
            time_var.standard_name = "time"
            time_var.long_name = (
                "The start date / time that the satellite began capturing "
                "the scene"
            )
            time_var.axis = "T"
            time_var.calendar = "standard"
            time_var.assignValue(_scan_seconds(source_file.scan_start))

            x_var = dst.createVariable("x", "i2", ("x",))
            x_var.scale_factor = x_step
            x_var.add_offset = x_first
            x_var.units = COORDINATE_UNITS
            x_var.standard_name = "projection_x_coordinate"
            # The attributes are in microradians, but the stored values are
            # the 0..N-1 indices EDEX expects.  Disable netCDF4's automatic
            # packing so the assignment below is not scaled.
            x_var.set_auto_maskandscale(False)
            x_var[:] = np.arange(columns, dtype=np.int16)

            y_var = dst.createVariable("y", "i2", ("y",))
            y_var.scale_factor = y_step
            y_var.add_offset = y_first
            y_var.units = COORDINATE_UNITS
            y_var.standard_name = "projection_y_coordinate"
            y_var.set_auto_maskandscale(False)
            y_var[:] = np.arange(rows, dtype=np.int16)

            grid = dst.createVariable("fixedgrid_projection", "i4")
            grid.grid_mapping_name = "geostationary"
            grid.latitude_of_projection_origin = latitude_origin
            grid.longitude_of_projection_origin = longitude
            grid.perspective_point_height = height
            grid.semi_major_axis = semi_major
            grid.semi_minor_axis = semi_minor
            grid.sweep_angle_axis = sweep

            chunk_rows = max(1, min(tile_height, rows))
            chunk_cols = max(1, min(tile_width, columns))
            data_var = dst.createVariable(
                "Sectorized_CMI",
                "i2",
                ("y", "x"),
                zlib=True,
                complevel=compression_level,
                shuffle=True,
                fill_value=np.int16(fill_value),
                chunksizes=(chunk_rows, chunk_cols),
            )
            data_var.add_offset = add_offset
            data_var.scale_factor = scale_factor
            data_var.valid_min = valid_min
            data_var.valid_max = valid_max
            data_var.percent_good_pixel_qf = 1.0
            data_var.percent_conditionally_usable_pixel_qf = 0.0
            data_var.percent_out_of_range_pixel_qf = 0.0
            data_var.percent_no_value_pixel_qf = 0.0
            data_var.percent_focal_plane_temperature_threshold_exceeded_qf = 0.0
            data_var.maximum_focal_plane_temperature = 0.0
            data_var.standard_name = standard_name
            data_var.units = units
            data_var.grid_mapping = "fixedgrid_projection"
            data_var.coordinates = "time y x"
            # As with x/y, the data are already packed int16 counts.  Without
            # this netCDF4 would repack the counts as physical values using
            # scale_factor/add_offset and overflow the int16 range.
            data_var.set_auto_maskandscale(False)

            # Copy in row blocks so full-disk 0.5 km scenes do not require the
            # whole image in memory twice.
            cmi.set_auto_maskandscale(False)
            block_rows = max(1, min(chunk_rows, 2048))
            for row_start in range(0, rows, block_rows):
                row_stop = min(rows, row_start + block_rows)
                block = cmi[row_start:row_stop, :]
                if np.ma.isMaskedArray(block):
                    block = block.filled(fill_value)
                data_var[row_start:row_stop, :] = np.asarray(block, dtype=np.int16)

            _write_globals(
                dst,
                source_file=source_file,
                bits=bits,
                resolution_km=resolution_km,
                product_name=product_name,
                title=title,
                center_lat=center_lat,
                center_lon=center_lon,
                height=height,
                longitude=longitude,
                tile_width=tile_width,
                tile_height=tile_height,
                tile_count=tile_count,
                rows=rows,
                columns=columns,
            )


def _write_globals(
    dataset: netCDF4.Dataset,
    *,
    source_file: products.SourceFile,
    bits: int,
    resolution_km: float,
    product_name: str,
    title: str,
    center_lat: float,
    center_lon: float,
    height: float,
    longitude: float,
    tile_width: int,
    tile_height: int,
    tile_count: int,
    rows: int,
    columns: int,
) -> None:
    dataset.Conventions = "CF-1.6"
    dataset.ICD_version = ICD_VERSION
    dataset.abi_mode = source_file.mode
    dataset.bit_depth = bits
    dataset.central_wavelength = _central_wavelength(source_file.channel)
    dataset.channel_id = source_file.channel
    dataset.number_product_tiles = tile_count
    dataset.periodicity = source_file.sector.periodicity
    dataset.pixel_x_size = resolution_km
    dataset.pixel_y_size = resolution_km
    dataset.product_center_latitude = center_lat
    dataset.product_center_longitude = center_lon
    dataset.product_columns = columns
    dataset.product_name = product_name
    dataset.product_rows = rows
    dataset.product_tile_height = tile_height
    dataset.product_tile_width = tile_width
    dataset.product_tiles_received = tile_count
    dataset.production_cluster = "L1 Green"
    dataset.production_location = "GCCS"
    dataset.projection = "Fixed Grid"
    dataset.request_spatial_resolution = resolution_km
    dataset.satellite_altitude = height
    dataset.satellite_id = products.satellite_id(source_file.satellite)
    dataset.satellite_latitude = 0.0
    dataset.satellite_longitude = longitude
    dataset.source_scene = source_file.sector.scene_id
    dataset.source_spatial_resolution = resolution_km
    dataset.start_date_time = products.start_date_time(source_file.scan_start)
    dataset.title = title


def copy_to_edex(path: str | os.PathLike[str], drop_dir: str | os.PathLike[str]) -> Path:
    """Atomically copy ``path`` into an EDEX manual-ingest directory."""
    path = Path(path)
    drop_dir = Path(drop_dir)
    drop_dir.mkdir(parents=True, exist_ok=True)
    destination = drop_dir / path.name
    if destination.exists() and destination.stat().st_size == path.stat().st_size:
        return destination

    temp = drop_dir / f".{path.name}.{os.getpid()}.part"
    try:
        shutil.copyfile(path, temp)
        os.replace(temp, destination)
    except BaseException:
        try:
            temp.unlink()
        except FileNotFoundError:
            pass
        raise
    return destination


def inspect_file(path: str | os.PathLike[str]) -> dict[str, object]:
    """Return a summary of an AWS CMIP or AWIPS SCMI file."""
    path = Path(path)
    with netCDF4.Dataset(path, "r") as dataset:
        scene = dataset.getncattr("source_scene") if "source_scene" in dataset.ncattrs() else dataset.getncattr("scene_id") if "scene_id" in dataset.ncattrs() else None
        kind = "SCMI" if "Sectorized_CMI" in dataset.variables else "AWS CMIP"
        data = dataset.variables.get("Sectorized_CMI")
        if data is None:
            data = dataset.variables.get("CMI")
        summary: dict[str, object] = {
            "path": str(path),
            "format": kind,
            "dimensions": {name: len(dim) for name, dim in dataset.dimensions.items()},
            "globals": {name: dataset.getncattr(name) for name in dataset.ncattrs()},
            "scene": scene,
            "product_name": (
                dataset.getncattr("product_name")
                if "product_name" in dataset.ncattrs()
                else None
            ),
            "variables": {},
        }
        if data is not None:
            summary["variables"]["data"] = {
                "name": data.name,
                "shape": tuple(data.shape),
                "dtype": str(data.dtype),
                "scale_factor": float(data.scale_factor),
                "add_offset": float(data.add_offset),
                "fill_value": _attribute(data, "_FillValue", None),
            }
        for name in ("x", "y"):
            variable = dataset.variables.get(name)
            if variable is None:
                continue
            raw = _raw_values(variable)
            summary["variables"][name] = {
                "length": int(raw.size),
                "first_raw": int(raw[0]),
                "last_raw": int(raw[-1]),
                "scale_factor": float(variable.scale_factor),
                "add_offset": float(variable.add_offset),
                "units": str(_attribute(variable, "units", "")),
            }
        return summary


def compare_files(
    produced: str | os.PathLike[str],
    reference: str | os.PathLike[str],
    *,
    tolerance: float = 2.0e-2,
) -> tuple[bool, list[str]]:
    """Compare two CMIP/SCMI files.

    Returns ``(ok, messages)``.  Data is compared as raw counts when the
    packing matches; otherwise the physical values are compared.  Coordinates
    are compared after converting both files to microradians, so the AWS
    ``rad`` layout and the SCMI ``microradian`` layout can be cross-checked.
    """
    produced = Path(produced)
    reference = Path(reference)
    problems: list[str] = []
    notes: list[str] = []

    with netCDF4.Dataset(produced, "r") as lhs, netCDF4.Dataset(reference, "r") as rhs:
        lhs_data = lhs.variables.get("Sectorized_CMI")
        if lhs_data is None:
            lhs_data = lhs.variables.get("CMI")
        rhs_data = rhs.variables.get("Sectorized_CMI")
        if rhs_data is None:
            rhs_data = rhs.variables.get("CMI")
        if lhs_data is None or rhs_data is None:
            return False, ["one or both files have no CMI/Sectorized_CMI variable"]

        if tuple(lhs_data.shape) != tuple(rhs_data.shape):
            problems.append(
                f"data shape differs: produced {lhs_data.shape}, "
                f"reference {rhs_data.shape}"
            )
        else:
            lhs_raw = _raw_values(lhs_data)
            rhs_raw = _raw_values(rhs_data)
            lhs_scale = float(lhs_data.scale_factor)
            lhs_offset = float(lhs_data.add_offset)
            rhs_scale = float(rhs_data.scale_factor)
            rhs_offset = float(rhs_data.add_offset)
            if (
                math.isclose(lhs_scale, rhs_scale, rel_tol=1e-9)
                and math.isclose(lhs_offset, rhs_offset, rel_tol=1e-12, abs_tol=1e-9)
            ):
                unequal = lhs_raw != rhs_raw
                count = int(np.count_nonzero(unequal))
                if count:
                    delta = lhs_raw.astype(np.int64) - rhs_raw.astype(np.int64)
                    problems.append(
                        f"raw counts differ at {count} pixel(s); "
                        f"max absolute difference {int(np.max(np.abs(delta)))}"
                    )
                else:
                    notes.append(f"data counts identical ({lhs_raw.size} pixels)")
            else:
                lhs_phys = lhs_raw.astype(np.float64) * lhs_scale + lhs_offset
                rhs_phys = rhs_raw.astype(np.float64) * rhs_scale + rhs_offset
                delta = np.abs(lhs_phys - rhs_phys)
                worst = float(np.nanmax(delta))
                if worst > tolerance:
                    problems.append(
                        "physical values differ; "
                        f"max absolute difference {worst:g} "
                        f"(scale {lhs_scale:g}/{rhs_scale:g}, "
                        f"offset {lhs_offset:g}/{rhs_offset:g})"
                    )
                else:
                    notes.append(f"physical values match (max delta {worst:g})")

        for name in ("x", "y"):
            lhs_var = lhs.variables.get(name)
            rhs_var = rhs.variables.get(name)
            if lhs_var is None or rhs_var is None:
                problems.append(f"{name} coordinate is missing in one file")
                continue
            lhs_raw = _raw_values(lhs_var)
            rhs_raw = _raw_values(rhs_var)
            if lhs_raw.size != rhs_raw.size:
                problems.append(
                    f"{name} length differs: {lhs_raw.size} vs {rhs_raw.size}"
                )
                continue
            lhs_urad = (
                lhs_raw.astype(np.float64) * float(lhs_var.scale_factor)
                + float(lhs_var.add_offset)
            )
            rhs_urad = (
                rhs_raw.astype(np.float64) * float(rhs_var.scale_factor)
                + float(rhs_var.add_offset)
            )
            if str(_attribute(lhs_var, "units", "")).lower().startswith("micro"):
                pass
            else:
                lhs_urad *= 1.0e6
            if str(_attribute(rhs_var, "units", "")).lower().startswith("micro"):
                pass
            else:
                rhs_urad *= 1.0e6
            worst = float(np.max(np.abs(lhs_urad - rhs_urad)))
            if worst > tolerance:
                problems.append(
                    f"{name} physical coordinates differ by up to {worst:g} microradian"
                )
            else:
                notes.append(f"{name} coordinates match (max delta {worst:g} microradian)")

        if "Sectorized_CMI" in lhs.variables and "product_name" in lhs.ncattrs():
            for attr in (
                "product_name",
                "channel_id",
                "bit_depth",
                "central_wavelength",
                "satellite_id",
                "source_scene",
                "start_date_time",
                "pixel_x_size",
                "pixel_y_size",
                "product_rows",
                "product_columns",
                "number_product_tiles",
                "product_center_latitude",
                "product_center_longitude",
            ):
                if attr not in rhs.ncattrs():
                    continue
                lhs_value = lhs.getncattr(attr)
                rhs_value = rhs.getncattr(attr)
                numeric = (int, float, np.integer, np.floating)
                if isinstance(lhs_value, numeric) and isinstance(
                    rhs_value, numeric
                ):
                    if not math.isclose(
                        float(lhs_value),
                        float(rhs_value),
                        rel_tol=1e-6,
                        abs_tol=1e-4,
                    ):
                        problems.append(f"global {attr}: {lhs_value!r} != {rhs_value!r}")
                elif lhs_value != rhs_value:
                    problems.append(f"global {attr}: {lhs_value!r} != {rhs_value!r}")

    return not problems, problems + notes
