/* Presence lighting: the Vacation Mode card (switch, refresh) and the slot editor
 * (Starts switch, brightness steppers, live checks, hold to remove).
 * ES5: the kiosk is an Android 9 WebView. */
(function () {
    'use strict';

    // The SDK runtime's CSRF cookie is app-prefixed and HttpOnly, so the token comes
    // from the page: data-csrf on the card, or a form's hidden input.
    function csrf() {
        var d = document.querySelector('[data-csrf]');
        if (d && d.getAttribute('data-csrf')) return d.getAttribute('data-csrf');
        var el = document.querySelector('input[name=csrfmiddlewaretoken]');
        if (el) return el.value;
        var m = document.cookie.match(/(?:^|;\s*)csrftoken=([^;]+)/);
        return m ? decodeURIComponent(m[1]) : '';
    }
    function post(url, body) {
        return fetch(url, {
            method: 'POST', credentials: 'same-origin', body: body,
            headers: {'X-CSRFToken': csrf(), 'X-Requested-With': 'fetch'}
        });
    }
    function toast(msg, level) { if (window.bdh && window.bdh.toast) window.bdh.toast(msg, level || 'info'); }

    /* --- the card on the Vacation Mode page ------------------------------------- */
    // <section id="livedin" class="li-card" data-url="card/" data-toggle="toggle/">
    var LiCard = {
        el: null,
        init: function (el) {
            if (!el || LiCard.el) return;
            LiCard.el = el;
            el.addEventListener('click', function (e) {
                var btn = e.target.closest ? e.target.closest('[data-li-toggle]') : null;
                if (!btn || btn.disabled) return;
                LiCard.toggle(btn);
            });
        },
        toggle: function (btn) {
            var want = btn.getAttribute('data-li-toggle');
            btn.classList.add('busy');
            var fd = new FormData();
            fd.append('enabled', want);
            post(LiCard.el.getAttribute('data-toggle'), fd).then(function (r) {
                if (r.ok) return r.text().then(function (html) {
                    LiCard.el.innerHTML = html;
                    toast(want === '1' ? 'Presence lighting is on' : 'Presence lighting is off', 'success');
                });
                return r.json().then(function (d) { throw new Error(d.error || 'Couldn\u2019t change it'); },
                                     function () { throw new Error('Couldn\u2019t change it. Try again.'); });
            }).catch(function (err) {
                btn.classList.remove('busy');
                toast(err && err.message ? err.message : 'Couldn\u2019t change it. Try again.', 'error');
            });
        },
        refresh: function () {
            if (!LiCard.el || document.hidden) return;
            if (LiCard.el.querySelector('.busy')) return;
            fetch(LiCard.el.getAttribute('data-url'), {credentials: 'same-origin'}).then(function (r) {
                return r.ok ? r.text() : null;
            }).then(function (html) {
                if (html !== null && !LiCard.el.querySelector('.busy')) LiCard.el.innerHTML = html;
            }).catch(function () {});
        }
    };
    window.LiCard = LiCard;

    /* --- the slot editor --------------------------------------------------------- */
    function initEditor(form) {
        var save = form.querySelector('[data-save]');
        var sum = form.querySelector('.li-savebar .s');
        var usually = document.getElementById('li-usually');
        var bar = form.querySelector('.li-savebar');
        // A failed save starts with the server's count; Save looks disabled until it's 0.
        var problems = form.hasAttribute('data-dirty') ? (parseInt(form.getAttribute('data-problems'), 10) || 0) : 0;
        var startSum = sum.innerHTML;
        var failed = form.hasAttribute('data-dirty');
        function blocked() {
            if (problems > 0) save.setAttribute('aria-disabled', 'true');
            else save.removeAttribute('aria-disabled');
        }
        // An existing slot's bar appears with the first change (the back link is the way out before that).
        function reveal() { if (bar.hidden) bar.hidden = false; }
        form.addEventListener('input', reveal);
        form.addEventListener('change', reveal);

        // Starts: at a time / after a slot.
        function syncMode() {
            var mode = (form.querySelector('input[name=mode]:checked') || {}).value || 'time';
            form.querySelectorAll('.li-seg label').forEach(function (l) {
                l.classList.toggle('on', l.querySelector('input').checked);
            });
            form.querySelectorAll('[data-mode]').forEach(function (row) {
                row.hidden = row.getAttribute('data-mode') !== mode;
            });
        }
        form.querySelectorAll('.li-seg input').forEach(function (i) {
            i.addEventListener('change', syncMode);
            i.addEventListener('focus', function () { i.parentNode.classList.add('focus'); });
            i.addEventListener('blur', function () { i.parentNode.classList.remove('focus'); });
        });

        // Lights: a ticked light shows its brightness; the stepper goes in 10s.
        form.querySelectorAll('.li-light').forEach(function (row) {
            var cb = row.querySelector('input[type=checkbox]');
            cb.addEventListener('change', function () { row.classList.toggle('off', !cb.checked); });
            var hidden = row.querySelector('input[type=hidden]');
            var out = row.querySelector('output');
            row.querySelectorAll('[data-step]').forEach(function (b) {
                b.addEventListener('click', function () {
                    var v = Math.max(10, Math.min(100, (parseInt(hidden.value, 10) || 50) + parseInt(b.getAttribute('data-step'), 10)));
                    hidden.value = String(v);
                    out.textContent = v + '%';
                    row.querySelector('[data-step="-10"]').disabled = v <= 10;
                    row.querySelector('[data-step="10"]').disabled = v >= 100;
                    if (!cb.checked) { cb.checked = true; row.classList.remove('off'); }
                    form.dispatchEvent(new Event('change'));
                });
            });
        });

        // Live checks: the whole plan with this draft, as the save would check it.
        var FIELD = {edge: 'after', gap: 'after', id: 'name', slots: 'lights'};
        function show(d) {
            form.querySelectorAll('[data-err]').forEach(function (ul) { ul.innerHTML = ''; });
            form.querySelectorAll('[data-err-light]').forEach(function (s) { s.textContent = ''; s.hidden = true; });
            form.querySelectorAll('[data-also]').forEach(function (s) { s.hidden = false; });
            form.querySelectorAll('.hst-in.bad').forEach(function (i) { i.classList.remove('bad'); });
            d.problems.forEach(function (p) {
                if (p.field === 'lights' && p.light) {
                    var s = form.querySelector('[data-err-light="' + p.light + '"]');
                    if (s) {
                        s.textContent = (s.textContent ? s.textContent + ' ' : '') + p.message;
                        s.hidden = false;
                        // The error names the other slot, so the "Also in" line would say it twice.
                        var also = s.parentNode.querySelector('[data-also]');
                        if (also) also.hidden = true;
                        return;
                    }
                }
                var key = FIELD[p.field] || p.field;
                var ul = form.querySelector('[data-err="' + key + '"]') || form.querySelector('[data-err="lights"]');
                var li = document.createElement('li');
                li.textContent = p.message;
                ul.appendChild(li);
                var row = ul.closest('.hst-row');
                if (row) row.querySelectorAll('.hst-in').forEach(function (i) { i.classList.add('bad'); });
            });
            usually.textContent = d.usually || '';
            problems = d.count;
            blocked();
            if (problems) {
                sum.innerHTML = '<b>' + (failed ? 'Not saved.' : 'Unsaved changes.') + '</b> <span class="li-err"></span>';
                sum.querySelector('.li-err').textContent = 'Fix ' + problems + ' problem' + (problems === 1 ? '' : 's') + ' to save.';
            } else {
                sum.innerHTML = save.disabled ? startSum : '<b>Unsaved changes.</b>';
            }
        }
        var timer = null, seq = 0;
        function check() {
            clearTimeout(timer);
            timer = setTimeout(function () {
                var n = ++seq;
                var fd = new FormData(form);
                post(form.getAttribute('data-check'), fd).then(function (r) { return r.ok ? r.json() : null; })
                    .then(function (d) { if (d && n === seq) show(d); }).catch(function () {});
            }, 350);
        }
        form.addEventListener('input', check);
        form.addEventListener('change', check);
        form.addEventListener('submit', function (e) {
            if (problems > 0) {
                e.preventDefault();
                var first = form.querySelector('.li-errs li, [data-err-light]:not([hidden])');
                if (first && first.scrollIntoView) first.scrollIntoView({block: 'center'});
                toast('Fix ' + problems + ' problem' + (problems === 1 ? '' : 's') + ' to save.', 'warning');
            }
        });
        blocked();
        // In the hub's own Settings shell its floating bar is the only one.
        if (document.getElementById('hst-dirty')) document.body.classList.add('li-nobar');
        syncMode();

        // Hold to remove.
        var rm = document.getElementById('li-remove');
        if (rm && window.bdh && window.bdh.hold) {
            window.bdh.hold(rm, function () {
                return post(rm.getAttribute('data-url'), new FormData()).then(function (r) {
                    return r.json().then(function (d) {
                        if (r.ok) { window.location.href = d.next; return 'ok'; }
                        toast(d.error || 'Couldn\u2019t remove it.', 'error');
                        return 'err';
                    });
                });
            });
        }
    }

    document.addEventListener('DOMContentLoaded', function () {
        var form = document.getElementById('li-form');
        if (form) initEditor(form);
    });
})();
