/* Muse 动态推送服务 · 前端交互：无限滚动、收藏、筛选面板、破图兜底 */
(function () {
  'use strict';

  var FAV_KEY = 'muse-feed:favorites';
  var feed = document.getElementById('feed');
  if (!feed) return;

  var api = feed.dataset.api || '/api/v1/feed/items';
  var limit = feed.dataset.limit || '30';
  var category = feed.dataset.category || '';
  var q = feed.dataset.q || '';
  var nextCursor = feed.dataset.nextCursor || '';
  var hasMore = feed.dataset.hasMore === '1';
  var loading = false;

  var sentinel = document.getElementById('sentinel');
  var loadState = document.getElementById('load-state');
  var observer = null;

  /* ── 已加载去重 ─────────────────────────────────────── */
  var seen = Object.create(null);
  Array.prototype.forEach.call(feed.querySelectorAll('.item'), function (el) {
    if (el.dataset.guid) seen[el.dataset.guid] = true;
  });

  /* ── DOM 小工具 ─────────────────────────────────────── */
  function el(tag, className, text) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = text;
    return node;
  }

  /* ── 收藏（localStorage） ───────────────────────────── */
  function readFavs() {
    try {
      var raw = window.localStorage.getItem(FAV_KEY);
      var arr = raw ? JSON.parse(raw) : [];
      return Array.isArray(arr) ? arr.filter(function (x) { return typeof x === 'string'; }) : [];
    } catch (e) {
      return [];
    }
  }
  function writeFavs() {
    try { window.localStorage.setItem(FAV_KEY, JSON.stringify(favs)); } catch (e) { /* 存储不可用时仅本页生效 */ }
  }
  var favs = readFavs();

  function paintFav(btn, on) {
    btn.setAttribute('aria-pressed', on ? 'true' : 'false');
    var icon = btn.querySelector('.action-icon');
    if (icon) icon.textContent = on ? '♥' : '♡';
    var label = btn.querySelector('.action-label');
    if (label) label.textContent = on ? '已收藏' : '收藏';
  }

  function syncFavs() {
    Array.prototype.forEach.call(feed.querySelectorAll('.fav'), function (btn) {
      var item = btn.closest('.item');
      if (item && item.dataset.guid) paintFav(btn, favs.indexOf(item.dataset.guid) !== -1);
    });
  }

  function toggleFav(btn) {
    var item = btn.closest('.item');
    if (!item || !item.dataset.guid) return;
    var guid = item.dataset.guid;
    var idx = favs.indexOf(guid);
    var on;
    if (idx === -1) { favs.push(guid); on = true; } else { favs.splice(idx, 1); on = false; }
    writeFavs();
    syncFavs();
    btn.classList.remove('is-pop');
    void btn.offsetWidth;
    btn.classList.add('is-pop');
  }

  feed.addEventListener('click', function (event) {
    var btn = event.target && event.target.closest ? event.target.closest('.fav') : null;
    if (btn && feed.contains(btn)) toggleFav(btn);
  });

  feed.addEventListener('animationend', function (event) {
    var btn = event.target && event.target.closest ? event.target.closest('.fav') : null;
    if (btn) btn.classList.remove('is-pop');
  });

  window.addEventListener('storage', function (event) {
    if (event.key !== FAV_KEY) return;
    favs = readFavs();
    syncFavs();
  });

  /* ── 破图兜底：头像失败回退分类图标，配图失败隐藏整个容器 ── */
  function markBroken(img) {
    if (!img || !img.classList) return;
    if (img.classList.contains('avatar-img')) {
      img.classList.add('is-broken');
    } else if (img.classList.contains('media-img')) {
      var wrap = img.closest('.media-wrap');
      if (wrap) wrap.classList.add('is-broken');
    }
  }

  document.addEventListener('error', function (event) {
    var target = event.target;
    if (target && target.tagName === 'IMG') markBroken(target);
  }, true);

  function sweepBrokenImages() {
    Array.prototype.forEach.call(feed.querySelectorAll('.avatar-img'), function (img) {
      if (img.complete && img.naturalWidth === 0) markBroken(img);
    });
    Array.prototype.forEach.call(feed.querySelectorAll('.media-img'), function (img) {
      if (img.complete && img.naturalWidth === 0) markBroken(img);
    });
  }

  /* ── 渲染单条（与 Jinja 首屏结构一致） ──────────────── */
  function renderItem(item) {
    var article = el('article', 'item');
    article.dataset.id = String(item.id);
    article.dataset.guid = item.guid;

    var avatarCol = el('div', 'avatar-col');
    var fallback = el('span', 'avatar avatar-fallback avatar-tint-' + (Number(item.id) % 6));
    fallback.setAttribute('aria-hidden', 'true');
    fallback.textContent = item.icon || item.initial || '·';
    avatarCol.appendChild(fallback);
    if (item.avatar_url) {
      var avatarImg = el('img', 'avatar avatar-img');
      avatarImg.src = item.avatar_url;
      avatarImg.alt = '';
      avatarImg.loading = 'lazy';
      avatarImg.decoding = 'async';
      avatarImg.referrerPolicy = 'no-referrer';
      avatarCol.appendChild(avatarImg);
    }

    var body = el('div', 'body');
    if (item.kicker) body.appendChild(el('p', 'kicker', item.kicker));

    var titleRow = el('div', 'title-row');
    titleRow.appendChild(el('h2', 'title', item.title));
    var time = el('time', 'time', item.relative_time);
    time.setAttribute('datetime', item.published_at);
    time.title = item.full_time || '';
    titleRow.appendChild(time);
    body.appendChild(titleRow);

    if (item.body_html) {
      var content = el('div', 'content');
      /* 服务端已用 nh3 白名单清洗，这里只挂载清洗后的 HTML */
      content.innerHTML = item.body_html;
      body.appendChild(content);
    } else if (item.summary) {
      body.appendChild(el('p', 'content content-summary', item.summary));
    }

    if (item.category || item.source_domain) {
      var meta = el('p', 'meta');
      if (item.category) meta.appendChild(el('span', 'meta-cat', item.category));
      if (item.category && item.source_domain) {
        var dot = el('span', 'meta-dot', '·');
        dot.setAttribute('aria-hidden', 'true');
        meta.appendChild(dot);
      }
      if (item.source_domain) meta.appendChild(el('span', 'meta-domain', item.source_domain));
      body.appendChild(meta);
    }

    if (item.image_url) {
      var wrap = el('div', 'media-wrap');
      var isLink = !!item.source_url;
      var holder = el(isLink ? 'a' : 'span', 'media-link');
      if (isLink) {
        holder.href = item.source_url;
        holder.target = '_blank';
        holder.rel = 'noopener noreferrer';
      }
      var img = el('img', 'media-img');
      img.src = item.image_url;
      img.alt = '';
      img.loading = 'lazy';
      img.decoding = 'async';
      holder.appendChild(img);
      wrap.appendChild(holder);
      body.appendChild(wrap);
    }

    var actions = el('div', 'actions');
    var fav = el('button', 'action fav');
    fav.type = 'button';
    fav.setAttribute('aria-label', '收藏');
    var heart = el('span', 'action-icon', '♡');
    heart.setAttribute('aria-hidden', 'true');
    fav.appendChild(heart);
    fav.appendChild(el('span', 'action-label', '收藏'));
    paintFav(fav, favs.indexOf(item.guid) !== -1);
    actions.appendChild(fav);
    if (item.source_url) {
      var src = el('a', 'action src');
      src.href = item.source_url;
      src.target = '_blank';
      src.rel = 'noopener noreferrer';
      var arrow = el('span', 'action-icon', '↗');
      arrow.setAttribute('aria-hidden', 'true');
      src.appendChild(arrow);
      src.appendChild(el('span', 'action-label', '原文'));
      actions.appendChild(src);
    }
    body.appendChild(actions);

    article.appendChild(avatarCol);
    article.appendChild(body);
    return article;
  }

  /* ── 无限滚动（游标分页） ───────────────────────────── */
  function buildUrl(cursor) {
    var params = new URLSearchParams();
    params.set('limit', limit);
    if (cursor) params.set('cursor', cursor);
    if (category) params.set('category', category);
    if (q) params.set('q', q);
    return api + '?' + params.toString();
  }

  function setState(text, withRetry) {
    if (!loadState) return;
    loadState.textContent = '';
    if (!text) return;
    loadState.appendChild(document.createTextNode(text));
    if (withRetry) {
      var btn = el('button', 'retry', '点击重试');
      btn.type = 'button';
      btn.addEventListener('click', function () { setState(''); loadMore(); });
      loadState.appendChild(btn);
    }
  }

  function stop() {
    hasMore = false;
    if (observer) { observer.disconnect(); observer = null; }
  }

  function loadMore() {
    if (loading || !hasMore) return;
    loading = true;
    setState('加载中…');
    fetch(buildUrl(nextCursor), { headers: { 'Accept': 'application/json' }, credentials: 'same-origin' })
      .then(function (res) {
        if (!res.ok) {
          var err = new Error('HTTP ' + res.status);
          err.status = res.status;
          throw err;
        }
        return res.json();
      })
      .then(function (data) {
        var items = data && Array.isArray(data.items) ? data.items : [];
        var frag = document.createDocumentFragment();
        items.forEach(function (item) {
          if (!item || !item.guid || seen[item.guid]) return;
          seen[item.guid] = true;
          frag.appendChild(renderItem(item));
        });
        feed.appendChild(frag);
        nextCursor = data && data.next_cursor ? data.next_cursor : '';
        loading = false;
        if (!nextCursor) {
          stop();
          setState('已经到底了');
        } else {
          setState('');
          /* 短页面时哨兵仍在视口内，继续补载 */
          window.requestAnimationFrame(function () {
            if (hasMore && sentinel && observer) {
              var rect = sentinel.getBoundingClientRect();
              if (rect.top <= window.innerHeight + 400) loadMore();
            }
          });
        }
      })
      .catch(function (err) {
        loading = false;
        if (err && err.status === 401) {
          stop();
          setState('需要登录后继续浏览');
          return;
        }
        setState('加载失败，', true);
      });
  }

  if (hasMore && sentinel) {
    if ('IntersectionObserver' in window) {
      observer = new IntersectionObserver(function (entries) {
        entries.forEach(function (entry) {
          if (entry.isIntersecting) loadMore();
        });
      }, { rootMargin: '400px 0px' });
      observer.observe(sentinel);
    } else {
      var onScroll = function () {
        if (!hasMore) { window.removeEventListener('scroll', onScroll); return; }
        var rect = sentinel.getBoundingClientRect();
        if (rect.top <= window.innerHeight + 400) loadMore();
      };
      window.addEventListener('scroll', onScroll, { passive: true });
      onScroll();
    }
  }

  /* ── 筛选面板折叠 ───────────────────────────────────── */
  var toggle = document.getElementById('filter-toggle');
  var panel = document.getElementById('filter-panel');
  if (toggle && panel) {
    toggle.addEventListener('click', function () {
      var expanded = toggle.getAttribute('aria-expanded') === 'true';
      toggle.setAttribute('aria-expanded', expanded ? 'false' : 'true');
      panel.hidden = expanded;
    });
  }

  /* ── 初始化 ─────────────────────────────────────────── */
  syncFavs();
  sweepBrokenImages();
  window.addEventListener('load', sweepBrokenImages);
})();
