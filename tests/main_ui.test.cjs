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
    const winListeners = {};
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
        ...(options.extraElements || []),
    ]);

    const document = {
        documentElement: {classList: docClasses, offsetHeight: 0},
        getElementById: id => elementsById.get(id) || null,
        querySelector: options.querySelector || (() => null),
        querySelectorAll: sel => {
            if (options.extraQuerySelectorAll) {
                const res = options.extraQuerySelectorAll(sel);
                if (res !== undefined) return res;
            }
            if (sel === '.flash-close') return [flashClose];
            if (sel === '.flash-message') return [flashMsg];
            if (sel === '[role="tablist"]') return [tablist];
            if (sel === '.modal:not(.show)') return [confirmModal, customModal].filter(m => !m.classList.contains('show'));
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

    const window = {
        addEventListener(type, fn) {
            winListeners[type] = winListeners[type] || [];
            winListeners[type].push(fn);
        },
        dispatch(type, event = {}) {
            event.type = type;
            for (const fn of winListeners[type] || []) {
                fn(event);
            }
        },
    };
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
    assert.equal(dom.customModal.hasAttribute('inert'), false);
    assert.equal(dom.document.activeElement, dom.customInput);

    // Shift+Tab from first focusable wraps to last
    dom.document.dispatch('keydown', {key: 'Tab', shiftKey: true});
    assert.equal(dom.document.activeElement, dom.customCloseBtn);

    // Tab from last focusable wraps to first
    dom.document.dispatch('keydown', {key: 'Tab', shiftKey: false});
    assert.equal(dom.document.activeElement, dom.customInput);

    // Escape closes and restores focus and inert
    dom.document.dispatch('keydown', {key: 'Escape'});
    assert.equal(dom.customModal.classList.contains('show'), false);
    assert.equal(dom.customModal.getAttribute('aria-hidden'), 'true');
    assert.equal(dom.customModal.hasAttribute('inert'), true);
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

test('server-opened .modal.show focuses first invalid input and restores focus to trigger on Escape', () => {
    let activeEl = null;
    const setActive = el => {
        activeEl = el;
    };
    const triggerBtn = makeElement('button', {
        id: 'open-add-card',
        attrs: {'data-modal-open': 'add-card-modal'},
        _onFocus: setActive,
    });
    const closeBtn = makeElement('button', {className: 'close-btn', _onFocus: setActive});
    const validInput = makeElement('input', {id: 'front-input', _onFocus: setActive});
    const invalidInput = makeElement('input', {id: 'back-input', _onFocus: setActive});
    const errorTag = makeElement('p', {className: 'text-danger'});
    const groupValid = makeElement('div', {
        className: 'form-group',
        querySelector: sel => (sel.includes('input') ? validInput : null),
    });
    const groupInvalid = makeElement('div', {
        className: 'form-group',
        querySelector: sel => {
            if (sel.includes('.text-danger')) return errorTag;
            if (sel.includes('input')) return invalidInput;
            return null;
        },
    });
    const preOpenedModal = makeElement('div', {
        id: 'add-card-modal',
        classes: ['modal', 'show'],
        attrs: {'aria-hidden': 'false'},
        querySelector: sel => (sel.includes('input') ? validInput : null),
        querySelectorAll: sel => {
            if (sel === '.form-group') return [groupValid, groupInvalid];
            return [closeBtn, validInput, invalidInput];
        },
    });

    const dom = setupMainDom({
        extraElements: [['add-card-modal', preOpenedModal]],
        querySelector: sel => {
            if (sel === '.modal.show') return preOpenedModal;
            if (sel === '[data-modal-open="add-card-modal"]') return triggerBtn;
            return null;
        },
    });

    assert.equal(activeEl, invalidInput);
    assert.equal(preOpenedModal.hasAttribute('inert'), false);

    dom.document.dispatch('keydown', {key: 'Escape'});
    assert.equal(preOpenedModal.classList.contains('show'), false);
    assert.equal(preOpenedModal.hasAttribute('inert'), true);
    assert.equal(activeEl, triggerBtn);
});

test('POST form submit guard prevents double submission and pageshow resets confirmed/submitting state', () => {
    const submitBtn = makeElement('button', {attrs: {type: 'submit'}});
    const postForm = makeElement('form', {
        attrs: {method: 'POST'},
        dataset: {confirm: '確定？'},
        querySelectorAll: sel => (sel.includes('submit') ? [submitBtn] : []),
        _matches: sel => sel === 'form' || sel === 'form[data-confirm]',
    });
    postForm.submit = () => {};

    const dom = setupMainDom({
        extraQuerySelectorAll: sel => {
            if (sel === 'form[data-confirmed], form[data-submitting]') return [postForm];
            return undefined;
        },
    });

    // Confirm and submit
    const ev1 = dom.document.dispatch('submit', {target: postForm});
    assert.equal(ev1.defaultPrevented, true);
    dom.confirmOk.dispatchEvent({type: 'click'});
    assert.equal(postForm.dataset.confirmed, 'true');
    assert.equal(postForm.dataset.submitting, 'true');
    assert.equal(submitBtn.disabled, true);
    assert.equal(submitBtn.classList.contains('is-submitting'), true);

    // Second submit while submitting is blocked
    const ev2 = dom.document.dispatch('submit', {target: postForm});
    assert.equal(ev2.defaultPrevented, true);

    // bfcache pageshow restores form and submit button
    dom.window.dispatch('pageshow', {persisted: true});
    assert.equal(postForm.dataset.confirmed, undefined);
    assert.equal(postForm.dataset.submitting, undefined);
    assert.equal(submitBtn.disabled, false);
    assert.equal(submitBtn.classList.contains('is-submitting'), false);
});

test('modal Tab trap pulls focus back into activeModal when activeElement is outside', () => {
    const dom = setupMainDom();
    const opener = makeElement('button', {
        id: 'opener',
        attrs: {'data-modal-open': 'custom-modal'},
        _onFocus: dom.setActive,
        _matches: sel => sel === '[data-modal-open]',
    });
    const outsideBtn = makeElement('button', {id: 'outside-btn', _onFocus: dom.setActive});
    dom.customModal.contains = el => el === dom.customInput || el === dom.customCloseBtn;

    dom.setActive(opener);
    dom.document.dispatch('click', {target: opener});
    assert.equal(dom.customModal.classList.contains('show'), true);

    // Simulate focus escaping outside the modal
    dom.setActive(outsideBtn);
    const tabEv = dom.document.dispatch('keydown', {key: 'Tab', shiftKey: false});
    assert.equal(tabEv.defaultPrevented, true);
    assert.equal(dom.document.activeElement, dom.customInput);

    dom.setActive(outsideBtn);
    const shiftTabEv = dom.document.dispatch('keydown', {key: 'Tab', shiftKey: true});
    assert.equal(shiftTabEv.defaultPrevented, true);
    assert.equal(dom.document.activeElement, dom.customCloseBtn);
});

test('flash-danger error notifications do not auto-dismiss after 5 seconds', () => {
    const dangerFlash = makeElement('div', {
        classes: ['flash-message', 'flash-danger'],
        parentElement: {},
    });
    const dom = setupMainDom({
        extraQuerySelectorAll: sel => {
            if (sel === '.flash-message') return [dangerFlash];
            return undefined;
        },
    });
    assert.equal(dom.timeouts.length, 0);
    assert.equal(dangerFlash.parentElement !== null, true);
});
