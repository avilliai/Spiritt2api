from unittest.mock import patch
import pytest
from spiritt2api.__main__ import main


def test_tls_files_forwarded(tmp_path):
    with patch("sys.argv", ["spiritt2api", "--data-dir", str(tmp_path), "serve", "--ssl-certfile", "server.crt", "--ssl-keyfile", "server.key"]), patch("spiritt2api.api.create_app", return_value="app"), patch("uvicorn.run") as run:
        main()
    assert run.call_args.kwargs["ssl_certfile"] == "server.crt"
    assert run.call_args.kwargs["ssl_keyfile"] == "server.key"


@pytest.mark.parametrize("flag", ["--ssl-certfile", "--ssl-keyfile"])
def test_tls_requires_pair(flag):
    with patch("sys.argv", ["spiritt2api", "serve", flag, "file.pem"]), pytest.raises(SystemExit) as error:
        main()
    assert error.value.code == 2


def test_plaintext_default_unchanged(tmp_path):
    with patch("sys.argv", ["spiritt2api", "--data-dir", str(tmp_path), "serve"]), patch("spiritt2api.api.create_app", return_value="app"), patch("uvicorn.run") as run:
        main()
    assert run.call_args.kwargs["ssl_certfile"] is None
    assert run.call_args.kwargs["ssl_keyfile"] is None
