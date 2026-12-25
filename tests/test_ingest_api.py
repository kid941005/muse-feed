from __future__ import annotations

import base64

from fastapi.testclient import TestClient

from app.main import create_app
from app.ratelimit import RateLimiter
from conftest import INGEST_TOKEN, fake_image_fetcher, item, make_settings, push


def test_push_requires_bearer_token(client):
    r = push(client, [item('a')], token=None)
    assert r.status_code == 401
    assert r.headers.get('www-authenticate') == 'Bearer'
    assert push(client, [item('a')], token='wrong').status_code == 401


def test_push_validation_errors_are_whole_batch(client):
    r = push(client, [{'guid': 'x', 'title': '缺时间'}])
    assert r.status_code == 422
    r2 = push(client, [{'guid': 'x', 'title': 'x', 'published_at': '2026-12-25T08:00:00'}])
    assert r2.status_code == 422
    r3 = push(client, [item('ok'), {'guid': '', 'title': 'x', 'published_at': '2026-12-25T08:00:00+08:00'}])
    assert r3.status_code == 422
    assert client.get('/healthz').json()['items'] == 0
    r4 = push(client, [item(f'n{i}') for i in range(51)])
    assert r4.status_code == 422
    assert client.get('/healthz').json()['items'] == 0


def test_push_creates_then_dedupes_and_updates(client):
    first = push(client, [item('g1')])
    assert first.status_code == 200
    body = first.json()
    assert body['created'] == 1 and body['updated'] == 0 and body['duplicated'] == 0
    assert body['results'][0]['status'] == 'created'
    assert body['results'][0]['id'] == 1

    dup = push(client, [item('g1')]).json()
    assert dup['duplicated'] == 1 and dup['results'][0]['id'] == 1

    upd = push(client, [item('g1', body_md='正文 **内容**', category='论文')]).json()
    assert upd['updated'] == 1

    got = client.get('/api/v1/feed/items').json()['items'][0]
    assert got['body_md'] == '正文 **内容**'
    assert got['category'] == '前沿趋势'
    assert got['body_html'].startswith('<p>正文')


def test_repush_does_not_overwrite_title(client):
    push(client, [item('g1', title='原标题')])
    push(client, [item('g1', title='新标题')])
    got = client.get('/api/v1/feed/items').json()['items'][0]
    assert got['title'] == '原标题'


def test_dry_run_does_not_write(client):
    r = push(client, [item('d1')], dry_run=True)
    assert r.status_code == 200
    body = r.json()
    assert body['created'] == 1 and body['results'][0]['id'] is None
    assert client.get('/healthz').json()['items'] == 0
    assert client.get('/api/v1/feed/items').json()['items'] == []


def test_field_truncation_and_bad_url(client):
    r = push(client, [item('t1', title='题' * 510, kicker='k' * 250, category='c' * 150, source_url='javascript:alert(1)')])
    assert r.status_code == 200
    got = client.get('/api/v1/feed/items').json()['items'][0]
    assert len(got['title']) == 500
    assert len(got['kicker']) == 200
    # 分类不再保留自由文本，未知值统一归入产品动态
    assert got['category'] == '产品动态'
    assert got['source_url'] is None
    assert got['image_url'] is None
    assert got['source_domain'] is None


def test_published_at_normalized_and_sorted_with_cursor(client):
    times = ['2026-12-20T08:00:00+08:00', '2026-12-22T08:00:00+08:00', '2026-12-21T08:00:00+08:00']
    push(client, [item('a', published_at=times[0]), item('b', published_at=times[1]), item('c', published_at=times[2])])
    page1 = client.get('/api/v1/feed/items', params={'limit': 2}).json()
    assert [i['guid'] for i in page1['items']] == ['b', 'c']
    assert page1['next_cursor']
    page2 = client.get('/api/v1/feed/items', params={'limit': 2, 'cursor': page1['next_cursor']}).json()
    assert [i['guid'] for i in page2['items']] == ['a']
    assert page2['next_cursor'] is None
    assert page1['items'][0]['published_at'] == '2026-12-22T00:00:00.000000+00:00'


def test_category_and_query_filters(client):
    push(client, [
        item('a', category='论文', title='压电陶瓷研究'),
        item('b', category='手机散热', body_md='VC 均热板'),
        item('c', category='未知分类', title='兜底条目'),
    ])
    # 新分类参数与旧分类参数都可用（旧值映射到新类）
    assert [i['guid'] for i in client.get('/api/v1/feed/items', params={'category': '前沿趋势'}).json()['items']] == ['a']
    assert [i['guid'] for i in client.get('/api/v1/feed/items', params={'category': '论文'}).json()['items']] == ['a']
    assert [i['guid'] for i in client.get('/api/v1/feed/items', params={'category': '终端应用'}).json()['items']] == ['b']
    assert [i['guid'] for i in client.get('/api/v1/feed/items', params={'category': '手机散热'}).json()['items']] == ['b']
    assert [i['guid'] for i in client.get('/api/v1/feed/items', params={'category': '产品动态'}).json()['items']] == ['c']
    assert [i['guid'] for i in client.get('/api/v1/feed/items', params={'category': '未知分类'}).json()['items']] == ['c']
    assert [i['guid'] for i in client.get('/api/v1/feed/items', params={'q': '均热板'}).json()['items']] == ['b']
    assert client.get('/api/v1/feed/items', params={'q': '100%'}).json()['items'] == []


def test_bad_cursor_and_limit_validation(client):
    assert client.get('/api/v1/feed/items', params={'cursor': 'garbage'}).status_code == 422
    assert client.get('/api/v1/feed/items', params={'limit': 0}).status_code == 422
    assert client.get('/api/v1/feed/items', params={'limit': 101}).status_code == 422


def test_delete_without_admin_token_is_404(client):
    push(client, [item('a')])
    r = client.delete('/api/v1/feed/items/a', headers={'Authorization': 'Bearer anything'})
    assert r.status_code == 404


def test_delete_with_admin_token(tmp_path):
    s = make_settings(tmp_path, admin_token='adm')
    app = create_app(s, image_fetcher=fake_image_fetcher)
    with TestClient(app) as c:
        push(c, [item('a')])
        assert c.delete('/api/v1/feed/items/a').status_code == 401
        assert c.delete('/api/v1/feed/items/a', headers={'Authorization': 'Bearer wrong'}).status_code == 401
        r = c.delete('/api/v1/feed/items/a', headers={'Authorization': 'Bearer adm'})
        assert r.status_code == 200 and r.json()['ok'] is True
        assert c.get('/healthz').json()['items'] == 0
        assert c.delete('/api/v1/feed/items/a', headers={'Authorization': 'Bearer adm'}).status_code == 404


def test_push_rate_limit(tmp_path):
    app = create_app(make_settings(tmp_path), image_fetcher=fake_image_fetcher, limiter=RateLimiter(limit=2, window=60))
    with TestClient(app) as c:
        assert push(c, [item('a')]).status_code == 200
        assert push(c, [item('b')]).status_code == 200
        r = push(c, [item('c')])
        assert r.status_code == 429
        assert 'retry-after' in r.headers


def test_private_mode_requires_admin_token(tmp_path):
    s = make_settings(tmp_path, public=False, admin_token='adm')
    app = create_app(s, image_fetcher=fake_image_fetcher)
    with TestClient(app) as c:
        assert c.get('/api/v1/feed/items').status_code == 401
        assert c.get('/api/v1/feed/items', headers={'Authorization': 'Bearer adm'}).status_code == 200
        assert c.get('/').status_code == 401
        cred = base64.b64encode(b'admin:adm').decode()
        assert c.get('/', headers={'Authorization': 'Basic ' + cred}).status_code == 200


def test_index_page_security_headers_and_static(client):
    push(client, [item('a', title='页面标题', kicker='一句话', category='论文', body_md='正文')])
    r = client.get('/')
    assert r.status_code == 200
    assert '页面标题' in r.text
    assert r.headers['x-content-type-options'] == 'nosniff'
    assert 'Content-Security-Policy' in r.headers
    assert client.get('/static/feed.css').status_code == 200
    assert client.get('/healthz').json() == {'ok': True, 'items': 1}


def test_backup_created_on_startup(client, settings):
    assert list(settings.backup_dir.glob('feed-*.db'))
