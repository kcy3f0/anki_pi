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
            const attrs = new Map();
            const listeners = {};
            elements.set(id, {
                id,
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
                getAttribute: name => (attrs.has(name) ? attrs.get(name) : ''),
                setAttribute: (name, val) => attrs.set(name, String(val)),
                removeAttribute: name => attrs.delete(name),
                focus() {},
                blur() {},
                textContent: '',
                innerHTML: '',
                value: '',
                disabled: false,
                hidden: false,
            });
        }
        return elements.get(id);
    }
    const buttons = [1, 2, 3, 4].map(x => {
        const btn = element(`rating-${x}`);
        btn.dataset.rating = String(x);
        btn.setAttribute('data-rating', String(x));
        return btn;
    });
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
    assert.equal(flipCard.classList.contains('flipped'), false);
    assert.equal(p.element('rating-panel').classList.contains('hidden'), false);

    // 2. Spell card showing front side (Math.random < 0.5)
    p.run(`
        Math.random = () => 0.1;
        activeQueue = [{id: 11, reps: 1, front: 'lucid', back: '清晰的', card_type: 'spell'}];
        showNextCard();
    `);
    assert.equal(flipCard.dataset.promptSide, 'front');
    assert.equal(flipCard.dataset.revealed, 'false');
    assert.equal(p.element('dict-btn-back').hidden, false);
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
    assert.equal(flipCard.classList.contains('flipped'), false);
    assert.equal(p.element('dict-btn-back').hidden, true);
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

test('Retry preserves same request_id and duration, sets loading state, and changing rating issues new id', async () => {
    const p = page();
    p.run(`
        activeQueue = [{id: 42, reps: 0, front: 'resilient', back: '有韌性的', card_type: 'recognize'}];
        showNextCard();
        showAnswer();
    `);
    p.run('submitReview(3)');
    assert.equal(p.buttons[2].classList.contains('is-loading'), true);
    assert.equal(p.buttons[2].getAttribute('aria-busy'), 'true');
    assert.equal(p.buttons[0].classList.contains('is-loading'), false);

    const payload1 = JSON.parse(p.requests[0].options.body);
    assert.equal(payload1.card_id, 42);
    assert.equal(payload1.rating, 3);
    assert.equal(typeof payload1.duration, 'number');
    assert.ok(payload1.duration >= 0);

    p.requests[0].reject(new Error('network timeout'));
    await flush();
    assert.equal(p.buttons[2].classList.contains('is-loading'), false);
    assert.equal(p.buttons[2].getAttribute('aria-busy'), '');

    // Clicking Retry reuses the exact same request_id and duration
    p.run('lastRetryAction()');
    const payloadRetry = JSON.parse(p.requests[1].options.body);
    assert.equal(payloadRetry.request_id, payload1.request_id);
    assert.equal(payloadRetry.duration, payload1.duration);

    p.requests[1].reject(new Error('still offline'));
    await flush();

    // Changing rating generates a new request_id
    p.run('submitReview(2)');
    const payloadChanged = JSON.parse(p.requests[2].options.body);
    assert.equal(payloadChanged.rating, 2);
    assert.notEqual(payloadChanged.request_id, payload1.request_id);
});

test('spell mode suppresses dictionary leak before reveal, blurs input on submit, and normalizes smart apostrophes and spaces', () => {
    const p = page();
    p.run('setupEventListeners()');
    let blurred = false;
    p.element('spell-input').blur = () => {
        blurred = true;
    };

    p.run(`
        Math.random = () => 0.9;
        activeQueue = [{id: 50, reps: 0, front: "don't stop", back: '別停下', card_type: 'spell'}];
        showNextCard();
    `);

    // Attempting dictionary click before reveal when promptSide === 'back' does nothing
    p.element('dict-btn-back').listeners.click[0]({stopPropagation() {}});
    assert.equal(p.openedUrls.length, 0);

    // Empty submit does not reveal or grade wrong
    p.element('spell-input').value = '   ';
    p.run('handleSpellingSubmit()');
    assert.equal(p.element('spell-panel').classList.contains('hidden'), false);
    assert.equal(p.element('flip-card').dataset.revealed, 'false');
    assert.equal(p.element('rating-panel').classList.contains('hidden'), true);

    // Smart apostrophe + extra spaces are accepted and input is blurred
    p.element('spell-input').value = '  don\u2019t   stop ';
    p.run('handleSpellingSubmit()');
    assert.equal(blurred, true);
    assert.equal(p.element('flip-card').dataset.revealed, 'true');
    assert.match(p.element('spell-result').className, /spell-success/);

    // After reveal, Cambridge dictionary link is allowed
    p.element('dict-btn').listeners.click[0]({stopPropagation() {}});
    assert.equal(p.openedUrls.length, 1);
});

test('Space shortcut handles dict-btn focus and prevents default scroll when ratingPanel is shown', () => {
    const p = page();
    p.element('show-answer-panel').classList.remove('hidden');
    p.element('rating-panel').classList.add('hidden');

    let dictBlurred = false;
    let prevented1 = false;
    p.context.document.activeElement = {
        tagName: 'BUTTON',
        id: 'dict-btn',
        blur() {
            dictBlurred = true;
        },
    };
    p.context.__p1 = () => {
        prevented1 = true;
    };
    p.run('handleGlobalKeydown({key: " ", ctrlKey: false, metaKey: false, altKey: false, repeat: false, preventDefault: __p1})');
    assert.equal(prevented1, true);
    assert.equal(dictBlurred, true);
    assert.equal(p.element('show-answer-panel').classList.contains('hidden'), true);
    assert.equal(p.element('rating-panel').classList.contains('hidden'), false);

    let prevented2 = false;
    p.context.document.activeElement = {tagName: 'BODY'};
    p.context.__p2 = () => {
        prevented2 = true;
    };
    p.run('handleGlobalKeydown({key: " ", ctrlKey: false, metaKey: false, altKey: false, repeat: false, preventDefault: __p2})');
    assert.equal(prevented2, true);
});

test('clock skew keeps waiting state and polling alive when nextDueAt is in the past, and last-card refetch error surfaces banner', async () => {
    const p = page();
    // 1. Server returns next_due_at that is already <= client Date.now() (clock skew)
    p.run('currentCard = null; activeQueue = []; fetchCards(false);');
    p.respond(p.requests[0], {
        due_cards: [],
        new_cards: [],
        next_due_at: new Date(Date.now() - 30000).toISOString(),
    });
    await flush();
    assert.ok(p.element('complete-finished-state').classList.contains('hidden'));
    assert.equal(p.element('complete-waiting-state').classList.contains('hidden'), false);
    assert.notEqual(p.run('pollTimer'), null);

    // 2. Answering the last queued card whose background fetch fails surfaces error banner
    p.run(`
        activeQueue = [];
        currentCard = {id: 77, reps: 0, front: 'last', back: '最後', card_type: 'recognize'};
        showNextCard();
    `);
    assert.equal(p.requests.length, 2);
    p.requests[1].reject(new Error('Pi unreachable'));
    await flush();
    assert.equal(p.element('study-error-banner').classList.contains('hidden'), false);
    assert.match(p.element('study-error-text').textContent, /Pi unreachable/);
});

test('409 sticky warning and failed review retry banner survive background fetchCards(true)', async () => {
    const p1 = page();
    p1.run(`
        activeQueue = [
            {id: 1, reps: 0, front: 'new1', back: '新卡1', card_type: 'recognize'},
            {id: 2, reps: 2, front: 'due1', back: '複習1', card_type: 'recognize'},
        ];
        showNextCard();
        showAnswer();
        submitReview(3);
    `);
    p1.respond(p1.requests[0], {error: '已達今日新卡上限'}, false, 409);
    await flush();
    assert.equal(p1.requests.length, 2);
    assert.match(p1.requests[1].url, /\/study\/api\/cards/);
    p1.respond(p1.requests[1], {
        due_cards: [{id: 2, reps: 2, front: 'due1', back: '複習1', card_type: 'recognize'}],
        new_cards: [],
        next_due_at: null,
    });
    await flush();
    assert.equal(p1.element('study-error-banner').classList.contains('hidden'), false);
    assert.match(p1.element('study-error-text').textContent, /已達今日新卡上限/);

    const p2 = page();
    p2.run(`
        activeQueue = [{id: 10, reps: 1, front: 'retry1', back: '重試', card_type: 'recognize'}];
        showNextCard();
        showAnswer();
        pendingFetch = true;
        submitReview(3);
    `);
    p2.respond(p2.requests[0], {error: '伺服器暫時忙碌'}, false, 500);
    await flush();
    assert.equal(p2.requests.length, 2);
    p2.respond(p2.requests[1], {
        due_cards: [{id: 10, reps: 1, front: 'retry1', back: '重試', card_type: 'recognize'}],
        new_cards: [],
        next_due_at: null,
    });
    await flush();
    assert.equal(p2.element('study-error-banner').classList.contains('hidden'), false);
    assert.equal(p2.element('study-error-retry').classList.contains('hidden'), false);
    assert.equal(typeof p2.run('lastRetryAction'), 'function');
});

test('submitReview 404 removes deleted card and advances without futile retry', async () => {
    const p = page();
    p.run(`
        activeQueue = [
            {id: 101, reps: 1, front: 'deleted', back: '已刪除', card_type: 'recognize'},
            {id: 102, reps: 1, front: 'next', back: '下一張', card_type: 'recognize'},
        ];
        showNextCard();
        showAnswer();
        submitReview(3);
    `);
    p.respond(p.requests[0], {error: 'Card not found'}, false, 404);
    await flush();

    assert.equal(p.run('currentCard.id'), 102);
    assert.equal(p.run('pendingReview'), null);
    assert.equal(p.element('study-error-banner').classList.contains('hidden'), false);
    assert.equal(p.element('study-error-retry').classList.contains('hidden'), true);
    assert.equal(p.requests.length, 2);
});

test('mergeCardsIntoActiveQueue removes cards reviewed elsewhere and updates edited cards', () => {
    const p = page();
    p.element('complete-screen').classList.add('hidden');
    p.run(`
        activeQueue = [
            {id: 2, reps: 1, front: 'old-front', back: 'old-back', card_type: 'recognize'},
            {id: 3, reps: 1, front: 'reviewed-elsewhere', back: '他裝置已複習', card_type: 'recognize'},
        ];
        currentCard = {id: 1, reps: 1, front: 'active', back: '作答中', card_type: 'recognize'};
        mergeCardsIntoActiveQueue(
            [{id: 2, reps: 2, front: 'new-front', back: 'new-back', card_type: 'spell'}],
            [],
            true
        );
    `);
    assert.equal(p.run('activeQueue.length'), 1);
    assert.equal(p.run('activeQueue[0].id'), 2);
    assert.equal(p.run('activeQueue[0].front'), 'new-front');
    assert.equal(p.run('activeQueue[0].back'), 'new-back');
    assert.equal(p.run('activeQueue[0].card_type'), 'spell');
    assert.equal(p.run('currentCard.id'), 1);
});

test('submitReview refreshes expired CSRF token on 400 CSRF error and retries once', async () => {
    const p = page();
    p.run(`
        activeQueue = [{id: 55, reps: 1, front: 'token', back: '權杖', card_type: 'recognize'}];
        showNextCard();
        showAnswer();
        submitReview(3);
    `);
    const firstReqId = JSON.parse(p.requests[0].options.body).request_id;
    p.respond(p.requests[0], {error: 'CSRF token expired'}, false, 400);
    await flush();

    assert.equal(p.requests.length, 2);
    assert.equal(p.requests[1].url, '/study/api/csrf-token');
    p.respond(p.requests[1], {csrf_token: 'fresh-csrf-token'}, true, 200);
    await flush();

    assert.equal(p.requests.length, 3);
    assert.equal(p.requests[2].url, '/study/api/review');
    assert.equal(p.requests[2].options.headers['X-CSRFToken'], 'fresh-csrf-token');
    assert.equal(JSON.parse(p.requests[2].options.body).request_id, firstReqId);
    p.respond(p.requests[2], {ok: true, next_review: null}, true, 200);
    await flush();

    assert.equal(p.run('pendingReview'), null);
    assert.equal(p.run('csrfToken'), 'fresh-csrf-token');
});
