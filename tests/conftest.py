"""Обычные тесты работают на временной SQLite и не обращаются к внешним БД."""

import pg_bridge
import pytest


@pytest.fixture(autouse=True)
def isolated_postgresql(request, monkeypatch):
    if request.node.path.name != 'test_postgresql_live.py':
        monkeypatch.setattr(pg_bridge, 'configured', lambda: False)
