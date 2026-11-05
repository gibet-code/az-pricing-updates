"""Cleanup of owned temporary jobs after successful publication."""

from __future__ import annotations

import os
import shutil
import stat
from collections.abc import Callable
from pathlib import Path
from types import TracebackType


def remove_staging_directory(path: Path) -> None:
    """Remove an owned job, retrying Windows read-only deletion failures once."""
    def retry_readonly(
        function: Callable[[str], object],
        filename: str,
        error_info: tuple[type[BaseException], BaseException, TracebackType],
    ) -> None:
        error = error_info[1]
        if (
            os.name != "nt"
            or not isinstance(error, PermissionError)
            or (function is not os.unlink and function is not os.rmdir)
        ):
            raise error
        entry = os.lstat(filename)
        if (
            not entry.st_file_attributes & stat.FILE_ATTRIBUTE_READONLY
            or stat.S_ISLNK(entry.st_mode)
            or entry.st_reparse_tag == stat.IO_REPARSE_TAG_MOUNT_POINT
        ):
            raise error
        os.chmod(filename, stat.S_IWRITE)
        function(filename)

    shutil.rmtree(path, onerror=retry_readonly)
