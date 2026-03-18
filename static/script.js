

function formatEtaSec(sec) {
    if (!sec || sec <= 0) return '—';
    if (sec < 60) return '<1м';
    if (sec < 3600) return Math.round(sec / 60) + 'м';
    const h = Math.floor(sec / 3600);
    const m = Math.round((sec % 3600) / 60);
    if (h < 24) return m > 0 ? `${h}ч ${m}м` : `${h}ч`;
    const d = Math.floor(h / 24);
    const rh = h % 24;
    return rh > 0 ? `${d}д ${rh}ч` : `${d}д`;
}

function showResult(data) {
    const container = document.getElementById('result-data');
        // if data is a string (HTML), try to render cards
    if (typeof data === 'string') {
        const cards = renderCardsFromHTML(data);
        if (cards.length) {
            container.innerHTML = cardsToHtml(cards);
            return;
        }
        // no cards – maybe missing cookies or HTML is a challenge page
        container.innerHTML = '<p>Не найдено товаров. Возможно, требуется загрузить state.json или ввести cookie.</p><pre>'
            + data.slice(0,1000) + '</pre>';
        return;
    }
    container.innerHTML = jsonToHtml(data);
}

function setTheme(themeName) {
    const html = document.documentElement;
    const theme = themeName === 'light' ? 'light' : 'dark';
    html.setAttribute('data-theme', theme);
    localStorage.setItem('theme', theme);
}

function renderCardsFromHTML(html) {
    const parser = new DOMParser();
    const doc = parser.parseFromString(html, 'text/html');
    const cards = [];
    // look for offer elements with image and title
    doc.querySelectorAll('a').forEach(a => {
        // only consider links that look like product offers (href contains /offer/)
        if (!a.href.includes('/offer/')) return;
        const title = a.textContent.trim();
        if (!title) return;
        const img = a.querySelector('img')?.src || a.getAttribute('data-src');
        if (img) {
            cards.push({ title, img, link: a.href });
        }
    });
    return cards;
}

function cardsToHtml(cards) {
    return '<div class="cards">' +
        cards.map(c =>
            `<div class="card"><a href="${c.link}" target="_blank">` +
            `<img src="${c.img}" alt="${c.title}"><div class="title">${c.title}</div>` +
            (c.price ? `<div class="price">${c.price}</div>` : '') +
            `</a></div>`
        ).join('') +
        '</div>';
}

function jsonToHtml(obj) {
    if (obj === null) return '<em>null</em>';
    if (typeof obj === 'object') {
        if (Array.isArray(obj)) {
            return '<ul>' + obj.map(jsonToHtml).map(v => '<li>' + v + '</li>').join('') + '</ul>';
        } else {
            return '<table>' + Object.entries(obj)
                .map(([k,v]) => '<tr><th>' + k + '</th><td>' + jsonToHtml(v) + '</td></tr>')
                .join('') + '</table>';
        }
    }
    return String(obj);
}

let currentMode = 'catalog';
let currentInput = '';
let currentCategory = 'all';
let currentPage = 1;
let loading = false;
let loadAll = false;
let catalogStatusTimer = null;
let lastCatalogDbSize = null;
let boostInProgress = false;
let loadMoreInProgress = false;
let pagerInProgress = false;
let nextCatalogPage = null;
let catalogTotalPages = null;
let catalogCursorUpdatedAt = null;
let catalogCursorOfferId = null;
let refreshFollowInProgress = false;
let lastManualRefreshFinishedAt = null;
const fastCatalogPageCache = new Map();
const cursorPrefetchQueue = [];
let cursorPrefetchInFlight = false;
let autoLoadMoreObserver = null;
let autoLoadMoreCooldownUntil = 0;
let manualRefreshRequestStartedAt = 0;
let manualRefreshLocalLimit = null;
const MIN_VISIBLE_CARDS = 10;
const QUICK_LOAD_BATCH = 48;
const INITIAL_FAST_BATCH = 48;
const PARSE_RETRY_BASE_MS = 1200;
const PARSE_RETRY_MAX_MS = 15000;

function parseRetryDelay(attempt) {
    const n = Math.max(0, Number(attempt) || 0);
    return Math.min(PARSE_RETRY_MAX_MS, PARSE_RETRY_BASE_MS + n * 1400);
}

function sleep(ms) {
    return new Promise(resolve => setTimeout(resolve, ms));
}

async function readJsonSafely(response) {
    if (!response) {
        throw new Error('Нет ответа от сервера');
    }
    const text = await response.text();
    if (!response.ok) {
        const msg = text && text.trim() ? text.slice(0, 240) : `HTTP ${response.status}`;
        throw new Error(`Ошибка сервера: ${msg}`);
    }
    if (!text || !text.trim()) {
        throw new Error('Пустой ответ от сервера');
    }
    try {
        return JSON.parse(text);
    } catch (_) {
        throw new Error('Ответ сервера поврежден (невалидный JSON), повторяем запрос');
    }
}

function isTransientApiError(err) {
    const s = String(err || '').toLowerCase();
    return (
        s.includes('нет ответа') ||
        s.includes('пустой ответ') ||
        s.includes('невалидный json') ||
        s.includes('поврежден') ||
        s.includes('failed to fetch') ||
        s.includes('networkerror') ||
        s.includes('timeout') ||
        s.includes('http 5')
    );
}

async function fetchJsonWithRetry(url, options = {}, attempts = 3, perAttemptTimeoutMs = 15000) {
    let lastErr = null;
    const maxAttempts = Math.max(1, Number(attempts) || 1);
    for (let i = 0; i < maxAttempts; i++) {
        try {
            const data = await fetchJsonWithTimeout(url, options, perAttemptTimeoutMs);
            return data;
        } catch (e) {
            lastErr = e;
            if (i < maxAttempts - 1 && isTransientApiError(e)) {
                await sleep(500 + i * 900);
                continue;
            }
            throw e;
        }
    }
    throw (lastErr || new Error('Сбой API запроса'));
}

async function fetchJsonWithTimeout(url, options = {}, timeoutMs = 8000) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), Math.max(1000, Number(timeoutMs) || 8000));
    try {
        const merged = {
            ...(options || {}),
            signal: controller.signal,
        };
        const r = await fetch(url, merged);
        return await readJsonSafely(r);
    } catch (e) {
        if (String(e || '').toLowerCase().includes('abort')) {
            throw new Error('Таймаут подгрузки страницы');
        }
        throw e;
    } finally {
        clearTimeout(timer);
    }
}

function shouldKeepRetryingParse() {
    if (currentMode === 'catalog') return true;
    if (loadAll) return true;
    return false;
}

function updateParsingIndicator(uiBusy, status) {
    const indicator = document.getElementById('parsing-indicator');
    const textEl = document.getElementById('parsing-indicator-text');
    if (!indicator || !textEl) return;

    const workers = Array.isArray(status?.workers) ? status.workers : [];
    const activeWorkers = workers.filter(w => w && w.phase === 'running').length;
    const backendBusy = Boolean(status?.building) || Boolean(status?.manualRefresh?.running) || activeWorkers > 0;
    const missing = Number(status?.missingPriceCount ?? 0);

    const shouldShow = Boolean(uiBusy || backendBusy);
    indicator.hidden = !shouldShow;

    if (!shouldShow) return;
    if (uiBusy) {
        textEl.textContent = 'Парсинг карточек...';
    } else if (backendBusy && missing > 0) {
        textEl.textContent = `Фоновый парсинг цен... осталось ${missing}`;
    } else {
        textEl.textContent = 'Фоновая обработка каталога...';
    }
}

function updateLoadMoreIndicator(show, text) {
    const indicator = document.getElementById('load-more-indicator');
    const textEl = document.getElementById('load-more-indicator-text');
    if (!indicator) return;
    indicator.hidden = !show;
    if (textEl && text) textEl.textContent = text;
}

function tryAutoLoadMore() {
    const btn = document.getElementById('catalog-load-more-btn');
    if (!btn) return;
    if (btn.hidden) return;
    if (btn.dataset.action === 'refresh') return;
    if (loading || loadMoreInProgress || pagerInProgress) return;
    const now = Date.now();
    if (now < autoLoadMoreCooldownUntil) return;
    autoLoadMoreCooldownUntil = now + 900;
    triggerCatalogLoadMore().catch?.(() => {});
}

function setupAutoLoadMoreObserver() {
    if (autoLoadMoreObserver) return;
    const btn = document.getElementById('catalog-load-more-btn');
    if (!btn || typeof IntersectionObserver === 'undefined') return;
    autoLoadMoreObserver = new IntersectionObserver((entries) => {
        for (const entry of entries) {
            if (entry.isIntersecting) {
                tryAutoLoadMore();
            }
        }
    }, {
        root: null,
        rootMargin: '700px 0px 700px 0px',
        threshold: 0.01,
    });
    autoLoadMoreObserver.observe(btn);
}

function fastPageCacheKey(page, perPage) {
    return `${Number(page) || 1}:${Number(perPage) || QUICK_LOAD_BATCH}`;
}

function cacheFastPage(page, perPage, data) {
    if (!data || !data.ok) return;
    fastCatalogPageCache.set(fastPageCacheKey(page, perPage), data);
}

function getCachedFastPage(page, perPage) {
    return fastCatalogPageCache.get(fastPageCacheKey(page, perPage)) || null;
}

async function fetchCatalogPageFast(page, perPage, attempts = 2) {
    const useCache = arguments.length < 4 ? true : Boolean(arguments[3]);
    const cached = useCache ? getCachedFastPage(page, perPage) : null;
    if (cached) return cached;
    let data = null;
    let lastErr = null;
    const tries = Math.max(1, Number(attempts) || 1);
    for (let i = 0; i < tries; i++) {
        try {
            data = await fetchJsonWithTimeout(
                `/api/catalog/page?page=${page}&perPage=${perPage}`,
                {},
                8000
            );
            break;
        } catch (e) {
            lastErr = e;
            if (i < tries - 1) await sleep(350 + i * 600);
        }
    }
    if (!data) throw (lastErr || new Error('Сбой подгрузки страницы'));
    if (data && data.ok) cacheFastPage(page, perPage, data);
    return data;
}

function prefetchNextFastPage(nextPage, perPage) {
    if (!nextPage) return;
    const key = fastPageCacheKey(nextPage, perPage);
    if (fastCatalogPageCache.has(key)) return;
    fetchJsonWithRetry(`/api/catalog/page?page=${nextPage}&perPage=${perPage}`, {}, 1)
        .then(data => {
            if (data && data.ok) fastCatalogPageCache.set(key, data);
        })
        .catch(() => {
            // ignore prefetch failures
        });
}

function prefetchCatalogWindow(startPage, perPage, depth = 3) {
    const first = Number(startPage) || 0;
    const count = Math.max(1, Math.min(6, Number(depth) || 1));
    if (!first || first < 1) return;
    for (let i = 0; i < count; i++) {
        const p = first + i;
        if (catalogTotalPages && p > catalogTotalPages) break;
        prefetchNextFastPage(p, perPage);
    }
}

function syncCatalogPaginationState(data) {
    if (!data || typeof data !== 'object') return;
    if (Number.isFinite(Number(data.currentPage))) {
        currentPage = Number(data.currentPage);
    }
    if (Number.isFinite(Number(data.totalPages)) && Number(data.totalPages) > 0) {
        catalogTotalPages = Number(data.totalPages);
    }
    if (data.nextPage === null) {
        nextCatalogPage = null;
    } else if (Number.isFinite(Number(data.nextPage)) && Number(data.nextPage) > 0) {
        nextCatalogPage = Number(data.nextPage);
    } else if (catalogTotalPages && currentPage < catalogTotalPages) {
        nextCatalogPage = currentPage + 1;
    }
    if (Number.isFinite(Number(data.cursorUpdatedAt))) {
        catalogCursorUpdatedAt = Number(data.cursorUpdatedAt);
    }
    if (data.cursorOfferId) {
        catalogCursorOfferId = String(data.cursorOfferId);
    }
}

function updateCatalogCursorFromItems(items, reset = false) {
    if (reset) {
        catalogCursorUpdatedAt = null;
        catalogCursorOfferId = null;
        cursorPrefetchQueue.length = 0;
    }
    const list = Array.isArray(items) ? items : [];
    if (!list.length) return;
    const last = list[list.length - 1] || {};
    if (Number.isFinite(Number(last.updatedAt))) {
        catalogCursorUpdatedAt = Number(last.updatedAt);
    }
    if (last.offerId) {
        catalogCursorOfferId = String(last.offerId);
    }
}

async function fetchCatalogNextByCursor(perPage, attempts = 1) {
    const size = Math.max(1, Number(perPage) || QUICK_LOAD_BATCH);
    const params = new URLSearchParams({ perPage: String(size) });
    const override = arguments.length >= 3 ? arguments[2] : null;
    const afterUpdatedAt = override && Number.isFinite(Number(override.afterUpdatedAt))
        ? Number(override.afterUpdatedAt)
        : catalogCursorUpdatedAt;
    const afterOfferId = override && override.afterOfferId
        ? String(override.afterOfferId)
        : catalogCursorOfferId;
    if (Number.isFinite(Number(afterUpdatedAt))) {
        params.set('afterUpdatedAt', String(afterUpdatedAt));
    }
    if (afterOfferId) {
        params.set('afterOfferId', String(afterOfferId));
    }
    const tries = Math.max(1, Number(attempts) || 1);
    let lastErr = null;
    for (let i = 0; i < tries; i++) {
        try {
            return await fetchJsonWithTimeout(`/api/catalog/next?${params.toString()}`, {}, 5000);
        } catch (e) {
            lastErr = e;
            if (i < tries - 1) await sleep(220 + i * 380);
        }
    }
    throw (lastErr || new Error('Сбой cursor-подгрузки'));
}

function consumeCursorPrefetchedPage(perPage) {
    const size = Math.max(1, Number(perPage) || QUICK_LOAD_BATCH);
    if (!cursorPrefetchQueue.length) return null;
    const head = cursorPrefetchQueue[0];
    if (!head || Number(head.perPage) !== size) return null;
    const curTs = Number.isFinite(Number(catalogCursorUpdatedAt)) ? Number(catalogCursorUpdatedAt) : null;
    const curId = catalogCursorOfferId ? String(catalogCursorOfferId) : null;
    const headTs = Number.isFinite(Number(head.afterUpdatedAt)) ? Number(head.afterUpdatedAt) : null;
    const headId = head.afterOfferId ? String(head.afterOfferId) : null;
    if (curTs !== headTs || curId !== headId) return null;
    cursorPrefetchQueue.shift();
    return head.data || null;
}

async function prefetchCatalogCursorWindow(depth = 2, perPage = QUICK_LOAD_BATCH) {
    if (cursorPrefetchInFlight) return;
    const count = Math.max(1, Math.min(4, Number(depth) || 1));
    const size = Math.max(1, Number(perPage) || QUICK_LOAD_BATCH);

    let afterUpdatedAt = Number.isFinite(Number(catalogCursorUpdatedAt)) ? Number(catalogCursorUpdatedAt) : null;
    let afterOfferId = catalogCursorOfferId ? String(catalogCursorOfferId) : null;

    if (cursorPrefetchQueue.length) {
        const last = cursorPrefetchQueue[cursorPrefetchQueue.length - 1];
        if (last && last.nextCursorUpdatedAt !== undefined) {
            afterUpdatedAt = Number.isFinite(Number(last.nextCursorUpdatedAt)) ? Number(last.nextCursorUpdatedAt) : null;
            afterOfferId = last.nextCursorOfferId ? String(last.nextCursorOfferId) : null;
        }
    }

    cursorPrefetchInFlight = true;
    try {
        for (let i = cursorPrefetchQueue.length; i < count; i++) {
            const data = await fetchCatalogNextByCursor(size, 1, { afterUpdatedAt, afterOfferId });
            if (!data || !data.ok || !Array.isArray(data.items) || !data.items.length) break;
            const nextCursorUpdatedAt = Number.isFinite(Number(data.cursorUpdatedAt)) ? Number(data.cursorUpdatedAt) : null;
            const nextCursorOfferId = data.cursorOfferId ? String(data.cursorOfferId) : null;
            cursorPrefetchQueue.push({
                afterUpdatedAt,
                afterOfferId,
                perPage: size,
                data,
                nextCursorUpdatedAt,
                nextCursorOfferId,
            });
            afterUpdatedAt = nextCursorUpdatedAt;
            afterOfferId = nextCursorOfferId;
            if (!data.hasMore) break;
        }
    } catch (_) {
        // ignore prefetch failures
    } finally {
        cursorPrefetchInFlight = false;
    }
}

async function loadInitialCatalogFast() {
    const st = document.getElementById('refresh-status');
    const modeSelectEl = document.getElementById('mode-select');
    currentMode = 'catalog';
    if (modeSelectEl) modeSelectEl.value = 'catalog';
    currentInput = 'all';
    currentPage = 1;
    if (st) st.textContent = 'Загружаем каталог...';

    const data = await fetchCatalogPageFast(1, INITIAL_FAST_BATCH, 2);
    if (!data || !data.ok) {
        throw new Error((data && data.error) ? data.error : 'Ошибка быстрой загрузки каталога');
    }
    syncCatalogPaginationState(data);
    renderItems(data.items, true);
    updateCatalogCursorFromItems(data.items, true);
    renderCatalogMeta(data);
    renderPager(data);
    if (nextCatalogPage) {
        showLoadMore(nextCatalogPage);
        prefetchCatalogWindow(nextCatalogPage, QUICK_LOAD_BATCH, 6);
        prefetchCatalogCursorWindow(3, QUICK_LOAD_BATCH);
    } else {
        showLoadMoreRefresh();
    }
    if (st) st.textContent = `Каталог загружен: ${data.totalItems || data.items?.length || 0} товаров с ценой`;
}

async function goToCatalogPageFast(targetPage, perPage = QUICK_LOAD_BATCH) {
    const st = document.getElementById('refresh-status');
    const page = Math.max(1, Number(targetPage) || 1);
    const size = Math.max(1, Number(perPage) || QUICK_LOAD_BATCH);
    if (loading || loadMoreInProgress || pagerInProgress) return;

    pagerInProgress = true;
    updateLoadMoreIndicator(true, `Открываем страницу ${page}...`);
    if (st) st.textContent = `Загружаем страницу ${page}...`;

    try {
        const data = await fetchCatalogPageFast(page, size, 2);
        if (!data || !data.ok) {
            throw new Error((data && data.error) ? data.error : 'Ошибка загрузки страницы');
        }

        syncCatalogPaginationState(data);
        renderItems(data.items, true);
        updateCatalogCursorFromItems(data.items, true);
        renderCatalogMeta(data);
        renderPager(data);
        if (nextCatalogPage) {
            showLoadMore(nextCatalogPage);
            prefetchCatalogWindow(nextCatalogPage, QUICK_LOAD_BATCH, 6);
            prefetchCatalogCursorWindow(3, QUICK_LOAD_BATCH);
        } else {
            showLoadMoreRefresh();
        }
    } catch (e) {
        if (st) st.textContent = `Ошибка страницы: ${String(e)}`;
        throw e;
    } finally {
        pagerInProgress = false;
        updateLoadMoreIndicator(false);
    }
}

async function triggerCatalogLoadMore() {
    if (loading || loadMoreInProgress || pagerInProgress) return;
    const loadMoreCatalogBtn = document.getElementById('catalog-load-more-btn');
    const modeSelectEl = document.getElementById('mode-select');
    const st = document.getElementById('refresh-status');
    loadMoreInProgress = true;
    let prevText = loadMoreCatalogBtn ? loadMoreCatalogBtn.textContent : 'Подгрузить ещё';
    if (loadMoreCatalogBtn) {
        loadMoreCatalogBtn.disabled = true;
        loadMoreCatalogBtn.classList.add('is-loading');
        loadMoreCatalogBtn.textContent = 'Подгружаю...';
    }
    updateLoadMoreIndicator(true, `Подгружаем +${QUICK_LOAD_BATCH} товаров...`);

    try {
        // --- Refresh mode: запросить новые товары из 1688 ---
        if (loadMoreCatalogBtn && loadMoreCatalogBtn.dataset.action === 'refresh') {
            if (st) st.textContent = 'Запрашиваем новые товары из 1688...';
            updateLoadMoreIndicator(true, 'Обновляем каталог из 1688...');
            fastCatalogPageCache.clear();
            try {
                const offerIds = getVisibleOfferIds(24);
                await fetchJsonWithRetry('/api/catalog/refresh', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ offerIds }),
                }, 1);
            } catch (_) { /* игнорируем, фон всё равно обновит */ }
            prevText = null; // не перетирать текст кнопки в finally
            showLoadMoreRefresh();
            if (st) st.textContent = 'Быстрое обновление запущено';
            fetchCatalogStatus();
            return;
        }

        if (st) st.textContent = `Подгружаю +${QUICK_LOAD_BATCH} товаров...`;
        currentMode = 'catalog';
        if (modeSelectEl) modeSelectEl.value = 'catalog';
        if (!currentInput || currentInput.trim() === '') {
            currentInput = 'all';
            const input = document.getElementById('input-value');
            if (input) input.value = 'all';
        }

        // Quick mode: no full auto-load chain, only one small fast batch.
        loadAll = false;
        const loadAllToggle = document.getElementById('load-all');
        if (loadAllToggle) loadAllToggle.checked = false;

        const targetPage = Number.isFinite(Number(nextCatalogPage)) && Number(nextCatalogPage) > 0
            ? Number(nextCatalogPage)
            : (Math.max(1, currentPage) + 1);
        if (catalogTotalPages && targetPage > catalogTotalPages) {
            prevText = null;
            showLoadMoreRefresh();
            if (st) st.textContent = 'Достигнута последняя страница';
            return;
        }

        await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
        let data = null;
        try {
            data = getCachedFastPage(targetPage, QUICK_LOAD_BATCH);
            if (!data || !data.ok) {
                data = consumeCursorPrefetchedPage(QUICK_LOAD_BATCH);
            }
            if (!data) {
                data = await fetchCatalogNextByCursor(QUICK_LOAD_BATCH, 1);
            }
            if (!data || !data.ok) throw new Error((data && data.error) ? data.error : 'cursor response invalid');
            currentPage = targetPage;
            if (catalogTotalPages && currentPage < catalogTotalPages) {
                nextCatalogPage = currentPage + 1;
            } else if (data.hasMore) {
                nextCatalogPage = currentPage + 1;
            } else {
                nextCatalogPage = null;
            }
        } catch (_) {
            data = await fetchCatalogPageFast(targetPage, QUICK_LOAD_BATCH, 1);
        }
        if (!data || !data.ok) {
            throw new Error((data && data.error) ? data.error : 'Ошибка подгрузки страницы');
        }
        syncCatalogPaginationState(data);
        renderItems(data.items, false);
        updateCatalogCursorFromItems(data.items, false);
        renderCatalogMeta(data);
        renderPager(data);
        if (nextCatalogPage) {
            showLoadMore(nextCatalogPage);
            prefetchCatalogWindow(nextCatalogPage, QUICK_LOAD_BATCH, 6);
            prefetchCatalogCursorWindow(3, QUICK_LOAD_BATCH);
        } else {
            prevText = null;
            showLoadMoreRefresh();
            if (st) st.textContent = 'Все страницы загружены';
        }

        // Trigger asynchronous price backfill for newly visible cards.
        fetchJsonWithRetry('/api/price/backfill?limit=120', { method: 'POST' }, 1)
            .then(() => {
                if (st) st.textContent = 'Карточки подгружены, подтягиваем цены...';
            })
            .catch(() => {
                if (st) st.textContent = 'Карточки подгружены, цены дозаполняются в фоне';
            });
    } catch (e) {
        if (st) st.textContent = `Ошибка подгрузки: ${String(e)}`;
    } finally {
        loadMoreInProgress = false;
        updateLoadMoreIndicator(false);
        if (loadMoreCatalogBtn) {
            loadMoreCatalogBtn.disabled = false;
            loadMoreCatalogBtn.classList.remove('is-loading');
            if (prevText !== null) {
                loadMoreCatalogBtn.textContent = prevText;
            }
        }
    }
}

window.addEventListener('DOMContentLoaded', () => {
    const form = document.getElementById('search-form');
    if (form) {
        form.addEventListener('submit', (e) => e.preventDefault());
    }

    const modeSelect = document.getElementById('mode-select');
    currentMode = modeSelect.value || 'catalog';
    modeSelect.addEventListener('change', (e) => {
        currentMode = e.target.value;
    });

    const categorySelect = document.getElementById('category-select');
    if (categorySelect) {
        currentCategory = categorySelect.value || 'all';
        categorySelect.addEventListener('change', (e) => {
            currentCategory = e.target.value || 'all';
            if (!loading && currentMode === 'catalog') {
                currentPage = 1;
                if (currentCategory === 'all' && (!currentInput || currentInput.trim() === '' || currentInput.trim().toLowerCase() === 'all')) {
                    goToCatalogPageFast(1, INITIAL_FAST_BATCH).catch(() => runParse(false, 0, { maxRetries: 2, perPage: QUICK_LOAD_BATCH }));
                } else {
                    runParse(false, 0, { maxRetries: 2, perPage: QUICK_LOAD_BATCH });
                }
            }
        });
    }

    const loadAllToggle = document.getElementById('load-all');
    loadAll = false;
    loadAllToggle.checked = false;
    loadAllToggle.addEventListener('change', (e) => {
        loadAll = e.target.checked;
    });

    const parseBtn = document.getElementById('parse-btn');
    parseBtn.addEventListener('click', () => {
        if (loading || pagerInProgress || loadMoreInProgress) return;
        currentInput = document.getElementById('input-value').value.trim();
        if (!currentInput && currentMode === 'catalog') currentInput = 'all';
        if (!currentInput) currentInput = 'Игрушка';
        currentPage = 1;
        triedHtmlFallback = false;
        if (currentMode === 'catalog' && currentCategory === 'all' && currentInput.trim().toLowerCase() === 'all') {
            goToCatalogPageFast(1, INITIAL_FAST_BATCH).catch(() => runParse(false, 0, { maxRetries: 2, perPage: QUICK_LOAD_BATCH }));
            return;
        }
        runParse(false, 0, { maxRetries: 2, perPage: QUICK_LOAD_BATCH });
    });

    const startManualRefresh = (limit = 12, label = 'Быстро проверяем') => {
        if (loading || pagerInProgress || loadMoreInProgress) return;
        currentMode = 'catalog';
        if (modeSelect) modeSelect.value = 'catalog';
        currentCategory = 'all';
        if (categorySelect) categorySelect.value = 'all';
        currentInput = 'all';
        const input = document.getElementById('input-value');
        if (input) input.value = 'all';
        triedHtmlFallback = false;
        const st = document.getElementById('refresh-status');
        if (st) st.textContent = `🔄 ${label}...`;
        const offerIds = getVisibleOfferIds(limit);
        if (!offerIds.length) {
            if (st) st.textContent = 'Нет карточек для быстрой проверки';
            return;
        }
        manualRefreshRequestStartedAt = Date.now();
        manualRefreshLocalLimit = limit;
        addCheckingBadgesToCards(offerIds);
        fetch('/api/catalog/refresh', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ offerIds, quickMode: true }),
        }).catch(() => {
            // ignore; status poll will show real state
        });
    };

    const refreshBtn = document.getElementById('refresh-btn');
    if (refreshBtn) {
        refreshBtn.addEventListener('click', () => {
            startManualRefresh(12, 'Быстро проверяем');
        });
    }

    const refreshQuickBtn = document.getElementById('refresh-quick-btn');
    if (refreshQuickBtn) {
        refreshQuickBtn.addEventListener('click', () => {
            startManualRefresh(6, 'Супер-быстро проверяем');
        });
    }

    const loadMoreCatalogBtn = document.getElementById('catalog-load-more-btn');
    window.__catalogLoadMore = triggerCatalogLoadMore;
    if (loadMoreCatalogBtn) {
        loadMoreCatalogBtn.addEventListener('click', triggerCatalogLoadMore);
    }
    setupAutoLoadMoreObserver();

    // crawl button triggers the background daemon job
    const crawlBtn = document.getElementById('crawl-btn');
    crawlBtn.addEventListener('click', () => {
        if (loading) return; // don't crawl while parsing
        currentInput = document.getElementById('input-value').value.trim();
        if (!currentInput) currentInput = 'Игрушка';
        startCrawl();
    });

    // theme toggle
    const themeBtn = document.getElementById('theme-btn');
    if (themeBtn) {
        const updateThemeButtonLabel = () => {
            const current = document.documentElement.getAttribute('data-theme') || 'dark';
            themeBtn.textContent = current === 'dark' ? 'Светлая тема' : 'Темная тема';
        };

        themeBtn.addEventListener('click', () => {
            const current = document.documentElement.getAttribute('data-theme') || 'dark';
            const next = current === 'dark' ? 'light' : 'dark';
            setTheme(next);
            updateThemeButtonLabel();
        });

        const pref = localStorage.getItem('theme');
        if (pref === 'light' || pref === 'dark') {
            setTheme(pref);
        }
        updateThemeButtonLabel();
    }

    // idscan mode selector
    const idScanModeSelect = document.getElementById('idscan-mode-select');
    if (idScanModeSelect) {
        idScanModeSelect.addEventListener('change', (e) => {
            const newMode = String(e.target.value).toLowerCase();
            if (newMode !== 'quality' && newMode !== 'aggressive') {
                console.warn(`[UI] Invalid idscan mode: ${newMode}`);
                return;
            }
            console.log(`[UI] Changing idscan mode to: ${newMode}`);
            fetchJsonWithRetry('/api/idscan/mode', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ mode: newMode }),
            }, 1)
                .then((result) => {
                    console.log(`[UI] idscan mode changed to: ${newMode}`, result);
                    fetchCatalogStatus();
                })
                .catch((err) => {
                    console.error(`[UI] Failed to change idscan mode: ${err}`);
                    idScanModeSelect.value = 'aggressive';
                });
        });
    }

    // Автоматический старт каталога при заходе на сайт
    const inputField = document.getElementById('input-value');
    if (inputField && !inputField.value.trim()) {
        inputField.value = 'all';
    }
    currentInput = (inputField && inputField.value.trim()) ? inputField.value.trim() : 'all';
    currentPage = 1;
    triedHtmlFallback = false;

    document.querySelectorAll('[data-quick-category], [data-quick-query]').forEach(btn => {
        btn.addEventListener('click', () => {
            document.querySelectorAll('.chip').forEach(c => c.classList.remove('active'));
            btn.classList.add('active');
        });
    });

    document.querySelectorAll('[data-quick-category]').forEach(btn => {
        btn.addEventListener('click', () => {
            const cat = btn.getAttribute('data-quick-category') || 'all';
            currentMode = 'catalog';
            currentCategory = cat;
            currentPage = 1;
            const modeSel = document.getElementById('mode-select');
            const catSel = document.getElementById('category-select');
            if (modeSel) modeSel.value = 'catalog';
            if (catSel) catSel.value = cat;
            if (cat === 'all') {
                currentInput = 'all';
                const input = document.getElementById('input-value');
                if (input) input.value = 'all';
                goToCatalogPageFast(1, INITIAL_FAST_BATCH).catch(() => runParse(false, 0, { maxRetries: 2, perPage: QUICK_LOAD_BATCH }));
                return;
            }
            runParse(false, 0, { maxRetries: 2, perPage: QUICK_LOAD_BATCH });
        });
    });

    document.querySelectorAll('[data-quick-query]').forEach(btn => {
        btn.addEventListener('click', () => {
            const q = btn.getAttribute('data-quick-query') || '';
            const input = document.getElementById('input-value');
            currentMode = 'search';
            currentPage = 1;
            if (input) input.value = q;
            currentInput = q;
            const modeSel = document.getElementById('mode-select');
            if (modeSel) modeSel.value = 'search';
            runParse(false);
        });
    });

    loadInitialCatalogFast().catch(() => {
        // Fallback: limited retries only, no infinite loop
        runParse(false, 0, { maxRetries: 3 });
    });
    startCatalogStatusPolling();
});

let triedHtmlFallback = false;

function runParse(forceRefresh = false, retryAttempt = 0, opts = {}) {
    const btn = document.getElementById('parse-btn');
    const st = document.getElementById('refresh-status');
    const orig = btn.textContent;
    btn.disabled = true;
    btn.textContent = 'Поиск...';
    loading = true;
    updateParsingIndicator(true);
    if (st) st.textContent = 'Парсинг выполняется... Ждем столько, сколько нужно.';
    return fetchJsonWithRetry('/api/parse', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({
            mode: currentMode,
            input: currentInput,
            page: currentPage,
            category: currentCategory,
            forceRefresh: Boolean(forceRefresh),
            perPage: (opts && Number.isFinite(opts.perPage)) ? Number(opts.perPage) : undefined,
        })
    }, 2)
    .then(data => {
        if (!data.ok) {
            // offer fallback
            if (currentMode === 'offer' && !triedHtmlFallback) {
                triedHtmlFallback = true;
                currentMode = 'offer_html';
                runParse(forceRefresh, 0);
                return;
            }
            const container = document.getElementById('result-data');
            container.innerHTML = `<div class="inline-alert">Ошибка: ${escapeHtml(data.error || 'unknown')}<br><a href="/upload_state">Загрузить state.json</a></div>`;
            return;
        }
        if (currentMode === 'catalog') {
            syncCatalogPaginationState(data);
        }
        renderItems(data.items, currentPage === 1);
        renderCatalogMeta(data);
        renderPager(data);
        if (currentMode === 'catalog') {
            if (nextCatalogPage) {
                if (loadAll) {
                    currentPage = nextCatalogPage;
                    setTimeout(() => runParse(false, 0), 400);
                } else {
                    showLoadMore(nextCatalogPage);
                    prefetchNextFastPage(nextCatalogPage, QUICK_LOAD_BATCH);
                    prefetchCatalogCursorWindow(2, QUICK_LOAD_BATCH);
                }
            } else {
                hideLoadMore();
            }
        } else if (data.nextPage) {
            showLoadMore(data.nextPage);
        } else {
            hideLoadMore();
        }
    })
    .catch(err => {
        const maxRetries = (opts && Number.isFinite(Number(opts.maxRetries))) ? Number(opts.maxRetries) : 8;
        const keepRetrying = shouldKeepRetryingParse() && retryAttempt < maxRetries;
        if (keepRetrying) {
            const waitMs = parseRetryDelay(retryAttempt);
            if (st) st.textContent = `Сбой ответа, автоповтор через ${Math.ceil(waitMs / 1000)}с (попытка ${retryAttempt + 1}/${maxRetries})...`;
            setTimeout(() => runParse(forceRefresh, retryAttempt + 1, opts), waitMs);
            return;
        }
        const container = document.getElementById('result-data');
        container.innerHTML = `<div class="inline-alert">Сетевая ошибка: ${escapeHtml(String(err))}</div>`;
    })
    .finally(() => {
        btn.disabled = false;
        btn.textContent = orig;
        loading = false;
        updateParsingIndicator(false);
    });
}

function startCrawl() {
    const btn = document.getElementById('crawl-btn');
    const statusDiv = document.getElementById('crawl-status');
    btn.disabled = true;
    statusDiv.textContent = 'Запуск краулера...';
    fetchJsonWithRetry('/api/crawl', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({keyword: currentInput, loadAll: loadAll})
    }, 4)
    .then(data => {
        if (!data.ok) {
            statusDiv.textContent = 'Не удалось запустить краулер';
            btn.disabled = false;
            return;
        }
        pollJob(data.jobId);
    })
    .catch(err => {
        statusDiv.textContent = `Ошибка запуска: ${err}`;
        btn.disabled = false;
    });
}

function pollJob(jobId) {
    const btn = document.getElementById('crawl-btn');
    const statusDiv = document.getElementById('crawl-status');
    fetchJsonWithRetry(`/api/crawl/${jobId}`, {}, 4)
        .then(data => {
            if (data.error) {
                statusDiv.innerHTML = `Crawl error: ${escapeHtml(data.error)}`;
                btn.disabled = false;
                return;
            }
            if (data.items && data.items.length) {
                renderItems(data.items, true);
                statusDiv.textContent = `Краулер вернул ${data.items.length} товаров`;
                btn.disabled = false;
                return;
            }
            if (data.running) {
                statusDiv.textContent = `Crawling page ${data.page}…`;
                setTimeout(() => pollJob(jobId), 1000);
            } else {
                statusDiv.textContent = 'Краулер завершён, товаров не найдено';
                btn.disabled = false;
            }
        })
        .catch(err => {
            statusDiv.textContent = `Ошибка статуса: ${err}`;
            btn.disabled = false;
        });
}

const GENERIC_TITLE_PATTERNS = [
    '严选好物','天天特卖','一件代发','万物可定','全场包邮','限时秒杀',
    '全球商机','跨境专供','买退无忧','1688首页','采购批发平台','哇噢定制',
    '哇喔定制','阿里1688','全球领先','批发平台','auto indexed',
];

function renderItems(items, clear) {
    const container = document.getElementById('result-data');
    if (clear) container.innerHTML = '';
    // Backend уже отфильтровал generic title и items без цены.
    // На фронте проверяем только базовые требования (картинка, цена).
    const visibleItems = (items || []).filter(i => {
        if (!i || !i.offerId) return false;
        if (!i.imageUrl) return false;
        if (!i.price) return false;
        const priceNum = parseFloat(String(i.price).replace(',', '.'));
        if (!priceNum || priceNum <= 0) return false;
        return true;
    });

    const html = visibleItems.map(i =>
        `<article class="product-card" data-offer-id="${i.offerId}">` +
        `<a class="product-card__link" href="https://detail.1688.com/offer/${i.offerId}.html" target="_blank">` +
        `<div class="product-card__image-wrap">` +
        `<img src="${i.imageUrl}" class="product-card__image" alt="${i.title || ''}" loading="lazy" decoding="async" onerror="this.closest('article')?.remove()">` +
        `</div>` +
        `<div class="product-card__body">` +
        `<h3 class="product-card__title">${escapeHtml(i.title || 'Без названия')}</h3>` +
        `<div class="product-card__bottom">` +
        `<div class="product-card__price">${i.price ? formatPrice(i.price) : '<span class="muted">Цена не указана</span>'}</div>` +
        `<div class="product-card__id">ID: ${i.offerId || ''}</div>` +
        `</div>` +
        `</div>` +
        `</a>` +
        `</article>`
    ).join('');
    container.innerHTML += html;
}

function formatPrice(value) {
    if (value === null || value === undefined) return '';
    const raw = String(value).replace(',', '.').trim();
    const m = raw.match(/\d+(?:\.\d+)?/);
    if (!m) return '';
    const num = Number(m[0]);
    if (Number.isNaN(num)) return '';
    return `¥ ${num.toFixed(num % 1 === 0 ? 0 : 2)}`;
}

function escapeHtml(s) {
    return String(s)
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#039;');
}

function countRenderedCards() {
    const container = document.getElementById('result-data');
    if (!container) return 0;
    return container.querySelectorAll('.product-card').length;
}

function addCheckingBadgesToCards(offerIds) {
    const container = document.getElementById('result-data');
    if (!container) return;
    const idSet = new Set(offerIds);
    container.querySelectorAll('.product-card[data-offer-id]').forEach(card => {
        const oid = card.getAttribute('data-offer-id');
        if (idSet.has(oid)) {
            let badge = card.querySelector('.check-badge');
            if (!badge) {
                badge = document.createElement('div');
                badge.className = 'check-badge';
                badge.textContent = '⏳';
                card.style.position = 'relative';
                card.appendChild(badge);
            }
        }
    });
}

function getVisibleOfferIds(limit = 48) {
    const container = document.getElementById('result-data');
    if (!container) return [];
    const ids = [];
    const seen = new Set();
    const cards = container.querySelectorAll('.product-card[data-offer-id]');
    for (const card of cards) {
        const id = String(card.getAttribute('data-offer-id') || '').trim();
        if (!id || seen.has(id)) continue;
        seen.add(id);
        ids.push(id);
        if (ids.length >= Math.max(1, Number(limit) || 1)) break;
    }
    return ids;
}

function renderCatalogMeta(data) {
    const box = document.getElementById('catalog-meta');
    if (!box) return;
    if (currentMode !== 'catalog') {
        box.textContent = '';
        hideLoadMore();
        return;
    }
    const p = data.currentPage || currentPage;
    const t = data.totalPages;
    const c = data.totalItems;       // priced items
    const cAll = data.totalDbItems;  // all items in DB
    if (typeof c === 'number' && c > 0) {
        const allPart = (typeof cAll === 'number' && cAll > c)
            ? ` (в базе: ${cAll}, ищем цены...)`
            : '';
        box.textContent = typeof t === 'number'
            ? `Страница ${p} из ${t}. Товаров с ценой: ${c}${allPart}`
            : `Страница ${p}. Товаров с ценой: ${c}${allPart}`;
    } else {
        box.textContent = `Страница ${p}. Подтягиваем цены товаров...`;
    }
}

function renderPager(data) {
    const pager = document.getElementById('pager');
    if (!pager) return;
    pager.innerHTML = '';
    if (currentMode !== 'catalog') return;

    const cur = data.currentPage || currentPage || 1;
    const total = data.totalPages || 0;

    const mkBtn = (label, page, disabled=false, active=false) => {
        const b = document.createElement('button');
        b.type = 'button';
        b.className = `pager-btn ${active ? 'is-active' : ''}`;
        b.textContent = label;
        b.disabled = disabled;
        if (!disabled) {
            b.addEventListener('click', () => {
                if (loading || loadMoreInProgress || pagerInProgress) return;
                if (page === currentPage) return;
                goToCatalogPageFast(page, QUICK_LOAD_BATCH).catch(() => {
                    // fallback to existing parse flow when fast endpoint fails
                    currentPage = page;
                    runParse(false, 0, { maxRetries: 2, perPage: QUICK_LOAD_BATCH });
                });
            });
        }
        pager.appendChild(b);
    };

    mkBtn('Назад', Math.max(1, cur - 1), cur <= 1);

    if (total > 0) {
        const start = Math.max(1, cur - 2);
        const end = Math.min(total, cur + 2);
        for (let p = start; p <= end; p++) {
            mkBtn(String(p), p, false, p === cur);
        }
    } else {
        // Unknown total yet: keep a short moving window.
        for (let p = Math.max(1, cur - 1); p <= cur + 2; p++) {
            mkBtn(String(p), p, false, p === cur);
        }
    }

    const canNext = Boolean(data.nextPage) || (total > 0 && cur < total);
    mkBtn('Далее', cur + 1, !canNext);
}

function showLoadMore(next) {
    if (Number.isFinite(Number(next)) && Number(next) > 0) {
        nextCatalogPage = Number(next);
    }
    const staticBtn = document.getElementById('catalog-load-more-btn');
    if (staticBtn) {
        staticBtn.removeAttribute('hidden');
        staticBtn.style.display = '';
        staticBtn.removeAttribute('data-action');
        staticBtn.textContent = 'Подгрузить ещё';
    }
}

function showLoadMoreRefresh() {
    nextCatalogPage = null;
    const staticBtn = document.getElementById('catalog-load-more-btn');
    if (staticBtn) {
        staticBtn.removeAttribute('hidden');
        staticBtn.style.display = '';
        staticBtn.dataset.action = 'refresh';
        staticBtn.textContent = 'Загрузить ещё из 1688';
    }
}

function hideLoadMore() {
    nextCatalogPage = null;
    const staticBtn = document.getElementById('catalog-load-more-btn');
    if (staticBtn) {
        staticBtn.setAttribute('hidden', '');
        staticBtn.style.display = '';
        staticBtn.removeAttribute('data-action');
    }
    updateLoadMoreIndicator(false);
}

function updateCatalogKpi(status) {
    const dbSize = document.getElementById('kpi-db-size');
    const progress = document.getElementById('kpi-progress');
    const workers = document.getElementById('kpi-workers');
    const missingPrice = document.getElementById('kpi-missing-price');
    const goalRemaining = document.getElementById('kpi-goal-remaining');
    const workersMeta = document.getElementById('kpi-workers-meta');
    const refresh = document.getElementById('kpi-refresh');
    const refreshMeta = document.getElementById('kpi-refresh-meta');
    const refreshStatus = document.getElementById('refresh-status');
    const stubPill = document.getElementById('kpi-stub-pill');
    const stubEl = document.getElementById('kpi-stub');
    const idScanModeSelect = document.getElementById('idscan-mode-select');

    if (!status) return;

    // Sync idscan mode from server
    if (idScanModeSelect && status.idScan && status.idScan.mode) {
        const apiMode = String(status.idScan.mode);
        if (idScanModeSelect.value !== apiMode) {
            idScanModeSelect.value = apiMode;
        }
    }

    if (dbSize) dbSize.textContent = String(status.dbSize ?? '-');
    if (progress) {
        const pGoal = status.progressPct ?? 0;
        const pSoft = status.progressSoftPct ?? 0;
        const tested = status.scanTested ?? 0;
        const accepted = status.scanAccepted ?? 0;
        progress.textContent = `Прогресс: ${pGoal}% (цель) · ${pSoft}% (soft) · проверено: ${tested} · найдено: ${accepted}${status.building ? ' · идет сборка' : ''}`;
    }

    const ws = Array.isArray(status.workers) ? status.workers : [];
    if (workers) workers.textContent = String(status.workerCount ?? ws.length ?? '-');
    if (missingPrice) {
        const missing = status.missingPriceCount;
        missingPrice.textContent = (typeof missing === 'number') ? String(Math.max(0, missing)) : '-';
    }
    if (goalRemaining) {
        const goal = status.catalogMinGoal;
        const size = status.dbSize;
        if (typeof goal === 'number' && typeof size === 'number') {
            goalRemaining.textContent = String(Math.max(0, goal - size));
        } else {
            goalRemaining.textContent = '-';
        }
    }
    if (workersMeta) {
        const active = ws.filter(w => w && w.phase === 'running').length;
        workersMeta.textContent = `Активно: ${active}/${ws.length || status.workerCount || 0}`;
    }

    const stubStats = status.stubRepair || {};
    const stubRemaining = Number(stubStats.remaining ?? 0);
    const stubRepaired = Number(stubStats.repaired ?? 0);
    if (stubEl) {
        stubEl.textContent = `осталось ${stubRemaining} · +${stubRepaired}`;
    }
    if (stubPill) {
        stubPill.className = 'status-pill' + (stubRemaining > 0 ? ' status-pill--warn' : ' status-pill--go');
        const processed = Number(stubStats.processed ?? 0);
        const errors = Number(stubStats.errors ?? 0);
        stubPill.title = `Восстановлено: ${stubRepaired}, обработано: ${processed}, ошибок: ${errors}`;
    }

    const mr = status.manualRefresh || {};
    if (refresh) refresh.textContent = mr.running ? 'Идет' : 'Готово';
    if (refreshMeta) {
        if (mr.running) {
            refreshMeta.textContent = 'Ручное обновление выполняется...';
        } else if (mr.finishedAt) {
            refreshMeta.textContent = `Последний прирост: +${mr.added || 0}`;
        } else {
            refreshMeta.textContent = 'Ожидание запуска';
        }
    }
    if (refreshStatus) {
        if (mr.running) {
            const elapsedSec = manualRefreshRequestStartedAt
                ? Math.max(0, Math.floor((Date.now() - manualRefreshRequestStartedAt) / 1000))
                : 0;
            const suffix = manualRefreshLocalLimit ? ` · ${manualRefreshLocalLimit} карточек` : '';
            const modeTag = mr.mode ? ` · mode:${mr.mode}` : '';
            const profileTag = mr.quickProfile ? ` · profile:${mr.quickProfile}` : '';
            const timeoutTag = (mr.timeoutSec !== undefined && mr.timeoutSec !== null) ? ` · timeout:${mr.timeoutSec}с` : '';
            refreshStatus.textContent = `🔄 Быстро проверяем текущие карточки... ${elapsedSec}с${suffix}${modeTag}${profileTag}${timeoutTag}`;
        } else if (mr.error) {
            refreshStatus.textContent = `⚠️ Ошибка: ${mr.error}`;
            manualRefreshRequestStartedAt = 0;
            manualRefreshLocalLimit = null;
            document.querySelectorAll('.check-badge').forEach(b => b.remove());
        } else if (mr.finishedAt) {
            const durationSec = Number(mr.durationSec || 0) || (manualRefreshRequestStartedAt ? Math.max(0, Math.floor((Date.now() - manualRefreshRequestStartedAt) / 1000)) : 0);
            const modeTag = mr.mode ? ` · mode:${mr.mode}` : '';
            const profileTag = mr.quickProfile ? ` · profile:${mr.quickProfile}` : '';
            const timeoutTag = (mr.timeoutSec !== undefined && mr.timeoutSec !== null) ? ` · timeout:${mr.timeoutSec}с` : '';
            const probeTag = (mr.probedCount !== undefined && mr.probedCount !== null)
                ? ` · probe:${mr.probedCount}/${mr.requestedCount || 0}`
                : '';
            refreshStatus.textContent = `✅ Готово за ${durationSec}с: +${mr.added || 0}, удалено: ${mr.removed || 0}, проверено: ${mr.checked || 0}${modeTag}${profileTag}${timeoutTag}${probeTag}`;
            // Instant DOM removal for deleted cards with animation
            if (Array.isArray(mr.removedIds) && mr.removedIds.length > 0) {
                mr.removedIds.forEach(oid => {
                    const card = document.querySelector(`[data-offer-id="${oid}"]`);
                    if (card) {
                        card.style.opacity = '0';
                        card.style.transition = 'opacity 0.3s ease-out';
                        setTimeout(() => card.remove(), 300);
                    }
                });
            }
            // Clear check badges
            document.querySelectorAll('.check-badge').forEach(b => b.remove());
            manualRefreshRequestStartedAt = 0;
            manualRefreshLocalLimit = null;
        }
    }

    const shouldRefreshCatalogView = currentMode === 'catalog' && !loading && !loadMoreInProgress && !pagerInProgress;
    const manualRefreshFinishedAt = mr.finishedAt ? Number(mr.finishedAt) : null;
    if (shouldRefreshCatalogView && manualRefreshFinishedAt && manualRefreshFinishedAt !== lastManualRefreshFinishedAt) {
        lastManualRefreshFinishedAt = manualRefreshFinishedAt;
        // Only full refresh if there are new items added; else just show removed count
        if ((mr.added || 0) > 0) {
            refreshCatalogViewAfterBackgroundUpdate(status).catch(() => {});
        }
    }

    if (typeof status.dbSize === 'number') {
        if (lastCatalogDbSize === null) {
            lastCatalogDbSize = status.dbSize;
        } else if (status.dbSize > lastCatalogDbSize && shouldRefreshCatalogView) {
            lastCatalogDbSize = status.dbSize;
            refreshCatalogViewAfterBackgroundUpdate(status).catch(() => {});
        }
    }

    // ETA / throughput pills
    const throughputPill = document.getElementById('kpi-throughput-pill');
    const throughputEl   = document.getElementById('kpi-throughput');
    const etaPill        = document.getElementById('kpi-eta-pill');
    const etaEl          = document.getElementById('kpi-eta');
    const tpm = status.throughputItemsPerMin;
    if (throughputEl) {
        throughputEl.textContent = (typeof tpm === 'number' && tpm > 0)
            ? (tpm >= 1000 ? (tpm / 1000).toFixed(1) + 'k' : Math.round(tpm).toString())
            : '0';
    }
    if (throughputPill) {
        throughputPill.className = 'status-pill' + ((typeof tpm === 'number' && tpm > 0) ? ' status-pill--go' : ' status-pill--muted');
    }
    const etaSec = status.etaToGoalSec;
    if (etaEl) {
        etaEl.textContent = formatEtaSec(etaSec);
    }
    if (etaPill) {
        let etaClass = 'status-pill';
        if (typeof etaSec === 'number' && etaSec > 0) {
            etaClass += etaSec < 3600 ? ' status-pill--go' : (etaSec < 86400 ? '' : ' status-pill--warn');
        } else {
            etaClass += ' status-pill--muted';
        }
        etaPill.className = etaClass;
    }

    updateParsingIndicator(loading, status);
}

async function refreshCatalogViewAfterBackgroundUpdate(status = null) {
    if (refreshFollowInProgress) return;
    refreshFollowInProgress = true;
    const st = document.getElementById('refresh-status');
    try {
        fastCatalogPageCache.clear();
        fetchJsonWithRetry('/api/price/backfill?limit=240', { method: 'POST' }, 1).catch(() => {});

        const targetPage = Math.max(1, Number(currentPage) || 1);
        let data = await fetchCatalogPageFast(targetPage, QUICK_LOAD_BATCH, 2, false);
        if ((!data || !data.ok) && targetPage !== 1) {
            data = await fetchCatalogPageFast(1, QUICK_LOAD_BATCH, 2, false);
        }
        if (data && data.ok) {
            syncCatalogPaginationState(data);
            renderItems(data.items, true);
            updateCatalogCursorFromItems(data.items, true);
            renderCatalogMeta(data);
            renderPager(data);
            if (nextCatalogPage) {
                showLoadMore(nextCatalogPage);
                prefetchCatalogWindow(nextCatalogPage, QUICK_LOAD_BATCH, 4);
                prefetchCatalogCursorWindow(2, QUICK_LOAD_BATCH);
            } else {
                showLoadMoreRefresh();
            }
        }
        if (st && status?.manualRefresh?.finishedAt) {
            const mr = status?.manualRefresh || {};
            const modeTag = mr.mode ? ` · mode:${mr.mode}` : '';
            const profileTag = mr.quickProfile ? ` · profile:${mr.quickProfile}` : '';
            const timeoutTag = (mr.timeoutSec !== undefined && mr.timeoutSec !== null) ? ` · timeout:${mr.timeoutSec}с` : '';
            const probeTag = (mr.probedCount !== undefined && mr.probedCount !== null)
                ? ` · probe:${mr.probedCount}/${mr.requestedCount || 0}`
                : '';
            st.textContent = `Готово за ${mr.durationSec || 0}с: +${mr.added || 0}, удалено: ${mr.removed || 0}, проверено: ${mr.checked || 0}${modeTag}${profileTag}${timeoutTag}${probeTag}`;
        }
    } finally {
        refreshFollowInProgress = false;
    }
}

async function fetchCatalogStatus() {
    if (loading || loadMoreInProgress || pagerInProgress) return;
    try {
        const j = await fetchJsonWithTimeout('/api/catalog/status', {}, 5000);
        updateCatalogKpi(j);
    } catch (_) {
        // silent polling failure
    }
}

function startCatalogStatusPolling() {
    if (catalogStatusTimer) clearInterval(catalogStatusTimer);
    fetchCatalogStatus();
    catalogStatusTimer = setInterval(fetchCatalogStatus, 2000);
}

// ────── NEW: Statistics, Alerts, Export Functions ──────────

function showToast(message, type = 'info', duration = 3000) {
    const container = document.getElementById('toast-container');
    if (!container) return;
    
    const toast = document.createElement('div');
    toast.style.cssText = `
        background: ${type === 'error' ? '#f44336' : type === 'success' ? '#4caf50' : '#2196f3'};
        color: white;
        padding: 12px 16px;
        border-radius: 4px;
        box-shadow: 0 2px 8px rgba(0,0,0,0.2);
        font-size: 14px;
        z-index: 10000;
    `;
    toast.textContent = message;
    container.appendChild(toast);
    
    // Play sound notification
    playNotificationSound(type);
    
    setTimeout(() => {
        toast.style.opacity = '0';
        toast.style.transition = 'opacity 0.3s';
        setTimeout(() => toast.remove(), 300);
    }, duration);
}

function playNotificationSound(type = 'info') {
    try {
        // Create a simple beep using Web Audio API
        const ctx = new (window.AudioContext || window.webkitAudioContext)();
        const osc = ctx.createOscillator();
        const gain = ctx.createGain();
        
        osc.connect(gain);
        gain.connect(ctx.destination);
        
        const freq = type === 'error' ? 300 : type === 'success' ? 800 : 600;
        osc.frequency.value = freq;
        
        gain.gain.setValueAtTime(0.1, ctx.currentTime);
        gain.gain.exponentialRampToValueAtTime(0.01, ctx.currentTime + 0.1);
        
        osc.start(ctx.currentTime);
        osc.stop(ctx.currentTime + 0.1);
    } catch (e) {
        // Audio context not available or user denied permission
    }
}

async function loadModeStats() {
    try {
        const response = await fetch('/api/mode/stats');
        const data = await response.json();
        
        const tbody = document.getElementById('stats-table-body');
        if (!tbody || !data.modes) return;
        
        let html = '';
        for (const [mode, stat] of Object.entries(data.modes)) {
            const activeBadge = stat.active ? '✓' : '—';
            html += `
                <tr style="border-bottom: 1px solid #ddd;">
                    <td style="padding: 8px; border: 1px solid #ddd; font-weight: bold;">${mode}</td>
                    <td style="padding: 8px; border: 1px solid #ddd; text-align: center;">${stat.switches}</td>
                    <td style="padding: 8px; border: 1px solid #ddd; text-align: center;">${stat.totalTimeSeconds}</td>
                    <td style="padding: 8px; border: 1px solid #ddd; text-align: center;">${stat.errors}</td>
                    <td style="padding: 8px; border: 1px solid #ddd; text-align: center;">${activeBadge}</td>
                </tr>
            `;
        }
        tbody.innerHTML = html || '<tr><td colspan="5" style="padding: 10px; text-align: center;">Нет данных</td></tr>';
        
        // Render charts
        renderModeCharts(data.modes);
    } catch (e) {
        console.error('Failed to load mode stats:', e);
        showToast('Ошибка загрузки статистики', 'error');
    }
}

function renderModeCharts(modes) {
    try {
        // Time chart
        const timeCanvas = document.getElementById('timeChart');
        if (timeCanvas && Chart) {
            if (window.timeChartInstance) window.timeChartInstance.destroy();
            
            const timeCtx = timeCanvas.getContext('2d');
            window.timeChartInstance = new Chart(timeCtx, {
                type: 'bar',
                data: {
                    labels: Object.keys(modes).map(m => m.charAt(0).toUpperCase() + m.slice(1)),
                    datasets: [{
                        label: 'Время активности (сек',
                        data: Object.values(modes).map(m => m.totalTimeSeconds),
                        backgroundColor: ['#ff9800', '#2196f3'],
                        borderColor: ['#f57c00', '#1565c0'],
                        borderWidth: 1,
                    }]
                },
                options: {
                    responsive: true,
                    maintainAspectRatio: false,
                    indexAxis: 'y',
                    plugins: { legend: { display: false } },
                    scales: { x: { beginAtZero: true } }
                }
            });
            timeCanvas.style.height = '150px';
        }
        
        // Error chart
        const errorCanvas = document.getElementById('errorChart');
        if (errorCanvas && Chart) {
            if (window.errorChartInstance) window.errorChartInstance.destroy();
            
            const errorCtx = errorCanvas.getContext('2d');
            window.errorChartInstance = new Chart(errorCtx, {
                type: 'pie',
                data: {
                    labels: Object.keys(modes).map(m => m.charAt(0).toUpperCase() + m.slice(1)),
                    datasets: [{
                        data: Object.values(modes).map(m => m.errors || 0),
                        backgroundColor: ['#ff9800', '#2196f3'],
                        borderColor: ['#f57c00', '#1565c0'],
                        borderWidth: 1,
                    }]
                },
                options: {
                    responsive: true,
                    maintainAspectRatio: false,
                    plugins: {
                        legend: { position: 'bottom' },
                        tooltip: { callbacks: { label: ctx => ctx.label + ': ' + ctx.parsed } }
                    }
                }
            });
            errorCanvas.style.height = '150px';
        }
    } catch (e) {
        console.error('Failed to render charts:', e);
    }
}

async function loadModeRecommendation() {
    try {
        const response = await fetch('/api/mode/recommend');
        const data = await response.json();
        
        const box = document.getElementById('recommend-box');
        if (!box || !data.ok) {
            box && (box.innerHTML = '<p style="color: #f44336;">Ошибка: ' + (data.error || 'неизвестная') + '</p>');
            return;
        }
        
        const current = data.currentMode;
        const recommended = data.recommendedMode;
        const isSame = current === recommended;
        
        let html = `
            <p><strong>Текущий:</strong> <code style="background: #f0f0f0; padding: 2px 6px; border-radius: 3px;">${current}</code></p>
            <p><strong>Рекомендуемый:</strong> 
                <code style="background: ${isSame ? '#c8e6c9' : '#fff9c4'}; padding: 2px 6px; border-radius: 3px; font-weight: bold;">
                    ${recommended}
                </code>
                ${isSame ? ' ✓' : ' ⚠️'}
            </p>
            <hr style="margin: 10px 0; border: none; border-top: 1px solid #ddd;">
            <ul style="margin: 8px 0; padding-left: 20px; font-size: 12px;">
        `;
        
        data.reasons.forEach(r => {
            html += `<li style="margin: 4px 0;">${r}</li>`;
        });
        
        html += `
            </ul>
            <p style="margin-top: 10px; font-size: 12px; color: #666;">
                <strong>Метрики:</strong><br>
                БД: ${data.metrics.dbSize} • Заглушек: ${data.metrics.stubsRemaining} • Ошибок: ${data.metrics.repairErrors}
            </p>
        `;
        
        box.innerHTML = html;
    } catch (e) {
        console.error('Failed to load recommendation:', e);
        showToast('Ошибка загрузки рекомендации', 'error');
    }
}

async function loadModeHistory() {
    try {
        const response = await fetch('/api/mode/history');
        const data = await response.json();
        
        const timeline = document.getElementById('history-timeline');
        if (!timeline || !data.history || data.history.length === 0) {
            timeline && (timeline.innerHTML = '<p style="color: #999; text-align: center;">История пуста</p>');
            return;
        }
        
        let html = '';
        [...data.history].reverse().forEach((event, idx) => {
            const date = new Date(event.timestamp * 1000).toLocaleString('ru-RU', { 
                month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' 
            });
            html += `
                <div style="margin-bottom: 8px; padding: 8px; background: #f5f5f5; border-left: 3px solid #2196f3; border-radius: 2px;">
                    <strong>${event.fromMode} → ${event.toMode}</strong> 
                    <span style="color: #999; font-size: 11px;">${date}</span><br>
                    <span style="font-size: 12px; color: #666;">БД: ${event.dbSize} • Заглушек: ${event.stubsRemaining} • Восстановлено: ${event.stubsRepaired}</span>
                </div>
            `;
        });
        
        timeline.innerHTML = html;
    } catch (e) {
        console.error('Failed to load history:', e);
    }
}

async function exportToCSV() {
    try {
        const stats = await fetch('/api/mode/stats').then(r => r.json());
        const history = await fetch('/api/mode/history').then(r => r.json());
        
        let csv = 'Статистика режимов\n';
        csv += 'Режим,Переключений,Время (сек),Ошибок\n';
        
        for (const [mode, stat] of Object.entries(stats.modes)) {
            csv += `${mode},${stat.switches},${stat.totalTimeSeconds},${stat.errors}\n`;
        }
        
        csv += '\n\nИстория смен\n';
        csv += 'Время,От,К,БД,Заглушек,Восстановлено\n';
        
        if (history.history) {
            history.history.forEach(h => {
                const date = new Date(h.timestamp * 1000).toISOString();
                csv += `${date},${h.fromMode},${h.toMode},${h.dbSize},${h.stubsRemaining},${h.stubsRepaired}\n`;
            });
        }
        
        downloadFile(csv, 'mode-statistics.csv', 'text/csv');
        showToast('CSV экспортирован ✓', 'success');
    } catch (e) {
        console.error('Failed to export CSV:', e);
        showToast('Ошибка экспорта CSV', 'error');
    }
}

async function exportToJSON() {
    try {
        const stats = await fetch('/api/mode/stats').then(r => r.json());
        const history = await fetch('/api/mode/history').then(r => r.json());
        const recommend = await fetch('/api/mode/recommend').then(r => r.json());
        
        const exportData = {
            exportedAt: new Date().toISOString(),
            currentMode: stats.currentMode,
            statistics: stats.modes,
            history: history.history,
            recommendation: {
                recommended: recommend.recommendedMode,
                reasons: recommend.reasons,
                metrics: recommend.metrics,
            }
        };
        
        downloadFile(JSON.stringify(exportData, null, 2), 'mode-statistics.json', 'application/json');
        showToast('JSON экспортирован ✓', 'success');
    } catch (e) {
        console.error('Failed to export JSON:', e);
        showToast('Ошибка экспорта JSON', 'error');
    }
}

function downloadFile(content, filename, mimeType) {
    const blob = new Blob([content], { type: mimeType });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    URL.revokeObjectURL(url);
}

async function resetModeStats() {
    if (!confirm('Сбросить всю статистику режимов? История будет сохранена.')) return;
    
    try {
        const response = await fetch('/api/mode/reset-stats', { method: 'POST' });
        const data = await response.json();
        
        if (data.ok) {
            showToast('Статистика сброшена ✓', 'success');
            loadModeStats();
            loadModeRecommendation();
        } else {
            showToast('Ошибка сброса: ' + data.error, 'error');
        }
    } catch (e) {
        console.error('Failed to reset stats:', e);
        showToast('Ошибка сброса статистики', 'error');
    }
}

document.addEventListener('DOMContentLoaded', () => {
    // Stats panel toggle
    const toggleStatsBtn = document.getElementById('toggle-stats-btn');
    const toggleRecommendBtn = document.getElementById('toggle-recommend-btn');
    const closeStatsBtn = document.getElementById('close-stats-btn');
    const statsPanel = document.getElementById('stats-panel');
    
    if (toggleStatsBtn && statsPanel) {
        toggleStatsBtn.addEventListener('click', () => {
            if (statsPanel.style.display === 'none') {
                statsPanel.style.display = 'block';
                loadModeStats();
                loadModeRecommendation();
                loadModeHistory();
            } else {
                statsPanel.style.display = 'none';
            }
        });
    }
    
    if (toggleRecommendBtn && statsPanel) {
        toggleRecommendBtn.addEventListener('click', () => {
            if (statsPanel.style.display === 'none') {
                statsPanel.style.display = 'block';
                loadModeRecommendation();
            }
        });
    }
    
    if (closeStatsBtn && statsPanel) {
        closeStatsBtn.addEventListener('click', () => {
            statsPanel.style.display = 'none';
        });
    }
    
    // Export buttons
    const exportCsvBtn = document.getElementById('export-csv-btn');
    const exportJsonBtn = document.getElementById('export-json-btn');
    const resetStatsBtn = document.getElementById('reset-stats-btn');
    
    if (exportCsvBtn) {
        exportCsvBtn.addEventListener('click', exportToCSV);
    }
    if (exportJsonBtn) {
        exportJsonBtn.addEventListener('click', exportToJSON);
    }
    if (resetStatsBtn) {
        resetStatsBtn.addEventListener('click', resetModeStats);
    }
});
