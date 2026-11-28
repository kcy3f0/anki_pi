// Exercise the actual study page script with controlled DOM and HTTP responses.
const {readFileSync} = require('node:fs');
const {join} = require('node:path');
const vm = require('node:vm');
const assert = require('node:assert/strict');
const {test} = require('node:test');

function page() {
    const elements = new Map();
    function element(id) {
        if (!elements.has(id)) {
            const classes = new Set();
            const listeners = {};
            elements.set(id, {
                classList: {
                    add: x => classes.add(x),
                    remove: x => classes.delete(x),
                    contains: x => classes.has(x),
                    toggle: (x, force) => {
                        if (force === undefined) {
                            if (classes.has(x)) classes.delete(x);
                            else classes.add(x);
                        } else if (force) {
                            classes.add(x);
                        } else {
                            classes.delete(x);
                        }
                    },
                },
                dataset: id === 'study-wrapper' ? {modeType: 'deck', modeId: '1'} : {},
                addEventListener(type, fn) {
                    listeners[type] = listeners[type] || [];
                    listeners[type].push(fn);
                },
                listeners,
                getAttribute: () => '',
                focus() {},
                textContent: '',
                innerHTML: '',
                value: '',
                disabled: false,
            });
        }
        return elements.get(id);
    }
    const buttons = [1, 2, 3, 4].map(x => element(`rating-${x}`));
    const requests = [];
    const openedUrls = [];
    const docListeners = {};
    const context = vm.createContext({
        document: {
            getElementById: element,
            querySelector: selector => {
                if (selector === '.study-card-container') return element('study-card-container');
                if (selector === '.study-interaction-panel') return element('study-interaction-panel');
                return element('meta');
            },
            querySelectorAll: () => buttons,
            addEventListener(type, fn) {
                docListeners[type] = docListeners[type] || [];
                docListeners[type].push(fn);
            },
            activeElement: null,
            hidden: false,
        },
        window: {
            addEventListener() {},
            open: (url, target, features) => openedUrls.push({url, target, features}),
        },
        AbortController,
        fetch: (url, options) => new Promise((resolve, reject) => requests.push({url, options, resolve, reject})),
        setInterval: () => 1,
        clearInterval() {},
        setTimeout,
        clearTimeout,
        requestAnimationFrame: fn => fn(),
        console: {error() {}},
    });
    const source = readFileSync(join(__dirname, '../static/js/study.js'), 'utf8');
    vm.runInContext(source, context);
    const run = code => vm.runInContext(code, context);
    run("currentCard = {id: 1, reps: 0, front: 'word', back: 'back', card_type: 'recognize'}; queueConfirmed = true;");
    const respond = (request, data, ok = true, status = ok ? 200 : 400) =>
        request.resolve({ok, status, json: async () => data});
    return {run, requests, respond, buttons, element, openedUrls, context};
}
const flush = () => new Promise(resolve => setImmediate(resolve));

test('HTTP errors and successful error payloads both unlock review buttons and show error banner', async () => {
    for (const ok of [false, true]) {
        const p = page();
        p.run('submitReview(3)');
        assert.ok(p.buttons.every(button => button.disabled));
        p.respond(p.requests[0], {error: 'rejected'}, ok);
        await flush();
        assert.equal(p.run('reviewSubmitting'), false);
        assert.ok(p.buttons.every(button => !button.disabled));
        assert.equal(p.run('currentCard.id'), 1);
        assert.equal(p.element('study-error-banner').classList.contains('hidden'), false);
        assert.equal(p.element('study-error-text').textContent, 'rejected');
    }
});

test('last answer shows checking until the new due time is confirmed', async () => {
    const p = page();
    p.run('submitReview(1)');
    p.respond(p.requests[0], {status: 'success', next_review: new Date(Date.now() + 600000).toISOString()});
    await flush();
    assert.ok(p.element('complete-finished-state').classList.contains('hidden'));
    assert.match(p.element('waiting-message').textContent, /確認/);
    p.respond(p.requests[1], {new_cards: [], due_cards: [], next_due_at: new Date(Date.now() + 600000).toISOString()});
    await flush();
    assert.ok(p.element('complete-finished-state').classList.contains('hidden'));
    assert.match(p.element('waiting-message').textContent, /分鐘/);
});

test('a pre-review response cannot resurrect the answered card', async () => {
    const p = page();
    p.run('fetchCards(true); submitReview(3)');
    p.respond(p.requests[1], {status: 'success'});
    await flush();
    p.respond(p.requests[0], {new_cards: [{id: 1, reps: 0}], due_cards: []});
    await flush();
    assert.equal(p.run('currentCard'), null);
    assert.equal(p.run('activeQueue.length'), 0);
    assert.equal(p.requests.length, 3);
    p.respond(p.requests[2], {new_cards: [], due_cards: []});
    await flush();
    assert.equal(p.element('complete-finished-state').classList.contains('hidden'), false);
});

test('spell grading validates trimmed lowercase input and escapes wrong answers', () => {
    const p = page();
    p.run("currentCard = {id: 2, reps: 0, front: 'Apple', back: '蘋果', card_type: 'spell'};");
    p.element('spell-panel').classList.remove('hidden');
    p.element('rating-panel').classList.add('hidden');
    p.element('spell-input').value = '  apple ';
    p.run('handleSpellingSubmit()');
    assert.ok(p.element('spell-panel').classList.contains('hidden'));
    assert.equal(p.element('rating-panel').classList.contains('hidden'), false);
    assert.match(p.element('spell-result').className, /spell-success/);

    p.element('spell-panel').classList.remove('hidden');
    p.element('rating-panel').classList.add('hidden');
    p.element('spell-input').value = '<bad>';
    p.run('handleSpellingSubmit()');
    assert.match(p.element('spell-result').className, /spell-error/);
    assert.match(p.element('spell-result').innerHTML, /&lt;bad&gt;/);
    assert.match(p.element('spell-result').innerHTML, /Apple/);
});

test('IME composing guard prevents accidental spell submission on Enter', () => {
    const p = page();
    p.element('spell-panel').classList.remove('hidden');
    p.element('spell-input').value = 'app';
    let prevented = false;
    p.run('handleSpellInputKeydown({key: "Enter", isComposing: true, preventDefault() {}})');
    assert.equal(p.element('spell-panel').classList.contains('hidden'), false);

    p.context.__testPrevented = () => {
        prevented = true;
    };
    p.run('handleSpellInputKeydown({key: "Enter", isComposing: false, preventDefault: __testPrevented})');
    assert.equal(prevented, true);
    assert.equal(p.element('spell-panel').classList.contains('hidden'), true);
});

test('global Space shortcut respects interactive focus and modifier keys', () => {
    const p = page();
    p.element('show-answer-panel').classList.remove('hidden');
    p.element('rating-panel').classList.add('hidden');

    p.context.document.activeElement = {tagName: 'BUTTON'};
    p.run('handleGlobalKeydown({key: " ", ctrlKey: false, metaKey: false, altKey: false, repeat: false, preventDefault() {}})');
    assert.equal(p.element('show-answer-panel').classList.contains('hidden'), false);

    p.context.document.activeElement = {tagName: 'BODY'};
    p.run('handleGlobalKeydown({key: " ", ctrlKey: true, metaKey: false, altKey: false, repeat: false, preventDefault() {}})');
    assert.equal(p.element('show-answer-panel').classList.contains('hidden'), false);

    p.run('handleGlobalKeydown({key: " ", ctrlKey: false, metaKey: false, altKey: false, repeat: false, preventDefault() {}})');
    assert.equal(p.element('show-answer-panel').classList.contains('hidden'), true);
    assert.equal(p.element('rating-panel').classList.contains('hidden'), false);
});

test('openDictionary guards empty input and opens with noopener,noreferrer', () => {
    const p = page();
    p.run('openDictionary("")');
    p.run('openDictionary(null)');
    assert.equal(p.openedUrls.length, 0);

    p.run('openDictionary("ice cream")');
    assert.equal(p.openedUrls.length, 1);
    assert.equal(
        p.openedUrls[0].url,
        'https://dictionary.cambridge.org/dictionary/english-chinese-traditional/ice-cream'
    );
    assert.equal(p.openedUrls[0].features, 'noopener,noreferrer');
});

test('fetchCards handles non-JSON responses and abort timeouts without locking isFetching', async () => {
    const p = page();
    p.run('currentCard = null; activeQueue = [];');
    p.run('fetchCards(false)');
    assert.equal(p.run('isFetching'), true);
    p.requests[0].resolve({
        ok: false,
        status: 502,
        json: async () => {
            throw new SyntaxError('Unexpected token <');
        },
    });
    await flush();
    assert.equal(p.run('isFetching'), false);
    assert.equal(p.run('queueConfirmed'), false);
    assert.equal(p.element('study-error-banner').classList.contains('hidden'), false);
    assert.match(p.element('study-error-text').textContent, /HTTP 502/);

    p.run('fetchCards(false)');
    const abortErr = new Error('The operation was aborted');
    abortErr.name = 'AbortError';
    p.requests[1].reject(abortErr);
    await flush();
    assert.equal(p.run('isFetching'), false);
    assert.match(p.element('study-error-text').textContent, /逾時/);
});

test('submitReview 409 keeps due cards and forces queue re-sync', async () => {
    const p = page();
    p.run('activeQueue = [{id: 2, reps: 2, front: "due", back: "d", card_type: "recognize"}, {id: 3, reps: 0, front: "new", back: "n", card_type: "recognize"}];');
    p.run('submitReview(3)');
    p.respond(p.requests[0], {error: '已達每日新卡上限'}, false, 409);
    await flush();
    assert.equal(p.run('reviewSubmitting'), false);
    assert.equal(p.run('currentCard.id'), 2);
    assert.equal(p.run('activeQueue.length'), 0);
    assert.equal(p.requests.length, 2);
    assert.match(p.requests[1].url, /^\/study\/api\/cards/);
    assert.equal(p.element('study-error-banner').classList.contains('hidden'), false);
    p.respond(p.requests[1], {new_cards: [], due_cards: []});
    await flush();
});

test('dictionary sheet dataset tracks promptSide and revealed across recognize and spell modes', () => {
    const p = page();
    const flipCard = p.element('flip-card');

    // 1. Recognize card: starts unrevealed on front, reveals on showAnswer()
    p.run(`
        currentCard = null;
        activeQueue = [{id: 10, reps: 0, front: 'ephemeral', back: '短暫的', card_type: 'recognize'}];
        showNextCard();
    `);
    assert.equal(flipCard.dataset.promptSide, 'front');
    assert.equal(flipCard.dataset.revealed, 'false');
    assert.equal(flipCard.classList.contains('flipped'), false);
    assert.equal(p.element('show-answer-panel').classList.contains('hidden'), false);

    p.run('showAnswer()');
    assert.equal(flipCard.dataset.promptSide, 'front');
    assert.equal(flipCard.dataset.revealed, 'true');
    assert.equal(flipCard.classList.contains('flipped'), true);
    assert.equal(p.element('rating-panel').classList.contains('hidden'), false);

    // 2. Spell card showing front side (Math.random < 0.5)
    p.run(`
        Math.random = () => 0.1;
        activeQueue = [{id: 11, reps: 1, front: 'lucid', back: '清晰的', card_type: 'spell'}];
        showNextCard();
    `);
    assert.equal(flipCard.dataset.promptSide, 'front');
    assert.equal(flipCard.dataset.revealed, 'false');
    assert.equal(p.element('spell-panel').classList.contains('hidden'), true);
    assert.equal(p.element('show-answer-panel').classList.contains('hidden'), false);

    p.run('showAnswer()');
    assert.equal(flipCard.dataset.revealed, 'true');

    // 3. Spell card showing back side (Math.random >= 0.5)
    p.run(`
        Math.random = () => 0.9;
        activeQueue = [{id: 12, reps: 1, front: 'candid', back: '坦率的', card_type: 'spell'}];
        showNextCard();
    `);
    assert.equal(flipCard.dataset.promptSide, 'back');
    assert.equal(flipCard.dataset.revealed, 'false');
    assert.equal(flipCard.classList.contains('flipped'), true);
    assert.equal(p.element('spell-panel').classList.contains('hidden'), false);
    assert.equal(p.element('show-answer-panel').classList.contains('hidden'), true);

    p.element('spell-input').value = 'candid';
    p.run('handleSpellingSubmit()');
    assert.equal(flipCard.dataset.promptSide, 'back');
    assert.equal(flipCard.dataset.revealed, 'true');
    assert.equal(flipCard.classList.contains('flipped'), false);
    assert.equal(p.element('rating-panel').classList.contains('hidden'), false);

    // 4. Empty queue resets revealed back to false
    p.run(`
        activeQueue = [];
        showNextCard();
    `);
    assert.equal(flipCard.dataset.revealed, 'false');
    assert.equal(flipCard.dataset.promptSide, 'front');
});

test('handleRecheckClick uses CSS btn-spinner without fa- classes and restores button html', async () => {
    const p = page();
    const btn = p.element('btn-recheck-now');
    btn.innerHTML = '<svg></svg> 立即重新檢查';

    p.run('handleRecheckClick(document.getElementById("btn-recheck-now"))');
    assert.equal(btn.disabled, true);
    assert.match(btn.innerHTML, /<span class="btn-spinner" aria-hidden="true"><\/span>/);
    assert.doesNotMatch(btn.innerHTML, /\bfa-/);

    p.respond(p.requests[0], {new_cards: [], due_cards: []});
    await flush();
    assert.equal(btn.disabled, false);
    assert.equal(btn.innerHTML, '<svg></svg> 立即重新檢查');

    const source = readFileSync(join(__dirname, '../static/js/study.js'), 'utf8');
    assert.doesNotMatch(source, /\bfa-[a-z0-9-]+/);
});
