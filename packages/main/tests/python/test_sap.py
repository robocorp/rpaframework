"""The generic input keywords of RPA.SAP, against a stand-in SAP session."""

import logging
from types import SimpleNamespace

import pytest

from RPA.SAP import SAP

SECRET = "s3cr3t-Pa55w0rd"


class FakeSession:
    def __init__(self, elements):
        self.elements = elements

    def findById(self, element_id):  # noqa: N802, the SAP scripting API's name
        return self.elements[element_id]


@pytest.fixture
def sap():
    library = SAP.__new__(SAP)
    library.logger = logging.getLogger("RPA.SAP.test")
    library.explicit_wait = 0
    library.screenshots = []
    library.take_screenshot = lambda: library.screenshots.append(1)
    library.session = FakeSession(
        {
            "field": SimpleNamespace(type="GuiTextField", text=""),
            "label": object(),
        }
    )
    return library


def test_password_is_typed_but_never_logged(sap, caplog):
    with caplog.at_level(logging.DEBUG):
        sap.generic_input_password("field", SECRET)

    assert sap.session.elements["field"].text == SECRET
    assert "Typing password into text field 'field'." in caplog.messages
    assert SECRET not in caplog.text
    assert all(SECRET not in str(record.args) for record in caplog.records)


def test_text_is_typed_and_logged(sap, caplog):
    with caplog.at_level(logging.INFO):
        sap.generic_input_text("field", "hello")

    assert sap.session.elements["field"].text == "hello"
    assert "Typing text 'hello' into text field 'field'." in caplog.messages


@pytest.mark.parametrize("keyword", ["generic_input_password", "generic_input_text"])
def test_element_without_text_fails_without_logging_the_value(sap, caplog, keyword):
    sap.get_element_type_of_object = lambda element: "GuiLabel"

    with caplog.at_level(logging.DEBUG):
        with pytest.raises(ValueError, match="Cannot set text") as error:
            getattr(sap, keyword)("label", SECRET)

    assert sap.screenshots == [1]
    assert SECRET not in caplog.text
    assert SECRET not in str(error.value)
    assert not [m for m in caplog.messages if m.startswith("Typing")]
