"""Limits checked before the standard archive readers allocate metadata."""

from __future__ import annotations

import tarfile
import zipfile
from typing import Any, BinaryIO

from .errors import RestoreError

MAX_TAR_HEADER = 64 * 1024
MAX_TAR_METADATA = 16 * 1024 * 1024
MAX_ZIP_INDEX = 16 * 1024 * 1024
_EXTENDED_TAR_TYPES = {
    tarfile.GNUTYPE_LONGNAME, tarfile.GNUTYPE_LONGLINK,
    tarfile.XHDTYPE, tarfile.XGLTYPE, tarfile.SOLARIS_XHDTYPE,
}


class BoundedTarInfo(tarfile.TarInfo):
    """Bound Python 3.14's eager processing of tar extension headers."""

    def _proc_member(self, archive: tarfile.TarFile) -> tarfile.TarInfo:
        if self.type not in _EXTENDED_TAR_TYPES:
            return super()._proc_member(archive)
        depth = getattr(archive, "_conand_header_depth", 0)
        total = getattr(archive, "_conand_metadata_bytes", 0) + self.size + 512
        if not 0 <= self.size <= MAX_TAR_HEADER or total > MAX_TAR_METADATA or depth >= 8:
            raise RestoreError("archive extension headers exceed metadata limits")
        archive._conand_header_depth = depth + 1
        archive._conand_metadata_bytes = total
        try:
            return super()._proc_member(archive)
        finally:
            archive._conand_header_depth = depth

    def _proc_sparse(self, *_args: Any) -> tarfile.TarInfo:
        raise RestoreError("sparse tar members are unsupported")

    _proc_gnusparse_00 = _proc_sparse
    _proc_gnusparse_01 = _proc_sparse
    _proc_gnusparse_10 = _proc_sparse


def check_zip_index(handle: BinaryIO, max_members: int) -> None:
    # EOCD parsing reads a bounded suffix and understands ZIP64. Check the
    # declared size before ZipFile reads the full central directory into RAM.
    record = zipfile._EndRecData(handle)
    if record is None:
        raise RestoreError("ZIP archive has no valid central directory")
    if record[zipfile._ECD_SIZE] > MAX_ZIP_INDEX or record[zipfile._ECD_ENTRIES_TOTAL] > max_members:
        raise RestoreError("ZIP archive central directory exceeds metadata limits")
    handle.seek(0)
