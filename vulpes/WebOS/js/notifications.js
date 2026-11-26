// Desktop notifications from X11 apps (Firefox, notify-send...).
// apps.py owns org.freedesktop.Notifications on the container's session bus
// and streams every notification here over Server-Sent Events. Clicking a
// card sends the "default" action back to the app (Firefox then switches to
// the tab that sent it) and raises that app's window in Vulpes.
Vulpes.notifications = (() => {
    const cards = new Map();   // id -> { el, n, native }
    const MAX_CARDS = 5;
    let source = null;
    let box = null;
    let retry = 1000;

    const post = (path, json = {}) => fetch(Vulpes.APPS_API_BASE + path, {
        method: 'POST',
        headers: { ...Vulpes.api.getAuthHeaders(), 'Content-Type': 'application/json' },
        body: JSON.stringify(json),
    }).catch(() => {});

    function container() {
        if (!box) {
            box = document.createElement('div');
            box.id = 'notifications';
            box.className = 'notifications';
            box.setAttribute('aria-live', 'polite');
            document.body.appendChild(box);
        }
        return box;
    }

    // Window of the app that sent the notification: desktop-entry hint first
    // (Firefox sends "firefox"), then the app name.
    function appWindow(n) {
        const wins = Vulpes.wm.windows.filter(w => !w.closed && !w.isSurface);
        const entry = (n.desktopEntry || '').toLowerCase().replace(/\.desktop$/, '');
        const name = (n.app || '').toLowerCase();
        return wins.find(w => entry && (w.app.id || '').toLowerCase() === entry)
            || wins.find(w => name && (w.app.name || '').toLowerCase().includes(name))
            || wins.find(w => entry && (w.app.name || '').toLowerCase().includes(entry))
            || null;
    }

    function activate(n, key = 'default') {
        post(`/notifications/${n.id}/action`, { key });
        const win = appWindow(n);
        if (win) Vulpes.wm.focus(win);
        remove(n.id);
    }

    function dismiss(id) {
        post(`/notifications/${id}/close`);
        remove(id);
    }

    function remove(id) {
        const c = cards.get(id);
        if (!c) return;
        cards.delete(id);
        if (c.native) try { c.native.close(); } catch (e) {}
        c.el.classList.remove('show');
        setTimeout(() => c.el.remove(), 200);
    }

    // No icon in the notification: use the launcher icon of the app that sent it
    function appIcon(n) {
        const entry = (n.desktopEntry || '').toLowerCase().replace(/\.desktop$/, '');
        const name = (n.app || '').toLowerCase();
        const app = (Vulpes.applications || []).find(a => entry && (a.id || '').toLowerCase() === entry)
            || (Vulpes.applications || []).find(a => name && (a.name || '').toLowerCase() === name);
        return app && app.icon || '';
    }

    function render(n) {
        const esc = Vulpes.escape;
        const src = n.icon || appIcon(n);
        const icon = src ? `<img class="notif-icon" src="${esc(src)}" alt="">` : '';
        const buttons = (n.actions || []).filter(a => a.key !== 'default' && a.label);
        return `
            ${icon}
            <div class="notif-main">
                <div class="notif-head">
                    <span class="notif-app">${esc(n.app || 'Notification')}</span>
                    <button class="notif-close" title="Dismiss" aria-label="Dismiss">&times;</button>
                </div>
                ${n.summary ? `<div class="notif-summary">${esc(n.summary)}</div>` : ''}
                ${n.body ? `<div class="notif-body">${esc(n.body)}</div>` : ''}
                ${buttons.length ? `<div class="notif-actions">${buttons.map(a =>
                    `<button data-key="${esc(a.key)}">${esc(a.label)}</button>`).join('')}</div>` : ''}
            </div>`;
    }

    function show(n) {
        let c = cards.get(n.id);
        if (!c) {
            const el = document.createElement('div');
            el.className = 'notif';
            el.setAttribute('role', 'alert');
            el.addEventListener('click', (e) => {
                const card = cards.get(Number(el.dataset.id));
                if (!card) return;
                if (e.target.closest('.notif-close')) return dismiss(card.n.id);
                const btn = e.target.closest('button[data-key]');
                askNativePermission();
                activate(card.n, btn ? btn.dataset.key : 'default');
            });
            container().prepend(el);
            requestAnimationFrame(() => el.classList.add('show'));
            c = { el, n, native: null };
            cards.set(n.id, c);
        }
        c.n = n;
        c.el.dataset.id = n.id;
        c.el.classList.toggle('critical', n.urgency === 2);
        c.el.innerHTML = render(n);
        // the server closes expiring ones; this is only a fallback if the stream drops
        clearTimeout(c.timer);
        if (n.expiresIn) c.timer = setTimeout(() => remove(n.id), n.expiresIn + 5000);
        while (cards.size > MAX_CARDS) remove(cards.keys().next().value);
        if (document.hidden) showNative(c);
    }

    // Native browser notification while the Vulpes tab is in the background.
    // Permission is only asked from a click on a card, never on page load.
    function nativeAllowed() {
        return window.isSecureContext && 'Notification' in window && Notification.permission === 'granted';
    }

    function askNativePermission() {
        if (window.isSecureContext && 'Notification' in window && Notification.permission === 'default') {
            try { Notification.requestPermission(); } catch (e) {}
        }
    }

    function showNative(c) {
        if (!nativeAllowed()) return;
        try {
            const n = c.n;
            if (c.native) c.native.close();
            c.native = new Notification(n.summary || n.app || 'Vulpes', {
                body: n.body || '', icon: n.icon || undefined, tag: `vulpes-${n.id}`,
            });
            c.native.onclick = () => { window.focus(); activate(n); };
        } catch (e) {}
    }

    function start() {
        if (source || !window.EventSource) return;
        source = new EventSource(Vulpes.APPS_API_BASE + '/notifications/stream');
        source.addEventListener('hello', () => { retry = 1000; });
        source.addEventListener('notify', (e) => { try { show(JSON.parse(e.data)); } catch (err) {} });
        source.addEventListener('close', (e) => { try { remove(JSON.parse(e.data).id); } catch (err) {} });
        source.onerror = () => {
            // EventSource retries by itself on network errors; a 403 (expired
            // session) closes it for good, so reconnect with a backoff.
            if (source.readyState === EventSource.CLOSED) {
                source = null;
                setTimeout(start, retry);
                retry = Math.min(retry * 2, 30000);
            }
        };
    }

    return { start, dismiss };
})();
