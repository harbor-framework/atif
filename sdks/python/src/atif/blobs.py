"""Streaming blob store protocol and helper for content-addressed ATIF blobs."""

from __future__ import annotations

from typing import TYPE_CHECKING, BinaryIO, Protocol, runtime_checkable

if TYPE_CHECKING:
    from atif.v2.models import BlobReference


@runtime_checkable
class BlobStore(Protocol):
    """Streaming protocol for storing and opening content-addressed ATIF blobs."""

    def put(
        self,
        data: bytes | BinaryIO,
        media_type: str,
        *,
        filename: str | None = None,
    ) -> BlobReference:
        """Store ``data`` under ``media_type`` and return its :class:`BlobReference`."""
        ...

    def open(self, ref: BlobReference) -> BinaryIO:
        """Open a readable binary stream for ``ref``."""
        ...


def read_blob(store: BlobStore, ref: BlobReference) -> bytes:
    """Read the full byte payload of ``ref`` from ``store`` using a context manager."""
    with store.open(ref) as stream:
        return stream.read()


__all__ = [
    "BlobStore",
    "read_blob",
]
