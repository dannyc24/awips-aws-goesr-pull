# GOES-R Ingester

`goesr-ingest` pulls GOES-R ABI Cloud and Moisture Imagery (CMIP) from the
public NOAA AWS Open Data buckets and converts it into the **AWIPS II EDEX
Sectorized CMI (SCMI)** NetCDF format used by the Unidata motherlode/IDD feed.

The conversion is intentionally a *repackaging*, not a recalibration:

* AWS `ABI-L2-CMIP*` files already contain calibrated reflectance / brightness
  temperature in the `CMI` variable with the exact scale factors, offsets,
  fill value, and quality flags used by AWIPS.
* motherlode's `CloudAndMoistureImagery` files are the same pixels rewritten
  with the AWIPS SCMI metadata and packed microradian `x`/`y` coordinates.
* SatPy is not used, so there is no second calibration step to change the
  image exposure.  The output matches motherlode pixel-for-pixel for the
  channels/sectors tested (see `goesr-ingest verify`).

## What it produces

For a GOES-19 CONUS channel 3 input:

```
OR_ABI-L2-CMIPC-M6C03_G19_s20263192306177_e20263192308550_c20263192308592.nc   (AWS)
```

the utility writes:

```
OR_ABI-L2-CMIPC-M6C03_G19_s20263192306170_e20263192306170_c20263192306170.nc   (SCMI)
```

with:

* `Sectorized_CMI` (`int16`, original counts, `_FillValue=-1`, original
  `scale_factor`/`add_offset`)
* `x`/`y` packed as `int16` with `scale_factor`/`add_offset` in microradians
* `fixedgrid_projection` geostationary grid mapping
* AWIPS globals (`product_name`, `satellite_id`, `start_date_time`,
  `product_center_latitude/longitude`, tile geometry, etc.)

## Install

Python 3.10+ is required.

```bash
cd GOES-R-ingester
python3 -m venv .venv
. .venv/bin/activate
pip install -e .
```

If your system does not have `python3-venv`, install the dependencies with
your preferred environment manager or:

```bash
pip install --user netCDF4 numpy pyproj
pip install --user -e .
```

## Quick start

Fetch the last 15 minutes of GOES-19 CONUS channel 3, convert it, and leave the
SCMI files in `./out`:

```bash
goesr-ingest fetch --sector conus --channels 3 --minutes 15 --out ./out
```

Fetch all 16 CONUS channels. The most recent 15 minutes is roughly 1-3 GB
depending on daylight (visible channels are much larger during the day):

```bash
goesr-ingest fetch --sector conus --channels all --minutes 15 --out ./out
```

Run continuously and drop each finished file into EDEX's manual ingest
directory (run this on the EDEX host as a user that can write there):

```bash
sudo -u awips goesr-ingest watch \
  --sector conus \
  --channels 2,3,8,13 \
  --out /awips2/data_store/goesr-scmi \
  --edex-drop /awips2/data_store/ingest
```

Useful commands:

```bash
goesr-ingest fetch --help
goesr-ingest inspect OR_ABI-L2-CMIPC-M6C03_G19_s20263192306177_e20263192308550_c20263192308592.nc
goesr-ingest convert --out ./out raw/*.nc
goesr-ingest verify ./out/OR_ABI-L2-CMIPC-M6C03_G19_s20263192306170_e20263192306170_c20263192306170.nc reference.nc
```

| Command   | Purpose |
|-----------|---------|
| `fetch`   | Convert every matching scan in a time window (one-shot) |
| `watch`   | Poll S3 and convert new scans continuously |
| `convert` | Convert local AWS CMIP files |
| `inspect` | Print metadata and grid layout |
| `verify`  | Compare a converted file with a reference |

`fetch` accepts `--start`/`--end` ISO timestamps for backfills and `--dry-run`
to list what would be downloaded.  If the package is not installed, replace
`goesr-ingest` with `PYTHONPATH=src python3 -m goesr_ingest`.

## Sectors

| `--sector` | AWS bucket prefix | SCMI sector | `product_name` prefix |
|------------|-------------------|-------------|-----------------------|
| `conus`    | `CMIPC`           | `CONUS`     | `ECONUS` / `WCONUS`   |
| `fd`       | `CMIPF`           | `FullDisk`  | `EFD` / `WFD`         |
| `meso1`    | `CMIPM`           | `Mesoscale-1` | `EMESO` / `WMESO`   |
| `meso2`    | `CMIPM`           | `Mesoscale-2` | `EMESO` / `WMESO`   |

The mesoscale bucket prefix is `ABI-L2-CMIPM` for both meso sectors; the
filename still contains `CMIPM1` or `CMIPM2`.  The utility handles that
difference automatically.

GOES-East (`G16`, `G19`) uses the `E*` prefixes; GOES-West (`G17`, `G18`) uses
the `W*` prefixes.  The prefix is selected from the projection longitude.

## EDEX ingest

The output filename matches the goesr decoder's distribution regex
(`OR_ABI`) and its Sectorized CMI product-name pattern
(`GOES-East-Sectors.xml` / `GOES-West-Sectors.xml`).

There are two supported delivery methods:

1. **Manual ingest (no LDM).** `--edex-drop /awips2/data_store/ingest` copies
   each completed file atomically into EDEX's manual endpoint.  EDEX picks it
   up and routes it to the goesr decoder.
2. **LDM.** Write to a directory that your LDM watches and use a `pqact`
   action like:

   ```
   NIMAGE  OR_ABI-L2-CMIP.*\.nc$
       FILE    -close -edex    /awips2/data_store/GOES/CMI/\1
   ```

   The SCMI files also work with the standard Unidata pqact entry because the
   `OR_ABI-L2-CMIP*` filename is preserved.

The EDEX goesr decoder needs the `Sectorized_CMI` description files.  They are
part of current AWIPS/Unidata releases; if yours is missing them, copy the
`Sectorized_CMI` directory from
`Unidata/awips2-goesr` into
`/awips2/edex/data/utility/common_static/base/satellite/goesr/descriptions/`.

CAVE menu path after ingest:

```
Satellite -> GOES East -> East CONUS -> Channel 03
```

### File time fields

The SCMI filename keeps the 14-digit GOES time form, with the tenths digit set
to zero:

```
..._s20263192306170_e20263192306170_c20263192306170.nc
```

The global attribute is the 13-digit form without tenths:

```
start_date_time = "2026319230617"
```

EDEX's filename pattern requires 14 digits for `s`/`e`/`c`; the description
uses the 13-digit global attribute for the data time.

## Troubleshooting

### EDEX logs "No valid records were found in file"

This is the normal result when a **raw AWS** `OR_ABI-L2-CMIP*.nc` file is
dropped directly into `/awips2/data_store/ingest`.  The raw file is valid
NetCDF, but it is not an AWIPS SCMI product:

* it contains `CMI`, not `Sectorized_CMI`;
* it has `dataset_name` / `scene_id`, not `product_name` / `source_scene`;
* its `x`/`y` are radian-scaled floats, not the packed microradian
  coordinates EDEX's `DimensionEnvelopeFactory` reads;
* it lacks `start_date_time`, `bit_depth`, and the SCMI tile globals.

EDEX matches NetCDF files through its GOES-R product descriptions.  If no
description produces a record, the decoder logs `No valid records were found
in file` and the file is discarded.  Convert the AWS file first.

If a converted file still produces the warning, check:

1. `goesr-ingest inspect FILE.nc` reports `format: SCMI` and a `product_name`
   such as `ECONUS-010-B12-M6C03`.
2. The filename has 14-digit `s`/`e`/`c` fields.
3. The `Sectorized_CMI` description directory is installed on that EDEX host.
4. The `product_name` matches a pattern in `GOES-East-Sectors.xml` or
   `GOES-West-Sectors.xml`.
5. `source_scene`, `start_date_time`, `channel_id`, and `bit_depth` are
   present in the converted file.
6. EDEX can read the file (`ncdump -h FILE.nc`).

There is also an optional `GOESCMIDataDescription.xml` for raw CLASS CMIP
files.  It is not part of the AWIPS baseline.  Installing it can ingest raw
AWS `CMI` files into a separate CLASS CMIP product, but it does not populate
the `Sectorized_CMI` menus that motherlode uses.

## Why SatPy looked wrong

SatPy's ABI reader defaults to a calibration mode of its own.  In particular:

* reflectance can be solar-zenith corrected (`reflective_correction`) and is
  often scaled to `0..1` or `0..100` rather than AWIPS's 12-bit packed counts;
* brightness temperature can be written with a different scale/offset than
  the AWIPS enhancement expects;
* resampling to an area can change the grid, pixel spacing, and fill mask.

AWIPS does not apply a generic auto-enhancement to satellite NetCDF data.  It
uses the file's `scale_factor`/`add_offset`, `_FillValue`, and its own
`Sectorized_CMI` enhancement table.  Changing the calibration or packing makes
the displayed image brighter/darker than motherlode even when the underlying
radiance is correct.

This utility keeps the AWS `CMI` payload untouched and only rewrites the
container, so the EDEX enhancement behaves exactly as it does for the Unidata
feed.

## Notes and limitations

* Only ABI Cloud and Moisture Imagery (`ABI-L2-CMIP*`) is handled.  Level 2
  derived products need different EDEX descriptions and are intentionally out
  of scope.
* Tile globals describe the upstream GS tiling.  motherlode sometimes records
  the width of the final partial tile (for example 904 instead of 1024); for a
  stitched sector file EDEX geolocates from the packed `x`/`y` coordinates, so
  the exact tile width is not used for the envelope.
* Full-disk files are written at native size (5424x5424 at 2 km).  Motherlode
  currently serves a half-disk variant for some GOES-19 full-disk products;
  EDEX handles the full native grid fine.
* The utility keeps the raw AWS filename's scan start and sets `e`/`c` to the
  same value in the SCMI filename, matching motherlode.  Use
  `--keep-source-name` if you need to preserve the original AWS `e`/`c`
  timestamps; they are still written in the required 14-digit form.
* The default channel set is `2,3,8,13`.  `--channels all` can be
  bandwidth-heavy.
* `fetch` and `watch` delete the raw AWS file after a successful conversion.
  Use `--keep-raw` to keep a cache under `OUT/raw` (or `--raw-dir`).

## Development

```bash
pip install -e .
python -m unittest discover -s tests -v
```

Without installing, use `PYTHONPATH=src python3 -m unittest discover -s tests -v`
and run the CLI as `PYTHONPATH=src python3 -m goesr_ingest ...`.

The integration comparison used during development is:

```bash
python tests/compare_with_motherlode.py \
  --channel 3 --sector conus
```

It downloads the current motherlode file, finds the same scan in AWS, converts
the AWS file, and compares the data payload, packed coordinates, and key
attributes.  `--sector fd` compares the overlapping full-disk rows because
motherlode currently serves a half-height GOES-19 full-disk sample.
