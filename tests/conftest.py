"""
Fixtures: a config with every credential, a fake web and a fake clock.
"""

import os
from collections.abc import Callable, Collection
from pathlib import Path

import pytest

from cuttape.config import Config
from cuttape.state import RateLimiter
from cuttape.suppliers.digikey import LIMITS, DigiKey
from cuttape.transport import Effect, Transport
from fakes import CLIENT_ID, CLIENT_SECRET, Clock, FakeWeb, token

Build = Callable[..., DigiKey]


@pytest.fixture(autouse=True)
def isolated(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    """
    Keeps every test, and the commands it starts, from the user's keys.
    """
    monkeypatch.setenv("HOME", str(tmp_path_factory.mktemp("home")))
    for name in [n for n in os.environ if n.startswith("CUTTAPE_")]:
        monkeypatch.delenv(name)


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def web() -> FakeWeb:
    fake = FakeWeb()
    fake.on("/v1/oauth2/token", token())
    return fake


@pytest.fixture
def config(tmp_path: Path) -> Config:
    directory = tmp_path / "config"
    directory.mkdir()
    credentials = {"digikey_client_id": CLIENT_ID, "digikey_client_secret": CLIENT_SECRET}
    for name, value in credentials.items():
        path = directory / name
        path.write_text(f"{value}\n", encoding="utf-8")
        path.chmod(0o600)
    return Config(directory, tmp_path / "state", environ={})


@pytest.fixture
def build(web: FakeWeb, clock: Clock) -> Build:
    """
    `lookup.connect` over the fakes. Each call acts as a new process.
    """

    def make(config: Config, allow: Collection[Effect] = (Effect.READ,)) -> DigiKey:
        path = config.state_dir / "digikey_calls.json"
        limiter = RateLimiter(path, LIMITS, now=clock.now, sleep=clock.sleep)
        transport = Transport(limiter, web, allow=allow, sleep=clock.sleep, now=clock.now)
        return DigiKey(config, transport, clock.now)

    return make


@pytest.fixture
def digikey(build: Build, config: Config) -> DigiKey:
    return build(config)
