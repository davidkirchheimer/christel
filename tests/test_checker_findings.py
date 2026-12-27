"""Found by the independent checker: what a filed PDF carries, and that it can always be searched."""

import json

import pikepdf
import pytest

from christel import config, ingest, pdf_sync, store
from tests.helpers import (
    INVOICE,
    answer,
    extractor,
    file,
    make_pdf,
    output,
    paper,
    scan,
    the_bill,
)


def filed_path(document_id=None):
    state = store.load()
    return config.resolve_filed_path(state.filed_path(document_id or state.pdf_ids()[0]))


def hidden(path):
    with pikepdf.open(path) as pdf, pdf.open_metadata() as meta:
        return {key: str(meta[key]) for key in meta}


@pytest.mark.parametrize("fields", [INVOICE, paper()])
def test_there_is_one_hidden_json_and_no_single_values(fields):
    scan(fields)
    found = hidden(filed_path())
    ours = [key for key in found if pdf_sync.NAMESPACE in key]
    assert ours == [f"{{{pdf_sync.NAMESPACE}}}record"]
    title = found["{http://purl.org/dc/elements/1.1/}title"]
    assert title == ("Testament" if fields["category"] == "paper" else "Physiotherapie Grünspecht, invoice")
    assert INVOICE["iban"] not in json.dumps({key: value for key, value in found.items() if key not in ours})


def test_the_id_and_checksum_come_from_the_json():
    letter = file(INVOICE).letters[0]
    assert pdf_sync.read_id(filed_path()) == (letter.id, letter.checksum)


def test_single_values_of_an_earlier_version_are_removed_by_a_resync():
    from christel import mutations

    letter = file(INVOICE).letters[0]
    with pikepdf.open(filed_path(), allow_overwriting_input=True) as pdf:
        with pdf.open_metadata() as meta:
            meta[f"{{{pdf_sync.NAMESPACE}}}iban"] = "x"
        pdf.save()
    mutations.resync_pdf_metadata([letter.id])
    assert not [key for key in hidden(filed_path()) if key.endswith("}iban")]


def test_the_transcription_survives_a_reading_that_is_otherwise_unusable():
    unusable = output(**INVOICE | {"category": "doctor", "pages": ["Fußpflege Sonnentau"]})
    result = scan(unusable)
    done = answer(
        result, category="bill", addressee="david", role="invoice", issuer="Fußpflege Sonnentau", issued="2026-11-19",
        amount_demanded="38.00",
    )  # fmt: skip
    assert done["outcome"] == "filed"
    assert "Fußpflege Sonnentau" in pdf_sync.read_text_layer(filed_path())
    assert not [text for text in done["warnings"] if "searched" in text]


def test_a_later_reading_without_text_does_not_replace_an_earlier_one():
    path = make_pdf(config.inbox_dir() / "a.pdf")
    script = (output(**INVOICE | {"confidence": 0.2}), output(**INVOICE | {"pages": [" "]}))
    assert ingest.ingest_file(path, extractor=extractor(*script))["outcome"] == "filed"
    assert "Rechnung" in pdf_sync.read_text_layer(filed_path())


@pytest.mark.parametrize("pages", [[], [""], None])
def test_without_any_transcription_david_is_told(pages):
    result = scan(output(**INVOICE | {"category": "doctor", "pages": pages}))
    done = answer(
        result, category="bill", addressee="david", role="invoice", issuer="X", issued="2026-11-19", amount_demanded="38.00"
    )
    assert done["outcome"] == "filed" and len(the_bill().letters) == 1
    assert any("cannot be searched" in text for text in done["warnings"])


def test_a_pdf_with_its_own_text_gets_no_such_warning():
    path = make_pdf(config.inbox_dir() / "a.pdf", text="Rechnung")
    done = ingest.ingest_file(path, extractor=extractor(INVOICE))
    assert not [text for text in done["warnings"] if "searched" in text]
