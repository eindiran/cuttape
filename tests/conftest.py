"""
Fixtures: a config with every credential, a fake web and a fake clock.
"""

from collections.abc import Callable
from pathlib import Path

import pytest

from cuttape.config import Config, DigiKeySettings
from cuttape.digikey import LIMITS, DigiKey
from cuttape.state import RateLimiter
from cuttape.transport import Transport
from fakes import ACCOUNT_ID, CLIENT_ID, CLIENT_SECRET, Clock, FakeWeb, token

Build = Callable[[Config], DigiKey]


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
    for name, value in (
        ("digikey_client_id", CLIENT_ID),
        ("digikey_client_secret", CLIENT_SECRET),
    ):
        path = directory / name
        path.write_text(f"{value}\n", encoding="utf-8")
        path.chmod(0o600)
    return Config(directory, tmp_path / "state", DigiKeySettings(account_id=ACCOUNT_ID), {})


@pytest.fixture
def build(web: FakeWeb, clock: Clock) -> Build:
    """
    `lookup.connect` over the fakes. Each call acts as a new process.
    """

    def make(config: Config) -> DigiKey:
        path = config.state_dir / "digikey_calls.json"
        limiter = RateLimiter(path, LIMITS, now=clock.now, sleep=clock.sleep)
        return DigiKey(config, Transport(limiter, web, sleep=clock.sleep, now=clock.now), clock.now)

    return make


@pytest.fixture
def digikey(build: Build, config: Config) -> DigiKey:
    return build(config)
