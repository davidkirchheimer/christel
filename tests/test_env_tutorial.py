"""The template in ENV_TUTORIAL.md must name exactly the settings that christel reads."""

import re
from pathlib import Path

from dotenv import dotenv_values

from christel.models import Addressee

ROOT = Path(__file__).resolve().parents[1]
TUTORIAL = (ROOT / "ENV_TUTORIAL.md").read_text(encoding="utf-8")
TEMPLATE = TUTORIAL.split("```dotenv\n")[1].split("```")[0]
NO_LONGER_USED = "CHRISTEL_HEALTH_INSURER_EMAIL"


def test_the_template_has_every_setting_and_no_values(tmp_path):
    (tmp_path / "copied").write_text(TEMPLATE, encoding="utf-8")
    copied = dotenv_values(tmp_path / "copied")
    assert set(copied.values()) == {""}
    code = (ROOT / "src/christel/config.py").read_text(encoding="utf-8")
    read = set(re.findall(r'(?:_optional_env|_require_env|_address|_text_for_mail)\("([A-Z_]+)"\)', code)) - {NO_LONGER_USED}
    for person in Addressee:
        read |= {f"{person.name}_FULL_NAME", f"INSURER_EMAIL_{person.name}", f"INSURER_CONTRACT_NUMBER_{person.name}"}
    assert set(copied) == read


def test_every_setting_is_explained_and_in_the_example():
    example = (ROOT / ".env.example").read_text(encoding="utf-8")
    explained = TUTORIAL.split("## 3.")[1]
    for name in re.findall(r"^([A-Z_]+)=", TEMPLATE, re.MULTILINE):
        kind = re.sub(r"^(INSURER_EMAIL|INSURER_CONTRACT_NUMBER)_\w+$", r"\1_...", re.sub(r"^\w+_FULL_NAME$", "..._FULL_NAME", name))
        assert f"| `{kind}` |" in explained, name
        assert re.search(rf"^(# )?{name}=", example, re.MULTILINE), name
