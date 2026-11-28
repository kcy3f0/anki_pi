// Exercise shared UI interactions in static/js/main.js with a controlled DOM.
const {readFileSync} = require('node:fs');
const {join} = require('node:path');
const vm = require('node:vm');
const assert = require('node:assert/strict');
const {test} = require('node:test');

function makeClassList(initial = []) {
    const classes = new Set(initial);
    return {
        add: (...names) => names.forEach(n => classes.add(n)),
        remove: (...names) => names.forEach(n => classes.delete(n)),
        contains: name => classes.has(name),
        toggle: (name, force) => {
            if (force === undefined) {
                if (classes.has(name)) {
                    classes.delete(name);
                    return false;
                }
                classes.add(name);
                return true;
            }
            if (force) {
                classes.add(name);
                return true;
            }
            classes.delete(name);
            return false;
        },
        toString: () => Array.from(classes).join(' '),
    };
}

function makeElement(tagName, opts = {}) {
    const attrs = new Map(Object.entries(opts.attrs || {}));
    const listeners = {};
    const children = [];
    const el = {
        tagName: tagName.toUpperCase(),
        id: opts.id || '',
        className: opts.className || '',
        classList: makeClassList(opts.classes || (opts.className ? opts.className.split(/\s+/).filter(Boolean) : [])),
        dataset: {...(opts.dataset || {})},
        style: {},
        textContent: opts.textContent || '',
        value: opts.value || '',
        disabled: Boolean(opts.disabled),
        hidden: Boolean(opts.hidden),
        offsetParent: opts.offsetParent === undefined ? {} : opts.offsetParent,
        parentElement: opts.parentElement || null,
        children,
        getAttribute: name => (attrs.has(name) ? attrs.get(name) : null),
        setAttribute: (name, val) => attrs.set(name, String(val)),
        removeAttribute: name => attrs.delete(name),
        hasAttribute: name => attrs.has(name),
        addEventListener(type, fn) {
            listeners[type] = listeners[type] || [];
            listeners[type].push(fn);
        },
        dispatchEvent(event) {
            event.target = event.target || el;
            event.currentTarget = el;
            if (event.defaultPrevented === undefined) event.defaultPrevented = false;
            event.preventDefault = event.preventDefault || (() => {
                event.defaultPrevented = true;
            });
            for (const fn of listeners[event.type] || []) {
                fn(event);
            }
            return !event.defaultPrevented;
        },
        focus() {
            if (opts._onFocus) opts._onFocus(el);
        },
        closest(selector) {
            let cur = el;
            while (cur) {
                if (cur._matches && cur._matches(selector)) return cur;
                cur = cur.parentElement;
            }
            return null;
        },
        querySelector: opts.querySelector || (() => null),
        querySelectorAll: opts.querySelectorAll || (() => []),
        remove() {
            el.removed = true;
            el.parentElement = null;
        },
        _matches: opts._matches || (() => false),
        _listeners: listeners,
    };
    return el;
}

function setupMainDom(options = {}) {
    let activeElement = null;
    const setActive = el => {
        activeElement = el;
    };

    const docClasses = makeClassList(options.initialDark ? ['dark-mode'] : []);
    const storage = new Map(options.initialDark ? [['dark-mode', 'true']] : []);
    const docListeners = {};
    const timeouts = [];

    const themeToggleBtn = makeElement('button', {
        id: 'theme-toggle',
        attrs: {'aria-pressed': 'false'},
        _onFocus: setActive,
    });

    const confirmTitle = makeElement('h3', {id: 'confirm-dialog-title', textContent: '確認操作'});
    const confirmMessage = makeElement('p', {id: 'confirm-dialog-message'});
    const confirmCancel = makeElement('button', {id: 'confirm-dialog-cancel', _onFocus: setActive});
    const confirmOk = makeElement('button', {
        id: 'confirm-dialog-ok',
        classes: ['btn', 'btn-primary'],
        _onFocus: setActive,
    });
    const confirmModal = makeElement('div', {
        id: 'confirm-dialog-modal',
        classes: ['modal'],
        attrs: {'aria-hidden': 'true', role: 'alertdialog', 'aria-modal': 'true'},
        querySelectorAll: () => [confirmCancel, confirmOk],
    });

    const customInput = makeElement('input', {id: 'custom-input', _onFocus: setActive});
    const customCloseBtn = makeElement('button', {
        id: 'custom-close',
        attrs: {'data-modal-close': 'custom-modal'},
        _onFocus: setActive,
        _matches: sel => sel === '[data-modal-close]',
    });
    const customModal = makeElement('div', {
        id: 'custom-modal',
        classes: ['modal'],
        attrs: {'aria-hidden': 'true'},
        querySelector: sel => (sel.includes('input') ? customInput : null),
        querySelectorAll: () => [customInput, customCloseBtn],
        _matches: sel => sel === '.modal',
    });

    const slider = makeElement('input', {id: 'desired-retention-slider', value: '0.9'});
    const sliderVal = makeElement('span', {id: 'desired-retention-value', textContent: '90%'});

    const flashContainer = makeElement('div', {className: 'flash-container'});
    const flashMsg = makeElement('div', {
        className: 'flash-message flash-success',
        parentElement: flashContainer,
        _matches: sel => sel === '.flash-message',
    });
    const flashClose = makeElement('button', {
        className: 'flash-close',
        parentElement: flashMsg,
    });

    const tabPanel1 = makeElement('div', {id: 'panel-1', classes: ['tab-content', 'active-content'], hidden: false});
    const tabPanel2 = makeElement('div', {id: 'panel-2', classes: ['tab-content'], hidden: true});
    const tab1 = makeElement('button', {
        id: 'tab-1',
        classes: ['tab-btn', 'active'],
        attrs: {role: 'tab', 'aria-controls': 'panel-1', 'aria-selected': 'true', tabindex: '0'},
        _onFocus: setActive,
    });
    const tab2 = makeElement('button', {
        id: 'tab-2',
        classes: ['tab-btn'],
        attrs: {role: 'tab', 'aria-controls': 'panel-2', 'aria-selected': 'false', tabindex: '-1'},
        _onFocus: setActive,
    });
    const tablist = makeElement('div', {
        attrs: {role: 'tablist'},
        querySelectorAll: sel => (sel === '[role="tab"]' ? [tab1, tab2] : []),
        _matches: sel => sel === '[role="tablist"]',
    });
    tab1.parentElement = tablist;
    tab2.parentElement = tablist;

    const elementsById = new Map([
        ['theme-toggle', themeToggleBtn],
        ['confirm-dialog-modal', confirmModal],
        ['confirm-dialog-title', confirmTitle],
        ['confirm-dialog-message', confirmMessage],
        ['confirm-dialog-cancel', confirmCancel],
        ['confirm-dialog-ok', confirmOk],
        ['custom-modal', customModal],
        ['custom-input', customInput],
        ['desired-retention-slider', slider],
        ['desired-retention-value', sliderVal],
        ['panel-1', tabPanel1],
        ['panel-2', tabPanel2],
    ]);

    const document = {
        documentElement: {classList: docClasses},
        getElementById: id => elementsById.get(id) || null,
        querySelector: sel => (sel === '.modal.show' ? null : null),
        querySelectorAll: sel => {
            if (sel === '.flash-close') return [flashClose];
            if (sel === '.flash-message') return [flashMsg];
            if (sel === '[role="tablist"]') return [tablist];
            return [];
        },
        contains: el => Boolean(el),
        get activeElement() {
            return activeElement;
        },
        addEventListener(type, fn) {
            docListeners[type] = docListeners[type] || [];
            docListeners[type].push(fn);
        },
        dispatch(type, event) {
            event.type = type;
            if (event.defaultPrevented === undefined) event.defaultPrevented = false;
            event.preventDefault = event.preventDefault || (() => {
                event.defaultPrevented = true;
            });
            for (const fn of docListeners[type] || []) {
                fn(event);
            }
            return event;
        },
    };

    const window = {};
    const context = vm.createContext({
        document,
        window,
        localStorage: {
            getItem: k => (storage.has(k) ? storage.get(k) : null),
            setItem: (k, v) => storage.set(k, String(v)),
        },
        requestAnimationFrame: fn => fn(),
        setTimeout: (fn, ms) => {
            timeouts.push({fn, ms});
            return timeouts.length;
        },
        clearTimeout() {},
        console,
    });

    const source = readFileSync(join(__dirname, '../static/js/main.js'), 'utf8');
    vm.runInContext(source, context);
    document.dispatch('DOMContentLoaded', {});

    return {
        window,
        document,
        storage,
        docClasses,
        themeToggleBtn,
        confirmModal,
        confirmTitle,
        confirmMessage,
        confirmCancel,
        confirmOk,
        customModal,
        customInput,
        customCloseBtn,
        slider,
        sliderVal,
        flashMsg,
        flashClose,
        tab1,
        tab2,
        tabPanel1,
        tabPanel2,
        timeouts,
        setActive,
    };
}

test('theme toggle toggles dark-mode class, localStorage, and aria-pressed', () => {
    const dom = setupMainDom({initialDark: false});
    assert.equal(dom.themeToggleBtn.getAttribute('aria-pressed'), 'false');

    dom.themeToggleBtn.dispatchEvent({type: 'click'});
    assert.equal(dom.docClasses.contains('dark-mode'), true);
    assert.equal(dom.storage.get('dark-mode'), 'true');
    assert.equal(dom.themeToggleBtn.getAttribute('aria-pressed'), 'true');

    dom.themeToggleBtn.dispatchEvent({type: 'click'});
    assert.equal(dom.docClasses.contains('dark-mode'), false);
    assert.equal(dom.storage.get('dark-mode'), 'false');
    assert.equal(dom.themeToggleBtn.getAttribute('aria-pressed'), 'false');
});

test('modal manager opens, traps Tab focus, closes on Escape, and restores focus', () => {
    const dom = setupMainDom();
    const opener = makeElement('button', {
        id: 'opener',
        attrs: {'data-modal-open': 'custom-modal'},
        _onFocus: dom.setActive,
        _matches: sel => sel === '[data-modal-open]',
    });
    let openerFocused = false;
    opener.focus = () => {
        openerFocused = true;
        dom.setActive(opener);
    };
    dom.setActive(opener);

    dom.dispatchEventTarget = opener;
    dom.document.dispatch('click', {target: opener});
    assert.equal(dom.customModal.classList.contains('show'), true);
    assert.equal(dom.customModal.getAttribute('aria-hidden'), 'false');
    assert.equal(dom.document.activeElement, dom.customInput);

    // Shift+Tab from first focusable wraps to last
    dom.document.dispatch('keydown', {key: 'Tab', shiftKey: true});
    assert.equal(dom.document.activeElement, dom.customCloseBtn);

    // Tab from last focusable wraps to first
    dom.document.dispatch('keydown', {key: 'Tab', shiftKey: false});
    assert.equal(dom.document.activeElement, dom.customInput);

    // Escape closes and restores focus
    dom.document.dispatch('keydown', {key: 'Escape'});
    assert.equal(dom.customModal.classList.contains('show'), false);
    assert.equal(dom.customModal.getAttribute('aria-hidden'), 'true');
    assert.equal(openerFocused, true);
});

test('ARIA tablist handles click and keyboard arrow navigation', () => {
    const dom = setupMainDom();
    dom.tab1.dispatchEvent({type: 'keydown', key: 'ArrowRight'});
    assert.equal(dom.tab2.getAttribute('aria-selected'), 'true');
    assert.equal(dom.tab2.getAttribute('tabindex'), '0');
    assert.equal(dom.tabPanel2.hidden, false);
    assert.equal(dom.tabPanel1.hidden, true);

    dom.tab2.dispatchEvent({type: 'keydown', key: 'Home'});
    assert.equal(dom.tab1.getAttribute('aria-selected'), 'true');
    assert.equal(dom.tabPanel1.hidden, false);
});

test('flash messages dismiss on close click and auto-dismiss timer', () => {
    const dom = setupMainDom();
    dom.flashClose.dispatchEvent({type: 'click'});
    assert.equal(dom.flashMsg.removed, true);
    assert.ok(dom.timeouts.some(t => t.ms === 5000));
});

test('desired retention slider updates display percentage', () => {
    const dom = setupMainDom();
    dom.slider.value = '0.85';
    dom.slider.dispatchEvent({type: 'input'});
    assert.equal(dom.sliderVal.textContent, '85%');
});

test('form[data-confirm] intercepts unconfirmed submit, opens dialog, and submits only on confirm', () => {
    const dom = setupMainDom();
    let submitCount = 0;
    let requestSubmitCount = 0;

    const form = makeElement('form', {
        dataset: {
            confirm: '確定要刪除這張記憶卡嗎？',
            confirmTitle: '刪除確認',
            confirmOk: '刪除',
            confirmTone: 'danger',
        },
        _matches: sel => sel === 'form[data-confirm]',
    });
    form.requestSubmit = () => {
        requestSubmitCount += 1;
        // Emulate native requestSubmit firing submit event
        const ev = dom.document.dispatch('submit', {target: form});
        if (!ev.defaultPrevented) {
            submitCount += 1;
        }
    };
    form.submit = () => {
        submitCount += 1;
    };

    // 1. Initial submit is prevented and opens confirmation modal
    const ev1 = dom.document.dispatch('submit', {target: form});
    assert.equal(ev1.defaultPrevented, true);
    assert.equal(submitCount, 0);
    assert.equal(dom.confirmModal.classList.contains('show'), true);
    assert.equal(dom.confirmTitle.textContent, '刪除確認');
    assert.equal(dom.confirmMessage.textContent, '確定要刪除這張記憶卡嗎？');
    assert.equal(dom.confirmOk.textContent, '刪除');
    assert.equal(dom.confirmOk.classList.contains('btn-danger'), true);

    // 2. Cancelling closes modal without submitting
    dom.confirmCancel.dispatchEvent({type: 'click'});
    assert.equal(dom.confirmModal.classList.contains('show'), false);
    assert.equal(submitCount, 0);
    assert.notEqual(form.dataset.confirmed, 'true');

    // 3. Re-submitting opens dialog again; clicking OK confirms and submits once
    const ev2 = dom.document.dispatch('submit', {target: form});
    assert.equal(ev2.defaultPrevented, true);
    assert.equal(dom.confirmModal.classList.contains('show'), true);

    dom.confirmOk.dispatchEvent({type: 'click'});
    assert.equal(dom.confirmModal.classList.contains('show'), false);
    assert.equal(form.dataset.confirmed, 'true');
    assert.equal(requestSubmitCount, 1);
    assert.equal(submitCount, 1);
});

test('form[data-confirm] supports fallback form.submit() when requestSubmit is absent', () => {
    const dom = setupMainDom();
    let fallbackSubmits = 0;

    const form = makeElement('form', {
        dataset: {confirm: '確定重置進度？'},
        _matches: sel => sel === 'form[data-confirm]',
    });
    form.submit = () => {
        fallbackSubmits += 1;
    };

    const ev = dom.document.dispatch('submit', {target: form});
    assert.equal(ev.defaultPrevented, true);
    assert.equal(dom.confirmTitle.textContent, '確認操作');
    assert.equal(dom.confirmOk.textContent, '確定');
    assert.equal(dom.confirmOk.classList.contains('btn-primary'), true);

    dom.confirmOk.dispatchEvent({type: 'click'});
    assert.equal(fallbackSubmits, 1);
    assert.equal(form.dataset.confirmed, 'true');
});
