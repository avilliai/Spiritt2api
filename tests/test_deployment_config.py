from pathlib import Path


def test_service_defaults_to_http():
    service = Path(__file__).resolve().parents[1] / "deploy" / "spiritt2api.service"
    command = next(line for line in service.read_text().splitlines() if line.startswith("ExecStart="))
    assert "--port ${SPIRITT_PORT}" in command
    assert "--ssl-certfile" not in command
    assert "--ssl-keyfile" not in command
