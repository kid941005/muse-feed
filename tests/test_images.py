from __future__ import annotations

import hashlib
import time

import pytest

from app.db import Database
from app.images import (
    ImageError,
    ImageWorker,
    UnsafeURLError,
    cached_filename,
    check_url_target,
    extension_for,
    is_public_ip,
)

PNG = bytes(range(256)) * 4
STAMP = '2026-12-25T00:00:00.000000+00:00'


@pytest.mark.parametrize('ip', ['8.8.8.8', '1.1.1.1'])
def test_public_ips(ip):
    assert is_public_ip(ip) is True


@pytest.mark.parametrize('ip', ['127.0.0.1', '10.0.0.1', '192.168.1.1', '169.254.169.254', '::1', '::ffff:127.0.0.1', '0.0.0.0'])
def test_non_public_ips(ip):
    assert is_public_ip(ip) is False


@pytest.mark.parametrize('url', ['http://127.0.0.1/x.png', 'http://[::1]/x.png', 'http://192.168.0.5/a.png', 'file:///etc/passwd', 'http://169.254.169.254/latest/meta-data/'])
def test_check_url_target_blocks_private(url):
    with pytest.raises(UnsafeURLError):
        check_url_target(url)


def test_check_url_target_accepts_public_literal():
    assert check_url_target('http://8.8.8.8/a.png') == ('http', '8.8.8.8', 80)


def test_extension_and_cached_filename():
    assert extension_for('image/png') == 'png'
    assert extension_for('image/jpeg') == 'jpg'
    name = cached_filename('https://example.com/a.png', 'image/png')
    assert name == hashlib.sha1(b'https://example.com/a.png').hexdigest() + '.png'


def _seed(db, guid, image_url):
    with db.write() as conn:
        conn.execute(
            'INSERT INTO feed_items (guid, title, published_at, created_at, updated_at, image_url) VALUES (?,?,?,?,?,?)',
            (guid, 't', STAMP, STAMP, STAMP, image_url),
        )


def _wait(predicate, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return False


def test_worker_caches_image_after_transient_failure(tmp_path):
    db = Database(tmp_path / 'feed.db')
    db.init()
    images = tmp_path / 'images'
    calls = {'n': 0}

    def fetch(url, *, timeout=10.0, max_bytes=0):
        calls['n'] += 1
        if calls['n'] == 1:
            raise ImageError('timeout')
        return PNG, 'image/png'

    worker = ImageWorker(db, images, retry_base=0.01, fetch=fetch)
    worker.start()
    try:
        _seed(db, 'g1', 'https://example.com/a.png')
        worker.enqueue('g1', 'https://example.com/a.png')
        expected = 'images/' + hashlib.sha1(b'https://example.com/a.png').hexdigest() + '.png'
        assert _wait(lambda: _image_path(db, 'g1') == expected)
        assert (images / expected.split('/')[1]).read_bytes() == PNG
        assert calls['n'] >= 2
    finally:
        worker.stop()


def _image_path(db, guid):
    with db.read() as conn:
        row = conn.execute('SELECT image_path FROM feed_items WHERE guid = ?', (guid,)).fetchone()
    return row['image_path']


def test_worker_gives_up_immediately_on_unsafe_url(tmp_path):
    db = Database(tmp_path / 'feed.db')
    db.init()
    calls = {'n': 0}

    def fetch(url, *, timeout=10.0, max_bytes=0):
        calls['n'] += 1
        raise UnsafeURLError('non-public-address')

    worker = ImageWorker(db, tmp_path / 'images', retry_base=0.01, fetch=fetch)
    worker.start()
    try:
        _seed(db, 'g1', 'http://127.0.0.1/a.png')
        worker.enqueue('g1', 'http://127.0.0.1/a.png')
        assert _wait(lambda: _job_count(db) == 0)
        time.sleep(0.1)
        assert calls['n'] == 1
        assert _image_path(db, 'g1') is None
    finally:
        worker.stop()


def _job_count(db):
    with db.read() as conn:
        return conn.execute('SELECT COUNT(*) FROM image_jobs').fetchone()[0]
