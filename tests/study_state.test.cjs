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
            elements.set(id, {
                classList: {add: x => classes.add(x), remove: x => classes.delete(x),
                    contains: x => classes.has(x)},
                addEventListener() {}, getAttribute: () => '', focus() {},
                textContent: '', innerHTML: '', value: '', disabled: false,
            });
        }
        return elements.get(id);
    }
    const buttons = [1, 2, 3, 4].map(x => element(`rating-${x}`));
    const requests = [];
    const context = vm.createContext({
        document: {getElementById: element, querySelector: () => element('meta'),
            querySelectorAll: () => buttons, addEventListener() {}, hidden: false},
        window: {addEventListener() {}},
        fetch: (url, options) => new Promise((resolve, reject) => requests.push({url, options, resolve, reject})),
        setInterval: () => 1, clearInterval() {}, setTimeout, clearTimeout,
        requestAnimationFrame: fn => fn(), alert() {}, console: {error() {}},
        escapeHtml: text => text,
    });
    const source = readFileSync(join(__dirname, '../templates/study.html'), 'utf8')
        .split('{% block scripts %}')[1].split('<script>')[1].split('</script>')[0];
    vm.runInContext(source, context);
    const run = code => vm.runInContext(code, context);
    run("currentCard = {id: 1, reps: 0, front: 'word', back: 'back', card_type: 'recognize'}; queueConfirmed = true;");
    const respond = (request, data, ok = true) => request.resolve({ok, status: ok ? 200 : 400, json: async () => data});
    return {run, requests, respond, buttons, element};
}
const flush = () => new Promise(resolve => setImmediate(resolve));

test('HTTP errors and successful error payloads both unlock review buttons', async () => {
    for (const ok of [false, true]) {
        const p = page();
        p.run('submitReview(3)');
        assert.ok(p.buttons.every(button => button.disabled));
        p.respond(p.requests[0], {error: 'rejected'}, ok);
        await flush();
        assert.equal(p.run('reviewSubmitting'), false);
        assert.ok(p.buttons.every(button => !button.disabled));
        assert.equal(p.run('currentCard.id'), 1);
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
