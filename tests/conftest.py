"""
Fixtures: a config with every credential, a fake web and a fake clock.
"""

import os
from collections.abc import Collection
from pathlib import Path
from typing import Any

import pytest

from cuttape import suppliers
from cuttape.config import Config
from cuttape.state import RateLimiter
from cuttape.suppliers import SUPPLIERS, Connect
from cuttape.suppliers.digikey import DigiKey
from cuttape.transport import Effect, Request, Response, Transport
from fakes import CLIENT_ID, CLIENT_SECRET, CREDENTIALS, Clock, FakeWeb, dk_error, token


@pytest.fixture(autouse=True)
def isolated(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    """
    Keeps every test, and the commands it starts, from the user's keys and from suppliers.
    """
    monkeypatch.setenv("HOME", str(tmp_path_factory.mktemp("home")))
    for name in [n for n in os.environ if n.startswith("CUTTAPE_")]:
        monkeypatch.delenv(name)

    def refuse(_request: Request) -> Response:
        raise AssertionError("a test tried to contact a supplier")

    monkeypatch.setattr(suppliers, "urllib_send", refuse)


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def web() -> FakeWeb:
    fake = FakeWeb()
    fake.on("/v1/oauth2/token", token())
    fake.on("/media", dk_error(404, "Not Found"))
    return fake


@pytest.fixture
def config(tmp_path: Path) -> Config:
    directory = tmp_path / "config"
    directory.mkdir()
    credentials = {"digikey_client_id": CLIENT_ID, "digikey_client_secret": CLIENT_SECRET}
    for name, value in (credentials | CREDENTIALS).items():
        path = directory / name
        path.write_text(f"{value}\n", encoding="utf-8")
        path.chmod(0o600)
    return Config(
        directory,
        tmp_path / "state",
        environ={},
        data_dir=tmp_path / "data",
    )


@pytest.fixture
def connect(web: FakeWeb, clock: Clock) -> Connect:
    """
    `suppliers.connect` over the fakes. Each call acts as a new process.
    """

    def make(config: Config, name: str, allow: Collection[Effect] = (Effect.READ,)) -> Any:
        entry = SUPPLIERS[name]
        path = config.state_dir / f"{name}_calls.json"
        limiter = RateLimiter(path, entry.limits, now=clock.now, sleep=clock.sleep)
        transport = Transport(limiter, web, allow=allow, sleep=clock.sleep, now=clock.now)
        return entry.client(config, transport, clock.now)

    return make


@pytest.fixture
def digikey(connect: Connect, config: Config) -> DigiKey:
    return connect(config, "digikey", (Effect.READ,))
