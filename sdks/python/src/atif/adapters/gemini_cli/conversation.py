"""Rebuild a Gemini CLI conversation from its harness log."""

import logging
from dataclasses import dataclass, field
from typing import Any

from atif.adapters._common._helpers import fallback_id, parse_json_or_jsonl
from atif.adapters.gemini_cli.records import (
    GeminiMessageRecord,
    HistoryPatch,
    MessagePatch,
    MessageRecord,
    MetadataUpdate,
    get_texts,
    is_state_snapshot,
)

logger = logging.getLogger(__name__)


def _upsert_record_values(existing: GeminiMessageRecord, incoming: GeminiMessageRecord) -> None:
    """Update the existing record with the incoming one, except for finished tool calls.

    Gemini can log a finished call again with shortened result by `masking` (0.39 to 0.43),
    or mark it as cancelled due to race condition of Ctrl-C or ESC (0.65+).
    """
    finished_calls = {
        call["id"]: call
        for call in existing.get("toolCalls", [])
        if call["status"] in ("success", "error")
    }
    for call in incoming.get("toolCalls", []):
        if call["id"] in finished_calls:
            call.update(finished_calls[call["id"]])
    existing.update(incoming)


def _is_same_message(old: MessageRecord, new: MessageRecord) -> bool:
    """Check if Gemini logged the same message again, with a new ID.

    The first line is enough. Further down, Gemini can update the date and folders in
    `<session_context>`, but it's still the same message.
    """

    def _get_first_line(record: MessageRecord) -> str:
        return "\n".join(get_texts(record["content"])).split("\n")[0]

    return old["type"] == new["type"] and _get_first_line(old) == _get_first_line(new)


@dataclass
class Message:
    """One message of the conversation, merged from all related records.

    A record is one line of the harness log."""

    record: MessageRecord
    parent_id: str | None
    skip: bool = False


@dataclass
class Conversation:
    """One Gemini CLI session, rebuilt from the records in its harness log file."""

    metadata: MetadataUpdate = field(default_factory=MetadataUpdate)
    messages: dict[str, Message] = field(default_factory=dict)
    active_mids: list[str] = field(default_factory=list)

    def _add_subagent_snapshot(self, updates: list[MessagePatch]) -> None:
        """Add the state snapshot of a compressed subagent as a new message.

        Since 0.63, when Gemini compresses a subagent, it reuses the first two message IDs: it
        overwrites the first prompt with the snapshot, and the first reply with a hardcoded
        `Got it. Thanks for the additional context!`

        Ignoring the update would lose the snapshot and make the next message look like a rewind,
        because message id removal usually comes along. Applying it would lose the first prompt.
        So we keep the prompt, and add the snapshot as its own message.

        Gemini gives the snapshot no ID or time. We hash its text into an ID, so that a repeated
        snapshot is only added once, and use the time of the last log update.
        """

        for update in updates:
            for text in get_texts(update.get("content")):
                if "<state_snapshot>" in text:
                    self.add_record(
                        {
                            "id": fallback_id("state_snapshot", text),
                            "timestamp": self.metadata.get("lastUpdated", ""),
                            "type": "user",
                            "content": text,
                        }
                    )

    def _mark_duplicates(self, remove_ids: list[str]) -> None:
        """Mark messages that Gemini logged a second time as duplicates.

        When Gemini removes messages, it sometimes logs them again with new IDs, by mistake or on
        purpose. The log doesn't say so, so we make a judgement call based on the first message
        after the removed ones:
        1. A state snapshot: a compression. Gemini logs the snapshot, a canned "Got it.", and then
           the kept messages again. Only the snapshot is new, so we mark everything after it.
           Subagents only do this until 0.62, see `_add_subagent_snapshot`.
        2. The first removed message again: the whole conversation is logged again, so we mark all
           of it. Either a compression failed, or the tool outputs got too long (about 80k tokens)
           and Gemini shortened them (until 0.68).
        3. Anything else: nothing is logged again, so we mark nothing. Either a `/rewind` also
           removed `<session_context>` (likely a bug), or Gemini shortened tool outputs and joined
           the first prompt into `<session_context>` (since 0.69).

        If some of these messages are already marked, an earlier patch handled them, e.g. when a
        `/rewind` comes after a compression.

        Example:
        active_mids:  m1 ... m10   |         m11               m12 ... m15
                      removed        state_snapshot(optional)      skip
        """
        removed = [i for i, mid in enumerate(self.active_mids) if mid in remove_ids]
        new_mids = self.active_mids[removed[-1] + 1 :] if removed else []
        new_messages = [self.messages[mid] for mid in new_mids]
        if not new_messages or any(message.skip for message in new_messages):
            return

        first_old = self.messages[self.active_mids[removed[0]]].record
        first_new = new_messages[0].record
        duplicate_messages = []
        if is_state_snapshot(first_new):
            duplicate_messages = new_messages[1:]
        elif _is_same_message(first_old, first_new):
            duplicate_messages = new_messages

        for message in duplicate_messages:
            message.skip = True

    def _remove_active_mids(self, remove_ids: list[str]) -> None:
        self.active_mids = [mid for mid in self.active_mids if mid not in remove_ids]

    def _restore_active_mids(self, restore_ids: set[str]) -> None:
        active = restore_ids.union(self.active_mids)
        self.active_mids = [mid for mid in self.messages if mid in active]

    def add_record(self, record: MessageRecord) -> None:
        message = self.messages.get(record["id"])
        if message is None:
            parent_id = self.active_mids[-1] if self.active_mids else None
            self.messages[record["id"]] = Message(record, parent_id)
            self.active_mids.append(record["id"])
        elif message.record["type"] == "gemini" and record["type"] == "gemini":
            _upsert_record_values(message.record, record)

    def rewind(self, rewind_to: str) -> None:
        start = self.active_mids.index(rewind_to) if rewind_to in self.active_mids else 0
        del self.active_mids[start:]

    def apply_patch(self, patch: HistoryPatch) -> None:
        if "updates" in patch and self.metadata.get("kind") == "subagent":
            self._add_subagent_snapshot(patch["updates"])

        if "removeIds" in patch:
            remove_ids = patch["removeIds"]
            self._mark_duplicates(remove_ids)
            self._remove_active_mids(remove_ids)

        # NOTE: `orderIds` processing is skipped on purpose.
        # Gemini 0.64+ writes it when it resumes a session from 0.38 or older

    def set_messages(self, messages: list[MessageRecord]) -> None:
        """Before the 0.64 `$patch`, `$set.messages` was the old way of replacing messages.

        It lists every message Gemini still remembers. We turn it into a `$patch`, so that both are
        handled in the same way, see `apply_patch`.

        If a message ID is not listed in it anymore, it's treated as an implicit deletion. A later
        list can bring it back, e.g. after a resume within the same minute (until 0.62)

        A listed message can have fewer keys than the one we already have, so we only add the ones
        we have never seen.
        """
        kept = {message["id"] for message in messages}
        self._restore_active_mids(kept)

        for message in messages:
            if message["id"] not in self.messages:
                self.add_record(message)
        self.apply_patch(
            {
                "removeIds": [mid for mid in self.active_mids if mid not in kept],
                "updates": [{"id": m["id"], "content": m["content"]} for m in messages],
            },
        )

    def add_legacy_messages(self, messages: list[MessageRecord]) -> None:
        """Until 0.38, Gemini saved the whole session as one JSON object with all messages in it.

        Gemini rewrote that object after every change, so it only has the final state: rewound
        messages are gone, shortened tool outputs have replaced the original ones, and a
        compression leaves no trace.

        Since 0.39, the first line only has the metadata, and every message has its own line.
        """
        for message in messages:
            self.add_record(message)


# -------- Main Functions --------


def parse_harness_logs(raw_data: bytes) -> list[dict[str, Any]]:
    doc, lines, _ = parse_json_or_jsonl(raw_data)
    return [doc] if doc is not None else lines


def rebuild_conversation(records: list[Any]) -> Conversation:
    """Rebuild the conversation: one final copy of each message, in order."""
    conversation = Conversation()
    for record in records:
        if "id" in record:
            conversation.add_record(record)
        elif "$rewindTo" in record:
            conversation.rewind(record["$rewindTo"])
        elif "$patch" in record:
            conversation.apply_patch(record["$patch"])
        elif "$set" in record:
            conversation.metadata.update(record["$set"])
            if "messages" in record["$set"]:
                conversation.set_messages(record["$set"]["messages"])
        elif "sessionId" in record:
            conversation.metadata.update(record)
            if "messages" in record:
                conversation.add_legacy_messages(record["messages"])
        else:
            logger.warning(f"Uncaught record: {record}")
    return conversation
