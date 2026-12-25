from __future__ import annotations

import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.config import Settings  # noqa: E402
from app.main import create_app  # noqa: E402

INGEST_TOKEN = 'ingest-secret'
ADMIN_TOKEN = 'admin-secret'
PNG_BYTES = bytes(range(256)) * 4


def make_settings(tmp_path, **overrides):
    values = dict(
        ingest_token=INGEST_TOKEN,
        data_dir=tmp_path / 'data',
        title='测试动态',
        public=True,
        admin_token='',
    )
    values.update(overrides)
    return Settings(**values)


def fake_image_fetcher(url, *, timeout=10.0, max_bytes=10 * 1024 * 1024):
    return PNG_BYTES, 'image/png'


def push(client, items, *, token=INGEST_TOKEN, dry_run=False):
    payload = {'items': items}
    if dry_run:
        payload['dry_run'] = True
    headers = {'Authorization': f'Bearer {token}'} if token else {}
    return client.post('/api/v1/feed/items', json=payload, headers=headers)


def item(guid, **overrides):
    data = {'guid': guid, 'title': f'标题 {guid}', 'published_at': '2026-12-25T08:00:00+08:00'}
    data.update(overrides)
    return data


@pytest.fixture
def settings(tmp_path):
    return make_settings(tmp_path)


@pytest.fixture
def app(settings):
    return create_app(settings, image_fetcher=fake_image_fetcher, image_retry_base=0.01)


@pytest.fixture
def client(app):
    with TestClient(app) as c:
        yield c
