import logging
from contextlib import contextmanager
from io import BytesIO

import pytest
import requests

from RPA import HTTP as http_module
from RPA.HTTP import HTTP, LOG_CHAR_LIMIT, log_response

TRUNCATED = "... (set the log level to DEBUG or TRACE to see the full content)"


@contextmanager
def root_level(level):
    root = logging.getLogger()
    old_level = root.level
    root.setLevel(level)
    try:
        yield
    finally:
        root.setLevel(old_level)


def make_response(content, encoding=None):
    response = requests.Response()
    response.status_code = 200
    response.reason = "OK"
    response.url = "http://localhost/file"
    response.encoding = encoding
    response.raw = BytesIO(content)
    response.request = requests.Request("GET", response.url).prepare()
    return response


@pytest.fixture
def logged(mocker):
    debug = mocker.patch.object(http_module.logger, "debug")

    def get_body():
        (message,) = debug.call_args.args
        return message.split("body=", 1)[1].removesuffix(" \n ")

    return get_body


@pytest.fixture
def decoded_sizes(mocker):
    """Sizes of all the response bodies which get decoded to text."""
    sizes = []
    original = requests.Response.text.fget

    def text(self):
        sizes.append(len(self.content))
        return original(self)

    mocker.patch.object(requests.Response, "text", property(text))
    return sizes


@pytest.mark.parametrize("encoding", [None, "utf-8"])
def test_large_body_is_not_fully_decoded(logged, decoded_sizes, encoding):
    content = b"a" * (LOG_CHAR_LIMIT * 100)
    with root_level(logging.INFO):
        log_response(make_response(content, encoding))

    assert logged() == "a" * LOG_CHAR_LIMIT + TRUNCATED
    assert max(decoded_sizes) <= (LOG_CHAR_LIMIT + 2) * 4


@pytest.mark.parametrize(
    "char, encoding",
    [
        ("a", "latin-1"),
        ("ä", "utf-8"),
        ("€", "utf-8"),
        ("😀", "utf-8"),
        ("😀", "utf-16"),
        ("a", "utf-32"),
        ("€", None),
    ],
)
@pytest.mark.parametrize("prefix", ["", "x"])
def test_truncated_body_is_the_same_as_with_full_text(logged, char, encoding, prefix):
    text = prefix + char * (LOG_CHAR_LIMIT * 5)
    response = make_response(text.encode(encoding or "utf-8"), encoding)
    with root_level(logging.INFO):
        log_response(response)

    assert logged() == text[:LOG_CHAR_LIMIT] + TRUNCATED
    assert response.text == text


@pytest.mark.parametrize("level", [logging.NOTSET, logging.DEBUG])
def test_full_body_on_debug_level(logged, level):
    text = "a" * (LOG_CHAR_LIMIT * 5)
    with root_level(level):
        log_response(make_response(text.encode(), "utf-8"))

    assert logged() == text


@pytest.mark.parametrize("content, expected", [(b"", "None"), (b"short", "short")])
def test_small_body(logged, content, expected):
    with root_level(logging.INFO):
        log_response(make_response(content, "utf-8"))

    assert logged() == expected


@pytest.mark.parametrize("stream", [False, True])
def test_download_large_file(mocker, tmp_path, decoded_sizes, stream):
    content = bytes(range(256)) * 4096
    mocker.patch.object(
        requests.Session, "request", side_effect=lambda *_, **__: make_response(content)
    )
    target = tmp_path / "file.zip"
    with root_level(logging.INFO):
        response = HTTP().download(
            "http://localhost/file.zip", target_file=str(target), stream=stream
        )

    assert target.read_bytes() == content
    assert response.content == content
    assert max(decoded_sizes) <= (LOG_CHAR_LIMIT + 2) * 4
