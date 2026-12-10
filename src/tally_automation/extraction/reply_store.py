"""AI replies already received for a document that has not finished extracting.

A long statement takes one request per page. If a limit (or anything else) fails the document midway,
reprocessing reuses the replies kept here and asks the AI only for the rest. Only replies that passed
validation are kept, and all of them are removed once the document's extraction has been saved.

A reply is reused only for exactly the same request (model, prompts, schema, page text). Keeping is a
convenience: a file that cannot be written or read is logged and ignored, never failing the extraction.
The files hold document content, so they live in the data directory with the uploads.
"""

from __future__ import annotations

import hashlib
import json
import logging
import shutil
from dataclasses import asdict
from pathlib import Path
from typing import Any

from tally_automation.extraction.llm import LlmResponse

logger = logging.getLogger(__name__)


class ReplyStore:
    def __init__(self, directory: Path) -> None:
        self.directory = directory

    @staticmethod
    def key(*parts: Any) -> str:
        text = json.dumps(parts, sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(text.encode("utf-8")).hexdigest()

    def _path(self, key: str) -> Path:
        return self.directory / f"{key}.json"

    def has(self, key: str) -> bool:
        return self._path(key).is_file()

    def count(self) -> int:
        return len(list(self.directory.glob("*.json")))

    def get(self, key: str) -> LlmResponse | None:
        if not self.has(key):
            return None
        try:
            return LlmResponse(**json.loads(self._path(key).read_text(encoding="utf-8")))
        except (OSError, ValueError, TypeError):
            logger.warning("a kept AI reply could not be read; asking again", exc_info=True)
            return None

    def put(self, key: str, response: LlmResponse) -> None:
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            partial = self._path(key).with_suffix(".tmp")
            partial.write_text(json.dumps(asdict(response)), encoding="utf-8")
            partial.replace(self._path(key))        # never leaves a half-written reply behind
        except OSError:
            logger.warning("an AI reply could not be kept", exc_info=True)

    def clear(self) -> None:
        shutil.rmtree(self.directory, ignore_errors=True)
