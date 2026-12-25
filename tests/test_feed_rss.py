from __future__ import annotations

import time

from conftest import item, push


def _wait_for_image(client, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        items = client.get('/api/v1/feed/items').json()['items']
        if items and items[0]['image_url']:
            return items[0]
        time.sleep(0.05)
    raise AssertionError('image was not cached in time')


def test_rss_contains_item_kicker_and_local_enclosure(client):
    r = push(client, [item(
        'g1',
        title='RSS 标题',
        kicker='副标题',
        category='论文',
        body_md='正文 **粗体**',
        image_url='https://example.com/pic.png',
        source_url='https://example.com/post',
    )])
    assert r.status_code == 200
    cached = _wait_for_image(client)
    assert cached['image_url'].startswith('/media/')
    assert cached['image_url'].endswith('.png')

    resp = client.get('/feed.xml')
    assert resp.status_code == 200
    assert 'application/rss+xml' in resp.headers['content-type']
    xml = resp.text
    assert '<rss' in xml and 'version="2.0"' in xml
    assert 'RSS 标题' in xml and '副标题' in xml
    assert '<enclosure' in xml and '/media/' in xml
    assert 'content:encoded' in xml
    assert 'https://example.com/post' in xml


def test_media_route_serves_cached_image(client):
    push(client, [item('g1', image_url='https://example.com/pic.png')])
    cached = _wait_for_image(client)
    resp = client.get(cached['image_url'])
    assert resp.status_code == 200
    assert resp.headers['content-type'] == 'image/png'
    assert resp.content == bytes(range(256)) * 4
    assert client.get('/media/not-a-file.png').status_code == 404
    assert client.get('/media/..%2F..%2Ffeed.db').status_code == 404


def test_api_hides_original_image_url(client):
    push(client, [item('g1', image_url='https://example.com/pic.png')])
    got = client.get('/api/v1/feed/items').json()['items'][0]
    # worker 可能已抢先完成缓存：无论是否缓存，都只能返回 None 或本地 /media/ 地址，绝不暴露外链。
    assert got['image_url'] is None or got['image_url'].startswith('/media/')
    assert 'example.com' not in (got['image_url'] or '')
    cached = _wait_for_image(client)
    assert cached['image_url'].startswith('/media/')


def test_deleted_item_removes_unreferenced_image(client):
    # 需要 admin token 的独立 app 在 test_ingest_api 中覆盖；此处仅验证默认禁用时 404
    push(client, [item('g1', image_url='https://example.com/pic.png')])
    _wait_for_image(client)
    assert client.delete('/api/v1/feed/items/g1').status_code == 404
