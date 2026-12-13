"""Convert NOAA GOES-R ABI CMIP files into AWIPS II EDEX SCMI NetCDF."""

from __future__ import annotations

__version__ = "0.1.0"

from .products import (  # noqa: E402
    SECTORS,
    SourceFile,
    parse_channel_list,
    parse_filename,
)
from .scmi import (  # noqa: E402
    ConversionResult,
    compare_files,
    convert,
    copy_to_edex,
    inspect_file,
    scmi_filename,
)

__all__ = [
    "ConversionResult",
    "SECTORS",
    "SourceFile",
    "__version__",
    "compare_files",
    "convert",
    "copy_to_edex",
    "inspect_file",
    "parse_channel_list",
    "parse_filename",
    "scmi_filename",
]
