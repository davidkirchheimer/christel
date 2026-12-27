"""The MCP server, unchanged except that every extraction attempt is also written to a file.

A filed document only names the models that read it. To measure how much their answers vary,
the runner also needs what they read, how sure they were and what they flagged.
"""

import json
import os
from pathlib import Path

from christel import mcp_server
from christel.extraction import Extractor

TRACE = Path(os.environ["CHRISTEL_TRACE_FILE"])


def _log(entry: dict) -> None:
    with open(TRACE, "a", encoding="utf-8") as file:
        file.write(json.dumps(entry, ensure_ascii=False) + "\n")


_attempt = Extractor.attempt


def _traced(self, pdf, tier, want_text):
    _log({"started": tier})
    result = _attempt(self, pdf, tier, want_text)
    _log({name: value for name, value in result.items() if name != "pages"})
    return result


Extractor.attempt = _traced

if __name__ == "__main__":
    mcp_server.main()
