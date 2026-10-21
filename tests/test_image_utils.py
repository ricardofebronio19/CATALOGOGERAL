import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from flask import Flask

from utils import image_utils


def test_download_image_from_url_returns_none_for_invalid_url(tmp_path):
    result = image_utils.download_image_from_url(
        "https://example.invalid/not-an-image",
        str(tmp_path),
        product_code="ABC123",
        timeout=1,
    )
    assert result is None


def test_download_image_from_url_saves_valid_image(tmp_path, monkeypatch):
    class FakeResponse:
        status_code = 200
        headers = {"content-type": "image/jpeg"}

        def iter_content(self, chunk_size=8192):
            yield b"\xff\xd8\xff\xe0fakejpeg"

    def fake_get(url, stream=True, timeout=10):
        return FakeResponse()

    monkeypatch.setattr(image_utils.requests, "get", fake_get)

    result = image_utils.download_image_from_url(
        "https://example.com/catalogo/imagem.jpg?cache=1",
        str(tmp_path),
        product_code="ABC123",
        timeout=1,
    )

    assert result is not None
    assert result.endswith(".jpg")
    assert os.path.exists(os.path.join(str(tmp_path), result))


def test_download_image_from_url_accepts_generic_content_type_when_magic_bytes_match(tmp_path, monkeypatch):
    class FakeResponse:
        status_code = 200
        headers = {"content-type": "application/octet-stream"}

        def iter_content(self, chunk_size=8192):
            yield b"\xff\xd8\xff\xe0fakejpeg"

    def fake_get(url, stream=True, timeout=10):
        return FakeResponse()

    monkeypatch.setattr(image_utils.requests, "get", fake_get)

    result = image_utils.download_image_from_url(
        "https://example.com/imagem-sem-extensao",
        str(tmp_path),
        product_code="ABC123",
        timeout=1,
    )

    assert result is not None
    assert result.endswith(".jpg")
    assert os.path.exists(os.path.join(str(tmp_path), result))


def test_vincular_imagens_por_codigo_returns_zero_for_missing_uploads(tmp_path):
    app = Flask(__name__)
    app.config["UPLOAD_FOLDER"] = str(tmp_path)

    assert image_utils.vincular_imagens_por_codigo(app) == 0
