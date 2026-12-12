/**
 * Storefront behaviour: plain-English search with live suggestions, instant
 * inventory filters, and the payment estimator. Every form still works as a
 * normal GET without this file.
 */
(function () {
    'use strict';

    var $$ = function (sel, root) { return Array.prototype.slice.call((root || document).querySelectorAll(sel)); };

    function el(tag, cls, text) {
        var node = document.createElement(tag);
        if (cls) node.className = cls;
        if (text != null) node.textContent = text;
        return node;
    }

    function track(name, data) {
        var a = window.MarshallAnalytics;
        if (a && a.event) a.event(name, data, true);
    }

    /* ---------- Smart search ---------- */
    var searchCount = 0;

    function setupSearch(form) {
        var input = form.querySelector('input[type="search"]');
        var endpoint = form.getAttribute('data-smart-search');
        if (!input || !endpoint) return;
        var id = 'smart-search-panel-' + (++searchCount);
        var panel = el('div', 'search-panel');
        panel.id = id;
        panel.hidden = true;
        panel.setAttribute('role', 'region');
        panel.setAttribute('aria-label', 'Search suggestions');
        form.appendChild(panel);
        var status = el('div', 'visually-hidden');
        status.setAttribute('role', 'status');
        form.appendChild(status);

        var timer = 0, controller = null, lastQuery = null;

        function close() { panel.hidden = true; }

        function render(data, query) {
            panel.textContent = '';
            if (query && data.chips && data.chips.length) {
                var understood = el('div', 'search-understood');
                understood.appendChild(el('span', '', 'Looking for'));
                data.chips.forEach(function (c) { understood.appendChild(el('span', 'chip', c)); });
                panel.appendChild(understood);
            }
            (data.vehicles || []).forEach(function (v) {
                var a = el('a', 'search-hit plain-link');
                a.href = v.url;
                var img = el('img');
                img.src = v.image; img.alt = ''; img.width = 84; img.height = 63;
                var body = el('span');
                body.appendChild(el('strong', '', v.title));
                var bits = [v.mileage];
                if (v.title_status) bits.push(v.title_status.charAt(0).toUpperCase() + v.title_status.slice(1) + ' title');
                body.appendChild(el('small', '', bits.filter(Boolean).join(' · ')));
                a.appendChild(img); a.appendChild(body); a.appendChild(el('b', '', v.price));
                panel.appendChild(a);
            });
            var all = el('a', 'search-all');
            all.href = data.url || form.action;
            all.textContent = data.total
                ? (query ? 'See ' + data.total + (data.total === 1 ? ' match' : ' matches') : 'See all inventory')
                : 'No match right now. See the closest cars';
            panel.appendChild(all);
            status.textContent = query ? (data.total || 'No') + ' matching cars' : '';
            panel.hidden = false;
        }

        function lookup() {
            var query = input.value.trim();
            if (query === lastQuery && panel.childNodes.length) { panel.hidden = false; return; }
            if (controller) controller.abort();
            controller = new AbortController();
            fetch(endpoint + '?q=' + encodeURIComponent(query), { signal: controller.signal, headers: { Accept: 'application/json' } })
                .then(function (r) { if (!r.ok) throw new Error('search'); return r.json(); })
                .then(function (data) {
                    lastQuery = query;
                    if (form.contains(document.activeElement)) render(data, query);
                })
                .catch(function (err) { if (err.name !== 'AbortError') close(); });
        }

        input.addEventListener('input', function () { clearTimeout(timer); timer = setTimeout(lookup, 160); });
        input.addEventListener('focus', function () { if (input.value.trim() || form.closest('dialog')) lookup(); });
        form.addEventListener('keydown', function (e) {
            if (e.key === 'Escape' && !panel.hidden && !form.closest('dialog')) { close(); input.focus(); close(); return; }
            if (e.key !== 'ArrowDown' && e.key !== 'ArrowUp') return;
            var links = panel.hidden ? [] : $$('a', panel);
            if (!links.length) return;
            e.preventDefault();
            var i = links.indexOf(document.activeElement) + (e.key === 'ArrowDown' ? 1 : -1);
            if (i < 0) input.focus(); else links[Math.min(i, links.length - 1)].focus();
        });
        form.addEventListener('focusout', function () {
            setTimeout(function () { if (!form.contains(document.activeElement)) close(); }, 0);
        });
        form.addEventListener('submit', function () { track('search', { search_term: input.value.trim() }); });
    }

    function setupSearchDialog() {
        var dialog = document.getElementById('site-search');
        if (!dialog || !dialog.showModal) return;
        function open() { if (!dialog.open) { dialog.showModal(); dialog.querySelector('input').focus(); } }
        $$('[data-open-search]').forEach(function (b) { b.hidden = false; b.addEventListener('click', open); });
        dialog.addEventListener('click', function (e) { if (e.target === dialog) dialog.close(); });
        document.addEventListener('keydown', function (e) {
            var typing = e.target.closest && e.target.closest('input, textarea, select, [contenteditable]');
            if (e.key === '/' && !typing && !e.metaKey && !e.ctrlKey && !e.altKey) { e.preventDefault(); open(); }
        });
    }

    /* ---------- Instant inventory filters ---------- */
    function setupFilters() {
        var form = document.querySelector('form[data-instant-filters]');
        var results = document.getElementById('inventory-results');
        if (!form || !results || !window.fetch) return;
        var controller = null, timer = 0;

        function urlFromForm() {
            var params = new URLSearchParams();
            new FormData(form).forEach(function (value, key) {
                value = String(value).trim();
                if (value && !(key === 'sort' && value === 'newest')) params.append(key, value);
            });
            var qs = params.toString();
            return form.getAttribute('action') + (qs ? '?' + qs : '');
        }

        // main.js records real submits; these are the changes that apply on their own.
        function applyFilters() {
            var fd = new FormData(form), data = {};
            ['make', 'body_style', 'title_status', 'min_price', 'max_price', 'max_mileage', 'sort'].forEach(function (k) { data[k] = fd.get(k) || ''; });
            data.search_term = fd.get('q') || '';
            track('inventory_filter', data);
            load(urlFromForm(), true);
        }

        function load(url, push) {
            if (controller) controller.abort();
            controller = new AbortController();
            results.setAttribute('aria-busy', 'true');
            fetch(url, { signal: controller.signal })
                .then(function (r) { if (!r.ok) throw new Error('filter'); return r.text(); })
                .then(function (html) {
                    var next = new DOMParser().parseFromString(html, 'text/html');
                    var fresh = next.getElementById('inventory-results');
                    if (!fresh) throw new Error('filter');
                    var swap = function () {
                        results.replaceChildren.apply(results, Array.prototype.slice.call(fresh.childNodes));
                        results.removeAttribute('aria-busy');
                        if (window.VehicleTools) window.VehicleTools.bindCardControls();
                    };
                    if (push) history.pushState({ filters: true }, '', url);
                    document.title = next.title;
                    var calm = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
                    if (document.startViewTransition && !calm) document.startViewTransition(swap); else swap();
                })
                .catch(function (err) { if (err.name !== 'AbortError') window.location.href = url; });
        }

        form.addEventListener('change', function () { clearTimeout(timer); applyFilters(); });
        form.addEventListener('input', function (e) {
            if (e.target.type !== 'number') return;
            clearTimeout(timer);
            timer = setTimeout(applyFilters, 600);
        });
        form.addEventListener('submit', function (e) { e.preventDefault(); clearTimeout(timer); load(urlFromForm(), true); });
        window.addEventListener('popstate', function () { window.location.reload(); });
    }

    /* ---------- Payment estimator (vehicle page) ----------
       <form data-payment-estimator data-price="6999"> with inputs named down,
       apr, months and an [data-estimate] output. No rate is assumed: the result
       stays hidden until the shopper enters an APR. */
    function setupEstimator(form) {
        var price = Number(form.getAttribute('data-price'));
        var out = form.querySelector('[data-estimate]');
        var detail = form.querySelector('[data-estimate-detail]');
        if (!(price > 0) || !out) return;
        var usd = new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD', maximumFractionDigits: 0 });
        function update() {
            var down = Math.min(Math.max(Number(form.elements.down.value) || 0, 0), price);
            var months = Number(form.elements.months.value);
            var aprText = form.elements.apr.value.trim();
            var apr = Number(aprText);
            $$('[data-value-of]', form).forEach(function (n) {
                var name = n.getAttribute('data-value-of');
                n.textContent = name === 'down' ? usd.format(down) : months + ' months';
            });
            if (!aprText || !isFinite(apr) || apr < 0 || apr > 100) {
                out.textContent = 'Enter an APR';
                if (detail) detail.textContent = 'Use the rate a lender quoted you.';
                return;
            }
            var principal = price - down, r = apr / 1200;
            var pay = r ? principal * r / (1 - Math.pow(1 + r, -months)) : principal / months;
            out.textContent = usd.format(pay) + '/mo';
            if (detail) detail.textContent = usd.format(principal) + ' financed for ' + months + ' months at ' + apr + '% APR. Total of payments ' + usd.format(pay * months) + '.';
        }
        form.addEventListener('input', update);
        form.addEventListener('change', function () { if (form.elements.apr.value.trim()) track('payment_calculated', { vehicle_price: price }); });
        form.addEventListener('submit', function (e) { e.preventDefault(); update(); });
        update();
    }

    /* The financing pages load no third-party scripts, so Bootstrap's menu
       toggle is missing there. */
    function setupMenuFallback() {
        // financing.js brings its own toggle on the application form.
        if (document.querySelector('script[src*="bootstrap.bundle"], script[src*="js/financing.js"]')) return;
        $$('.navbar-toggler').forEach(function (btn) {
            var menu = document.getElementById(btn.getAttribute('aria-controls'));
            if (!menu) return;
            btn.addEventListener('click', function () {
                btn.setAttribute('aria-expanded', String(menu.classList.toggle('show')));
            });
        });
    }

    $$('form[data-smart-search]').forEach(setupSearch);
    setupSearchDialog();
    setupFilters();
    $$('form[data-payment-estimator]').forEach(setupEstimator);
    setupMenuFallback();
})();
