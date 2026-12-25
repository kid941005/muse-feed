from __future__ import annotations

import sqlite3
from datetime import date

from app.backup import backup_filename, prune_backups, write_backup
from app.db import Database


def test_backup_filename():
    assert backup_filename(date(2026, 12, 25)) == 'feed-20261225.db'


def test_write_backup_makes_consistent_copy(tmp_path):
    db_path = tmp_path / 'data' / 'feed.db'
    db = Database(db_path)
    db.init()
    with db.write() as conn:
        conn.execute(
            "INSERT INTO feed_items (guid, title, published_at, created_at, updated_at) VALUES ('a', 't', 'x', 'x', 'x')"
        )
    target = write_backup(db_path, tmp_path / 'backup', day=date(2026, 12, 25))
    assert target.name == 'feed-20261225.db'
    conn = sqlite3.connect(target)
    try:
        assert conn.execute('SELECT COUNT(*) FROM feed_items').fetchone()[0] == 1
    finally:
        conn.close()


def test_prune_keeps_latest_seven(tmp_path):
    d = tmp_path / 'backup'
    d.mkdir()
    for i in range(1, 10):
        (d / f'feed-2026120{i}.db').write_bytes(b'x')
    (d / 'notes.txt').write_text('keep')
    removed = prune_backups(d, keep=7)
    assert len(removed) == 2
    assert sorted(p.name for p in d.glob('feed-*.db')) == [f'feed-2026120{i}.db' for i in range(3, 10)]
    assert (d / 'notes.txt').exists()
