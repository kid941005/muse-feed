/* Muse 动态推送服务 · 前端交互：无限滚动、客户端筛选、收藏、更多菜单、讨论、展开 */
(function () {
  "use strict";

  var FAV_KEY = "muse-feed:favorites";
  var feed = document.getElementById("feed");
  if (!feed) return;

  var api = feed.dataset.api || "/api/v1/feed/items";
  var limit = feed.dataset.limit || "30";
  var category = feed.dataset.category || "";
  var q = feed.dataset.q || "";
  var showMeta = feed.dataset.showMeta === "true";
  var discussMode = feed.dataset.discussMode || "why";
  var nextCursor = feed.dataset.nextCursor || "";
  var hasMore = feed.dataset.hasMore === "1";
  var loading = false;
  var stateSeq = 0;
  var controller = null;

  var sentinel = document.getElementById("sentinel");
  var loadState = document.getElementById("load-state");
  var emptyState = document.getElementById("empty-state");
  var emptyTitle = document.getElementById("empty-title");
  var emptyDesc = document.getElementById("empty-desc");
  var emptyReset = document.getElementById("empty-reset");
  var observer = null;
  var toast = document.getElementById("toast");
  var toastTimer = null;

  /* ── 已加载去重 ─────────────────────────────────────── */
  var seen = Object.create(null);
  function markSeenFromDom() {
    Array.prototype.forEach.call(feed.querySelectorAll(".item"), function (el) {
      if (el.dataset.guid) seen[el.dataset.guid] = true;
    });
  }
  markSeenFromDom();

  /* ── DOM 小工具 ─────────────────────────────────────── */
  function el(tag, className, text) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = text;
    return node;
  }
  function pad2(n) { return (n < 10 ? "0" : "") + n; }

  /* ── 相对时间（前端每分钟刷新） ──────────────────────── */
  function relativeTime(iso) {
    var d = new Date(iso);
    if (isNaN(d.getTime())) return "";
    var now = new Date();
    var diff = Math.floor((now.getTime() - d.getTime()) / 1000);
    if (diff < 60) return "刚刚";
    if (diff < 3600) return Math.floor(diff / 60) + "分钟前";
    var startOfToday = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime();
    if (d.getTime() >= startOfToday) return Math.floor(diff / 3600) + "小时前";
    var startOfYesterday = startOfToday - 86400000;
    if (d.getTime() >= startOfYesterday) return "昨天 " + pad2(d.getHours()) + ":" + pad2(d.getMinutes());
    return (d.getMonth() + 1) + "月" + d.getDate() + "日";
  }
  function formatFull(iso) {
    var d = new Date(iso);
    if (isNaN(d.getTime())) return "";
    return d.getFullYear() + "-" + pad2(d.getMonth() + 1) + "-" + pad2(d.getDate()) + " " + pad2(d.getHours()) + ":" + pad2(d.getMinutes());
  }
  function refreshTimes() {
    Array.prototype.forEach.call(feed.querySelectorAll(".time"), function (t) {
      var iso = t.getAttribute("datetime");
      if (iso) t.textContent = relativeTime(iso);
    });
  }
  window.setInterval(refreshTimes, 60000);

  /* ── 收藏（localStorage） ───────────────────────────── */
  function readFavs() {
    try {
      var raw = window.localStorage.getItem(FAV_KEY);
      var arr = raw ? JSON.parse(raw) : [];
      return Array.isArray(arr) ? arr.filter(function (x) { return typeof x === "string"; }) : [];
    } catch (e) {
      return [];
    }
  }
  function writeFavs() {
    try { window.localStorage.setItem(FAV_KEY, JSON.stringify(favs)); } catch (e) { /* 存储不可用时仅本页生效 */ }
  }
  var favs = readFavs();

  function paintFav(btn, on) {
    btn.setAttribute("aria-pressed", on ? "true" : "false");
    var icon = btn.querySelector(".action-icon");
    if (icon) icon.textContent = on ? "♥" : "♡";
    var label = btn.querySelector(".action-label");
    if (label) label.textContent = on ? "已收藏" : "收藏";
  }
  function syncFavs() {
    Array.prototype.forEach.call(feed.querySelectorAll(".fav"), function (btn) {
      var item = btn.closest(".item");
      if (item && item.dataset.guid) paintFav(btn, favs.indexOf(item.dataset.guid) !== -1);
    });
  }
  function toggleFav(btn) {
    var item = btn.closest(".item");
    if (!item || !item.dataset.guid) return;
    var guid = item.dataset.guid;
    var idx = favs.indexOf(guid);
    if (idx === -1) { favs.push(guid); } else { favs.splice(idx, 1); }
    writeFavs();
    syncFavs();
    btn.classList.remove("is-pop");
    void btn.offsetWidth;
    btn.classList.add("is-pop");
  }

  window.addEventListener("storage", function (event) {
    if (event.key !== FAV_KEY) return;
    favs = readFavs();
    syncFavs();
  });

  /* ── 破图兜底：头像失败回退分类图标，配图失败隐藏整个容器 ── */
  function markBroken(img) {
    if (!img || !img.classList) return;
    if (img.classList.contains("avatar-img")) {
      img.classList.add("is-broken");
    } else if (img.classList.contains("media-img")) {
      var wrap = img.closest(".media-wrap");
      if (wrap) wrap.classList.add("is-broken");
    }
  }
  document.addEventListener("error", function (event) {
    var target = event.target;
    if (target && target.tagName === "IMG") markBroken(target);
  }, true);
  function sweepBrokenImages() {
    Array.prototype.forEach.call(feed.querySelectorAll(".avatar-img"), function (img) {
      if (img.complete && img.naturalWidth === 0) markBroken(img);
    });
    Array.prototype.forEach.call(feed.querySelectorAll(".media-img"), function (img) {
      if (img.complete && img.naturalWidth === 0) markBroken(img);
    });
  }

  /* ── 渲染单条（与 Jinja 首屏结构一致） ──────────────── */
  function renderItem(item) {
    var article = el("article", "item");
    article.id = "item-" + item.guid;
    article.dataset.id = String(item.id);
    article.dataset.guid = item.guid;
    article.dataset.sourceUrl = item.source_url || "";

    var avatarCol = el("div", "avatar-col");
    var fallback = el("span", "avatar avatar-fallback avatar-tint-" + (Number(item.id) % 6));
    fallback.setAttribute("aria-hidden", "true");
    fallback.textContent = item.icon || item.initial || "·";
    avatarCol.appendChild(fallback);
    if (item.avatar_url) {
      var avatarImg = el("img", "avatar avatar-img");
      avatarImg.src = item.avatar_url;
      avatarImg.alt = "";
      avatarImg.loading = "lazy";
      avatarImg.decoding = "async";
      avatarImg.referrerPolicy = "no-referrer";
      avatarCol.appendChild(avatarImg);
    }

    var body = el("div", "body");

    var titleRow = el("div", "title-row");
    titleRow.appendChild(el("h2", "title", item.title));
    var titleSide = el("div", "title-side");
    var time = el("time", "time", relativeTime(item.published_at) || item.relative_time || "");
    time.setAttribute("datetime", item.published_at);
    time.title = item.full_time || formatFull(item.published_at);
    titleSide.appendChild(time);

    var more = el("div", "more");
    var moreBtn = el("button", "more-btn", "···");
    moreBtn.type = "button";
    moreBtn.setAttribute("aria-haspopup", "menu");
    moreBtn.setAttribute("aria-expanded", "false");
    moreBtn.setAttribute("aria-label", "更多操作");
    var menu = el("div", "more-menu");
    menu.setAttribute("role", "menu");
    menu.hidden = true;
    if (item.source_url) {
      var openLink = el("a", "more-item", "打开原文");
      openLink.setAttribute("role", "menuitem");
      openLink.href = item.source_url;
      openLink.target = "_blank";
      openLink.rel = "noopener noreferrer";
      openLink.dataset.action = "open";
      menu.appendChild(openLink);
    }
    var copyLink = el("button", "more-item", "复制链接");
    copyLink.type = "button";
    copyLink.setAttribute("role", "menuitem");
    copyLink.dataset.action = "copy-link";
    menu.appendChild(copyLink);
    var copyTitle = el("button", "more-item", "复制标题");
    copyTitle.type = "button";
    copyTitle.setAttribute("role", "menuitem");
    copyTitle.dataset.action = "copy-title";
    menu.appendChild(copyTitle);
    more.appendChild(moreBtn);
    more.appendChild(menu);
    titleSide.appendChild(more);
    titleRow.appendChild(titleSide);
    body.appendChild(titleRow);

    if (item.kicker) body.appendChild(el("p", "kicker", item.kicker));

    if (item.body_html) {
      var content = el("div", "content" + (item.body_long ? " is-long" : ""));
      /* 服务端已用 nh3 白名单清洗，这里只挂载清洗后的 HTML */
      content.innerHTML = item.body_html;
      body.appendChild(content);
    } else if (item.summary) {
      body.appendChild(el("p", "content content-summary" + (item.body_long ? " is-long" : ""), item.summary));
    }
    if (item.body_long) {
      var expandBtn = el("button", "expand-btn", "展开");
      expandBtn.type = "button";
      expandBtn.setAttribute("aria-expanded", "false");
      body.appendChild(expandBtn);
    }

    if (Array.isArray(item.stats) && item.stats.length) {
      var table = el("table", "stats");
      var tbody = el("tbody");
      item.stats.forEach(function (row) {
        if (!row) return;
        var tr = el("tr");
        var th = el("th", null, row.label == null ? "" : String(row.label));
        th.setAttribute("scope", "row");
        var td = el("td", null, row.value == null ? "" : String(row.value));
        tr.appendChild(th);
        tr.appendChild(td);
        tbody.appendChild(tr);
      });
      table.appendChild(tbody);
      body.appendChild(table);
    }

    if (showMeta && (item.category || item.source_domain)) {
      var meta = el("p", "meta");
      if (item.category) meta.appendChild(el("span", "meta-cat", item.category));
      if (item.category && item.source_domain) {
        var dot = el("span", "meta-dot", "·");
        dot.setAttribute("aria-hidden", "true");
        meta.appendChild(dot);
      }
      if (item.source_domain) meta.appendChild(el("span", "meta-domain", item.source_domain));
      body.appendChild(meta);
    }

    if (item.image_url) {
      var wrap = el("div", "media-wrap");
      var isLink = !!item.source_url;
      var holder = el(isLink ? "a" : "span", "media-link");
      if (isLink) {
        holder.href = item.source_url;
        holder.target = "_blank";
        holder.rel = "noopener noreferrer";
      }
      var img = el("img", "media-img");
      img.src = item.image_url;
      img.alt = "";
      img.loading = "lazy";
      img.decoding = "async";
      holder.appendChild(img);
      wrap.appendChild(holder);
      body.appendChild(wrap);
    }

    var actions = el("div", "actions");
    var fav = el("button", "action fav");
    fav.type = "button";
    fav.setAttribute("aria-label", "收藏");
    var heart = el("span", "action-icon", "♡");
    heart.setAttribute("aria-hidden", "true");
    fav.appendChild(heart);
    fav.appendChild(el("span", "action-label", "收藏"));
    paintFav(fav, favs.indexOf(item.guid) !== -1);
    actions.appendChild(fav);

    if (discussMode === "source") {
      if (item.source_url) {
        var discussLink = el("a", "action discuss");
        discussLink.href = item.source_url;
        discussLink.target = "_blank";
        discussLink.rel = "noopener noreferrer";
        var dlIcon = el("span", "action-icon", "💬");
        dlIcon.setAttribute("aria-hidden", "true");
        discussLink.appendChild(dlIcon);
        discussLink.appendChild(el("span", "action-label", "讨论"));
        actions.appendChild(discussLink);
      } else {
        var discussDisabled = el("button", "action discuss");
        discussDisabled.type = "button";
        discussDisabled.disabled = true;
        var ddIcon = el("span", "action-icon", "💬");
        ddIcon.setAttribute("aria-hidden", "true");
        discussDisabled.appendChild(ddIcon);
        discussDisabled.appendChild(el("span", "action-label", "讨论"));
        actions.appendChild(discussDisabled);
      }
    } else {
      var discuss = el("button", "action discuss");
      discuss.type = "button";
      discuss.setAttribute("aria-expanded", "false");
      discuss.setAttribute("aria-controls", "why-" + item.id);
      var dIcon = el("span", "action-icon", "💬");
      dIcon.setAttribute("aria-hidden", "true");
      discuss.appendChild(dIcon);
      discuss.appendChild(el("span", "action-label", "讨论"));
      actions.appendChild(discuss);
    }

    if (item.actionable) {
      var startIcon = el("span", "action-icon", "✨");
      startIcon.setAttribute("aria-hidden", "true");
      if (item.source_url) {
        var start = el("a", "action start");
        start.href = item.source_url;
        start.target = "_blank";
        start.rel = "noopener noreferrer";
        start.appendChild(startIcon);
        start.appendChild(el("span", "action-label", "立即开始"));
        actions.appendChild(start);
      } else {
        var startDisabled = el("button", "action start");
        startDisabled.type = "button";
        startDisabled.disabled = true;
        startDisabled.appendChild(startIcon);
        startDisabled.appendChild(el("span", "action-label", "立即开始"));
        actions.appendChild(startDisabled);
      }
    }
    body.appendChild(actions);

    if (discussMode === "why") {
      var why = el("div", "why-panel");
      why.id = "why-" + item.id;
      why.hidden = true;
      why.appendChild(el("p", "why-title", "为什么看到这条"));
      why.appendChild(el("p", "why-text", item.why_shown || "暂无推荐理由"));
      body.appendChild(why);
    }

    article.appendChild(avatarCol);
    article.appendChild(body);
    return article;
  }

  /* ── 列表状态 / 加载 ─────────────────────────────────── */
  function buildUrl(cursor) {
    var params = new URLSearchParams();
    params.set("limit", limit);
    if (cursor) params.set("cursor", cursor);
    if (category) params.set("category", category);
    if (q) params.set("q", q);
    return api + "?" + params.toString();
  }
  function buildPageUrl(cat, query) {
    var params = new URLSearchParams();
    if (cat) params.set("category", cat);
    if (query) params.set("q", query);
    var qs = params.toString();
    return "/" + (qs ? "?" + qs : "");
  }
  function setState(text, withRetry, retryFn) {
    if (!loadState) return;
    loadState.textContent = "";
    if (!text) return;
    loadState.appendChild(document.createTextNode(text));
    if (withRetry) {
      var btn = el("button", "retry", "点击重试");
      btn.type = "button";
      btn.addEventListener("click", function () { setState(""); (retryFn || loadMore)(); });
      loadState.appendChild(btn);
    }
  }
  function cancelLoad() {
    if (controller) { try { controller.abort(); } catch (e) {} controller = null; }
    loading = false;
  }
  function updateEmpty() {
    if (!emptyState) return;
    var hasItems = !!feed.querySelector(".item");
    emptyState.hidden = hasItems;
    if (hasItems) return;
    var filtered = !!(category || q);
    if (emptyTitle) emptyTitle.textContent = filtered ? "没有符合条件的动态" : "还没有动态";
    if (emptyDesc) emptyDesc.textContent = filtered ? "换个关键词或分类试试。" : "新的市场消息推送进来后，会第一时间显示在这里。";
    if (emptyReset) emptyReset.hidden = !filtered;
  }
  function checkSentinel() {
    if (!hasMore) return;
    window.requestAnimationFrame(function () {
      if (!hasMore || loading) return;
      if (sentinel && sentinel.getBoundingClientRect().top <= window.innerHeight + 400) loadMore();
    });
  }

  function loadMore() {
    if (loading || !hasMore) return;
    loading = true;
    setState("加载中…");
    var seq = stateSeq;
    controller = ("AbortController" in window) ? new AbortController() : null;
    var opts = { headers: { "Accept": "application/json" }, credentials: "same-origin" };
    if (controller) opts.signal = controller.signal;
    fetch(buildUrl(nextCursor), opts)
      .then(function (res) {
        if (!res.ok) {
          var err = new Error("HTTP " + res.status);
          err.status = res.status;
          throw err;
        }
        return res.json();
      })
      .then(function (data) {
        if (seq !== stateSeq) return;
        loading = false;
        controller = null;
        var items = data && Array.isArray(data.items) ? data.items : [];
        var frag = document.createDocumentFragment();
        items.forEach(function (item) {
          if (!item || !item.guid || seen[item.guid]) return;
          seen[item.guid] = true;
          frag.appendChild(renderItem(item));
        });
        feed.appendChild(frag);
        sweepBrokenImages();
        nextCursor = data && data.next_cursor ? data.next_cursor : "";
        if (!nextCursor || items.length === 0) {
          hasMore = false;
          setState(feed.querySelector(".item") ? "没有更多了" : "");
          updateEmpty();
        } else {
          setState("");
          checkSentinel();
        }
      })
      .catch(function (err) {
        if (seq !== stateSeq || (err && err.name === "AbortError")) return;
        loading = false;
        controller = null;
        if (err && err.status === 401) {
          hasMore = false;
          setState("需要登录后继续浏览");
          return;
        }
        setState("加载失败，", true, loadMore);
      });
  }

  function resetAndLoad() {
    cancelLoad();
    stateSeq += 1;
    var seq = stateSeq;
    seen = Object.create(null);
    nextCursor = "";
    hasMore = true;
    feed.innerHTML = "";
    if (emptyState) emptyState.hidden = true;
    setState("加载中…");
    loading = true;
    controller = ("AbortController" in window) ? new AbortController() : null;
    var opts = { headers: { "Accept": "application/json" }, credentials: "same-origin" };
    if (controller) opts.signal = controller.signal;
    fetch(buildUrl(""), opts)
      .then(function (res) {
        if (!res.ok) {
          var err = new Error("HTTP " + res.status);
          err.status = res.status;
          throw err;
        }
        return res.json();
      })
      .then(function (data) {
        if (seq !== stateSeq) return;
        loading = false;
        controller = null;
        var items = data && Array.isArray(data.items) ? data.items : [];
        var frag = document.createDocumentFragment();
        items.forEach(function (item) {
          if (!item || !item.guid || seen[item.guid]) return;
          seen[item.guid] = true;
          frag.appendChild(renderItem(item));
        });
        feed.appendChild(frag);
        sweepBrokenImages();
        nextCursor = data && data.next_cursor ? data.next_cursor : "";
        hasMore = !!nextCursor;
        updateEmpty();
        if (!feed.querySelector(".item")) { setState(""); return; }
        if (hasMore) { setState(""); checkSentinel(); } else { setState("没有更多了"); }
      })
      .catch(function (err) {
        if (seq !== stateSeq || (err && err.name === "AbortError")) return;
        loading = false;
        controller = null;
        if (err && err.status === 401) {
          hasMore = false;
          setState("需要登录后继续浏览");
          return;
        }
        setState("加载失败，", true, resetAndLoad);
      });
  }

  /* ── 筛选面板 / 客户端筛选 / URL 同步 ────────────────── */
  var toggle = document.getElementById("filter-toggle");
  var panel = document.getElementById("filter-panel");
  if (toggle && panel) {
    toggle.addEventListener("click", function () {
      var expanded = toggle.getAttribute("aria-expanded") === "true";
      toggle.setAttribute("aria-expanded", expanded ? "false" : "true");
      panel.hidden = expanded;
    });
  }

  function syncFilterUI() {
    Array.prototype.forEach.call(document.querySelectorAll(".chip"), function (chip) {
      var cat = chip.dataset.category || "";
      var active = cat === category;
      chip.classList.toggle("is-active", active);
      if (active) chip.setAttribute("aria-current", "page"); else chip.removeAttribute("aria-current");
      chip.href = buildPageUrl(cat, q);
    });
    var input = document.getElementById("search-input");
    if (input && input.value !== q) input.value = q;
    var hiddenCat = document.getElementById("search-category");
    if (hiddenCat) hiddenCat.value = category;
  }

  function applyFilters(newCategory, newQ, pushUrl) {
    category = newCategory || "";
    q = (newQ || "").trim();
    syncFilterUI();
    if (pushUrl) {
      try { window.history.pushState({ category: category, q: q }, "", buildPageUrl(category, q)); } catch (e) { /* 忽略 */ }
      window.scrollTo(0, 0);
    }
    resetAndLoad();
  }

  var chips = document.querySelector(".chips");
  if (chips) {
    chips.addEventListener("click", function (event) {
      var chip = event.target && event.target.closest ? event.target.closest(".chip") : null;
      if (!chip || !chips.contains(chip)) return;
      if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
      event.preventDefault();
      applyFilters(chip.dataset.category || "", q, true);
    });
  }
  var searchForm = document.getElementById("search-form");
  var searchInput = document.getElementById("search-input");
  if (searchForm) {
    searchForm.addEventListener("submit", function (event) {
      event.preventDefault();
      applyFilters(category, searchInput ? searchInput.value : "", true);
    });
  }
  if (emptyReset) {
    emptyReset.addEventListener("click", function (event) {
      event.preventDefault();
      applyFilters("", "", true);
    });
  }
  window.addEventListener("popstate", function () {
    var params = new URLSearchParams(window.location.search);
    category = params.get("category") || "";
    q = params.get("q") || "";
    syncFilterUI();
    resetAndLoad();
  });

  /* ── 更多菜单 / 复制 / toast ─────────────────────────── */
  function showToast(msg) {
    if (!toast) return;
    toast.textContent = msg;
    toast.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = window.setTimeout(function () { toast.hidden = true; }, 1800);
  }
  function fallbackCopy(text) {
    var ta = document.createElement("textarea");
    ta.value = text;
    ta.setAttribute("readonly", "");
    ta.className = "copy-helper";
    document.body.appendChild(ta);
    ta.select();
    var ok = false;
    try { ok = document.execCommand("copy"); } catch (e) { ok = false; }
    document.body.removeChild(ta);
    return ok;
  }
  function copyText(text, okMsg) {
    function done(ok) { showToast(ok ? okMsg : "复制失败，请手动复制"); }
    if (navigator.clipboard && window.isSecureContext) {
      navigator.clipboard.writeText(text).then(function () { done(true); }, function () { done(fallbackCopy(text)); });
    } else {
      done(fallbackCopy(text));
    }
  }
  function closeAllMenus() {
    Array.prototype.forEach.call(document.querySelectorAll(".more-menu"), function (menu) {
      menu.hidden = true;
      var wrap = menu.closest(".more");
      var btn = wrap ? wrap.querySelector(".more-btn") : null;
      if (btn) btn.setAttribute("aria-expanded", "false");
    });
  }
  function toggleMore(btn) {
    var wrap = btn.closest(".more");
    var menu = wrap ? wrap.querySelector(".more-menu") : null;
    if (!menu) return;
    var willOpen = menu.hidden;
    closeAllMenus();
    if (willOpen) { menu.hidden = false; btn.setAttribute("aria-expanded", "true"); }
  }
  function absoluteUrl(url) {
    try { return new URL(url, window.location.href).href; } catch (e) { return url; }
  }
  function handleMoreItem(moreItem) {
    var action = moreItem.dataset.action;
    var article = moreItem.closest(".item");
    if (!article) return;
    if (action === "copy-link") {
      var sourceUrl = article.dataset.sourceUrl || "";
      copyText(sourceUrl ? absoluteUrl(sourceUrl) : window.location.href, "已复制链接");
    } else if (action === "copy-title") {
      var titleEl = article.querySelector(".title");
      copyText(titleEl ? titleEl.textContent : "", "已复制标题");
    }
  }

  /* ── 统一事件委托 ─────────────────────────────────────── */
  feed.addEventListener("click", function (event) {
    var target = event.target;
    if (!target || !target.closest) return;
    var favBtn = target.closest(".fav");
    if (favBtn && feed.contains(favBtn)) { toggleFav(favBtn); return; }
    var expandBtn = target.closest(".expand-btn");
    if (expandBtn && feed.contains(expandBtn)) {
      var itemEl = expandBtn.closest(".item");
      var content = itemEl ? itemEl.querySelector(".content") : null;
      if (content) {
        var expanded = content.classList.toggle("is-expanded");
        expandBtn.setAttribute("aria-expanded", expanded ? "true" : "false");
        expandBtn.textContent = expanded ? "收起" : "展开";
      }
      return;
    }
    var discussBtn = target.closest(".discuss");
    if (discussBtn && feed.contains(discussBtn) && discussBtn.tagName === "BUTTON" && !discussBtn.disabled) {
      var controls = discussBtn.getAttribute("aria-controls");
      var panelEl = controls ? document.getElementById(controls) : null;
      if (panelEl) {
        var isExpanded = discussBtn.getAttribute("aria-expanded") === "true";
        discussBtn.setAttribute("aria-expanded", isExpanded ? "false" : "true");
        panelEl.hidden = isExpanded;
      }
      return;
    }
  });

  document.addEventListener("click", function (event) {
    var target = event.target;
    if (!target || !target.closest) { closeAllMenus(); return; }
    var moreBtn = target.closest(".more-btn");
    if (moreBtn) {
      event.preventDefault();
      toggleMore(moreBtn);
      return;
    }
    var moreItem = target.closest(".more-item");
    if (moreItem) {
      var action = moreItem.dataset.action;
      if (action === "copy-link" || action === "copy-title") {
        event.preventDefault();
        handleMoreItem(moreItem);
      }
      closeAllMenus();
      return;
    }
    if (!target.closest(".more")) closeAllMenus();
  });
  document.addEventListener("keydown", function (event) {
    if (event.key === "Escape") closeAllMenus();
  });

  feed.addEventListener("animationend", function (event) {
    var btn = event.target && event.target.closest ? event.target.closest(".fav") : null;
    if (btn) btn.classList.remove("is-pop");
  });

  /* ── 初始化 ─────────────────────────────────────────── */
  if (sentinel && "IntersectionObserver" in window) {
    observer = new IntersectionObserver(function (entries) {
      entries.forEach(function (entry) {
        if (entry.isIntersecting) loadMore();
      });
    }, { rootMargin: "400px 0px" });
    observer.observe(sentinel);
  } else if (sentinel) {
    window.addEventListener("scroll", function () {
      if (!hasMore || loading) return;
      if (sentinel.getBoundingClientRect().top <= window.innerHeight + 400) loadMore();
    }, { passive: true });
  }
  syncFavs();
  syncFilterUI();
  refreshTimes();
  sweepBrokenImages();
  window.addEventListener("load", sweepBrokenImages);
})();
