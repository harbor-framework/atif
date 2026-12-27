from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any, BinaryIO, ClassVar

from atif._version import __version__
from atif.adapters.antigravity_cli.parser import looks_like_antigravity_cli
from atif.adapters.discovery import existing_locations, walk_session_files
from atif.adapters.gemini_cli.translator import translate_gemini_cli_to_atif_events
from atif.adapters.protocol import (
    ADAPTER_EXTENSION_NAMESPACE,
    AdapterInfo,
    ConvertOptions,
    ConvertResult,
    SessionRef,
)
from atif.adapters.streams import write_event_stream


class GeminiCliAdapter:
    format: ClassVar[str] = "gemini-cli"
    default_locations: ClassVar[tuple[str, ...]] = ("~/.gemini/tmp",)

    info: ClassVar[AdapterInfo] = AdapterInfo(
        format="gemini-cli",
        label="Gemini CLI",
        version=__version__,
        description="Gemini CLI chat session logs.",
        source="builtin",
        capabilities=("import",),
    )

    def discover(self, root: Path | None = None) -> Iterator[SessionRef]:
        """Find main sessions in `chats/`, and subagent logs in `chats/<main session ID>/`."""
        for location in existing_locations([str(root)] if root else self.default_locations):
            for ref in walk_session_files(location, self.format):
                folder = Path(ref.path or "").parent
                if folder.name == "chats":
                    yield ref
                elif folder.parent.name == "chats":
                    yield replace(ref, parent_session_id=folder.name)

    def detect(self, sample: bytes, *, filename: str | None = None) -> bool:
        # NOTE: Every Gemini CLI log starts with a record that has both keys.
        # Peek instead of parse to avoid sample being cut off.
        start = sample[:1000]
        has_both_keys = b'"sessionId"' in start and b'"projectHash"' in start
        # NOTE: Legacy Antigravity logs those keys too, but its adapter can claim it by file path.
        return has_both_keys and not looks_like_antigravity_cli(sample, filename=filename)

    def iter_events(
        self, stream: BinaryIO, *, options: ConvertOptions | None = None
    ) -> Iterator[dict[str, Any]]:
        opts = options or ConvertOptions()
        raw = stream.read()
        yield from translate_gemini_cli_to_atif_events(
            raw,
            filename=opts.filename or "",
            session_id=opts.session_id or "",
            trajectory_id=opts.trajectory_id or "",
        )

    def import_stream(
        self,
        source: BinaryIO,
        destination: BinaryIO,
        *,
        options: ConvertOptions | None = None,
    ) -> ConvertResult:
        return write_event_stream(
            destination,
            self.iter_events(source, options=options),
            options=options,
            meta_extensions={
                ADAPTER_EXTENSION_NAMESPACE: {
                    "name": self.info.format,
                    "version": self.info.version,
                }
            },
        )


__all__ = ["GeminiCliAdapter"]
