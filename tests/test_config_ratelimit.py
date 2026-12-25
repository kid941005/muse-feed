from __future__ import annotations

import pytest

from app.config import ConfigError, load_settings
from app.ratelimit import RateLimiter


def test_load_settings_requires_ingest_token():
    with pytest.raises(ConfigError):
        load_settings({})
    with pytest.raises(ConfigError):
        load_settings({'FEED_INGEST_TOKEN': 'x', 'FEED_PUBLIC': 'false'})


def test_load_settings_defaults(tmp_path):
    s = load_settings({'FEED_INGEST_TOKEN': 'tok', 'FEED_DATA_DIR': str(tmp_path)})
    assert s.port == 8080 and s.public is True and s.title == '动态'
    assert s.column_width == 960 and s.show_meta is False and s.discuss_mode == 'why'
    assert s.db_path == tmp_path / 'feed.db'


def test_load_settings_rejects_bad_port():
    with pytest.raises(ConfigError):
        load_settings({'FEED_INGEST_TOKEN': 't', 'FEED_PORT': 'abc'})
    with pytest.raises(ConfigError):
        load_settings({'FEED_INGEST_TOKEN': 't', 'FEED_PUBLIC': 'maybe'})


def test_rate_limiter_window():
    now = [0.0]
    rl = RateLimiter(limit=2, window=10, clock=lambda: now[0])
    assert rl.allow('ip') == (True, 0)
    assert rl.allow('ip') == (True, 0)
    allowed, retry = rl.allow('ip')
    assert allowed is False and retry >= 1
    now[0] = 11.0
    assert rl.allow('ip') == (True, 0)
    assert rl.allow('other') == (True, 0)
