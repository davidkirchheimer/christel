"""The MCP server with a scripted model and a scripted mail server, for `live_run.py --fake`. No Claude, no mail.

The model's answers come from a file: checksum of the scan -> what the model reads. A mail is written to a folder
instead of being sent. Everything between is christel's own code.
"""

import hashlib
import json
import os
from pathlib import Path

from christel import extraction, insurer_email
from tests.acceptance import traced_server

ANSWERS = Path(os.environ["CHRISTEL_FAKE_ANSWERS"])
MAILS = Path(os.environ["CHRISTEL_FAKE_MAILS"])


class ScriptedModel:
    def complete(self, *, model, system, prompt, pdf, schema):
        answer = json.loads(ANSWERS.read_text(encoding="utf-8"))[hashlib.sha256(pdf).hexdigest()]
        if "pages" not in schema["properties"]:
            answer.pop("pages")
        return extraction.ModelReply(answer, models=(model,))


def keep(message, settings):
    MAILS.mkdir(exist_ok=True)
    (MAILS / f"{len(list(MAILS.iterdir())) + 1}.eml").write_bytes(message.as_bytes())


extraction.default_client = ScriptedModel
insurer_email.smtp_send = keep

if __name__ == "__main__":
    traced_server.mcp_server.main()
