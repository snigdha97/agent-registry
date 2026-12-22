from pathlib import Path

import pytest

from registry.backends import FakeBackend
from registry.service import Platform
from registry.spec import AgentSpec, Policy
from registry.store import Store

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def policy() -> Policy:
    return Policy.from_file(ROOT / "config/policy.yaml")


@pytest.fixture
def sample_spec() -> AgentSpec:
    return AgentSpec.from_file(ROOT / "agents/data/metrics-summary.yaml")


@pytest.fixture
def platform(policy, tmp_path) -> Platform:
    return Platform(policy, Store(str(tmp_path / "test.db")), FakeBackend())
