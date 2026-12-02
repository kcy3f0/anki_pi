const FETCH_TIMEOUT_MS = 10000;
const POLL_INTERVAL_MS = 20000;
const VISIBILITY_COOLDOWN_MS = 10000;

const studyWrapper = document.getElementById('study-wrapper');
const modeType = studyWrapper?.dataset?.modeType || '';
const parsedModeId = Number.parseInt(studyWrapper?.dataset?.modeId ?? '0', 10);
const modeId = Number.isFinite(parsedModeId) ? parsedModeId : 0;

let activeQueue = [];
let currentCard = null;
let spellShownSide = 'front';
let reviewSubmitting = false;
let nextDueAt = null;
let pollTimer = null;
let countdownTimer = null;
let isFetching = false;
let pendingFetch = false;
let queueVersion = 0;
let queueConfirmed = false;
let lastFetchAt = 0;
let activeFetchPromise = null;
let lastRetryAction = null;
let stickyError = false;
let cardShownAt = null;
let pendingReview = null;

const csrfMeta = document.querySelector('meta[name="csrf-token"]');
let csrfToken = csrfMeta ? csrfMeta.getAttribute('content') : '';

// DOM Elements
const flipCard = document.getElementById('flip-card');
const dueCountEl = document.getElementById('due-count');
const newCountEl = document.getElementById('new-count');
const frontText = document.getElementById('front-text');
const backText = document.getElementById('back-text');
const frontTypeBadge = document.getElementById('front-type-badge');
const backTypeBadge = document.getElementById('back-type-badge');
const dictBtn = document.getElementById('dict-btn');
const dictBtnBack = document.getElementById('dict-btn-back');

const showAnswerPanel = document.getElementById('show-answer-panel');
const btnShowAnswer = document.getElementById('btn-show-answer');
const ratingPanel = document.getElementById('rating-panel');
const ratingButtons = Array.from(document.querySelectorAll('.btn-rating'));

const spellPanel = document.getElementById('spell-panel');
const spellInput = document.getElementById('spell-input');
const spellSubmitBtn = document.getElementById('spell-submit-btn');
const spellResultAlert = document.getElementById('spell-result');
const completeScreen = document.getElementById('complete-screen');
const completeFinishedState = document.getElementById('complete-finished-state');
const completeWaitingState = document.getElementById('complete-waiting-state');
const waitingMessage = document.getElementById('waiting-message');
const waitingTimerDisplay = document.getElementById('waiting-timer-display');
const btnRecheckNow = document.getElementById('btn-recheck-now');
const btnRecheckFinished = document.getElementById('btn-recheck-finished');
const cardContainer = document.querySelector('.study-card-container');
const interactionPanel = document.querySelector('.study-interaction-panel');
const studyLoadingState = document.getElementById('study-loading-state');
const errorBanner = document.getElementById('study-error-banner');
const errorBannerText = document.getElementById('study-error-text');
const errorRetryBtn = document.getElementById('study-error-retry');
const errorDismissBtn = document.getElementById('study-error-dismiss');

function setRatingButtonsSubmitting(submitting, activeRating = null) {
    ratingButtons.forEach((btn) => {
        btn.disabled = submitting;
        const btnRating = btn.dataset?.rating || (typeof btn.getAttribute === 'function' ? btn.getAttribute('data-rating') : '') || '';
        const isTarget = submitting && activeRating != null && btnRating === String(activeRating);
        btn.classList.toggle('is-loading', isTarget);
        if (typeof btn.setAttribute === 'function' && typeof btn.removeAttribute === 'function') {
            if (isTarget) {
                btn.setAttribute('aria-busy', 'true');
            } else {
                btn.removeAttribute('aria-busy');
            }
        }
    });
}

function normalizeSpellText(value) {
    if (value == null) return '';
    return String(value)
        .replace(/[\u2018\u2019\u02BC\u2032]/g, "'")
        .trim()
        .replace(/\s+/g, ' ')
        .toLowerCase();
}

function escapeHtml(unsafe) {
    if (unsafe == null) return '';
    return String(unsafe)
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#039;');
}

function showErrorBanner(message, retryFn = null, options = {}) {
    lastRetryAction = typeof retryFn === 'function' ? retryFn : null;
    stickyError = Boolean(options.sticky || lastRetryAction);
    if (!errorBanner) return;
    if (errorBannerText) {
        errorBannerText.textContent = message;
    }
    if (errorRetryBtn) {
        errorRetryBtn.classList.toggle('hidden', !lastRetryAction);
    }
    errorBanner.classList.remove('hidden');
}

function hideErrorBanner() {
    lastRetryAction = null;
    stickyError = false;
    if (!errorBanner) return;
    errorBanner.classList.add('hidden');
}

function createFetchTimeout(timeoutMs = FETCH_TIMEOUT_MS) {
    if (typeof AbortController !== 'function') {
        return { signal: undefined, clear: () => {} };
    }
    const controller = new AbortController();
    const timerId = setTimeout(() => controller.abort(), timeoutMs);
    return {
        signal: controller.signal,
        clear: () => clearTimeout(timerId),
    };
}

function isSessionFinishedForToday() {
    return queueConfirmed && activeQueue.length === 0 && !currentCard && !nextDueAt;
}

window.addEventListener('DOMContentLoaded', () => {
    setupEventListeners();
    fetchCards(false);
});

function fetchCards(isBackground = false) {
    if (isFetching || reviewSubmitting) {
        pendingFetch = true;
        return activeFetchPromise || Promise.resolve();
    }
    isFetching = true;
    pendingFetch = false;
    if (!isBackground) {
        hideErrorBanner();
    }
    const version = queueVersion;
    const timeout = createFetchTimeout();
    const fetchOptions = timeout.signal ? { signal: timeout.signal } : undefined;

    activeFetchPromise = fetch(`/study/api/cards?type=${encodeURIComponent(modeType)}&id=${modeId}`, fetchOptions)
        .then(async (res) => {
            const data = await res.json().catch(() => ({}));
            if (!res.ok || data.error) {
                throw new Error(data.error || `HTTP ${res.status}`);
            }
            return data;
        })
        .then((data) => {
            // A response started before an answer must not reinsert that card.
            if (version !== queueVersion || reviewSubmitting) {
                pendingFetch = true;
                return;
            }
            lastFetchAt = Date.now();
            queueConfirmed = true;
            nextDueAt = data.next_due_at || null;
            if (!isBackground || (!lastRetryAction && !stickyError)) {
                hideErrorBanner();
            }
            mergeCardsIntoActiveQueue(data.due_cards || [], data.new_cards || [], isBackground);
            if (isSessionFinishedForToday()) {
                stopAutoPolling();
            } else if (!document.hidden && !pollTimer) {
                startAutoPolling();
            }
        })
        .catch((err) => {
            console.error(err);
            if (studyLoadingState) {
                studyLoadingState.classList.add('hidden');
            }
            if (!currentCard && activeQueue.length === 0) {
                queueConfirmed = false;
                renderEmptyOrWaitingState();
                waitingMessage.textContent = '無法確認剩餘卡片，請重新檢查。';
            }
            if (!isBackground || (!currentCard && activeQueue.length === 0)) {
                const msg = err && err.name === 'AbortError'
                    ? '載入記憶卡逾時，請檢查網路連線後重試。'
                    : (err && err.message ? `載入記憶卡失敗：${err.message}` : '載入記憶卡失敗，請重試。');
                showErrorBanner(msg, () => fetchCards(false));
            }
        })
        .finally(() => {
            timeout.clear();
            isFetching = false;
            activeFetchPromise = null;
            if (pendingFetch && !reviewSubmitting) {
                fetchCards(true);
            }
        });

    return activeFetchPromise;
}

function mergeCardsIntoActiveQueue(fetchedDue, fetchedNew, isBackground) {
    const serverMap = new Map();
    for (const card of fetchedDue) {
        serverMap.set(card.id, card);
    }
    for (const card of fetchedNew) {
        serverMap.set(card.id, card);
    }

    activeQueue = activeQueue
        .filter((card) => serverMap.has(card.id))
        .map((card) => {
            const latest = serverMap.get(card.id);
            card.front = latest.front;
            card.back = latest.back;
            card.card_type = latest.card_type;
            card.reps = latest.reps;
            return card;
        });

    const existingIds = new Set(activeQueue.map((c) => c.id));
    if (currentCard) {
        existingIds.add(currentCard.id);
    }

    const incomingDue = fetchedDue.filter((c) => !existingIds.has(c.id));
    const incomingNew = fetchedNew.filter((c) => !existingIds.has(c.id));

    shuffleArray(incomingDue);
    shuffleArray(incomingNew);

    if (activeQueue.length === 0 && !currentCard) {
        activeQueue = [...incomingDue, ...incomingNew];
        updateProgressUI();
        if (activeQueue.length > 0) {
            hideCompleteScreen();
            showNextCard();
        } else {
            renderEmptyOrWaitingState();
        }
        return;
    }

    const currentDueCards = activeQueue.filter((c) => c.reps > 0);
    const currentNewCards = activeQueue.filter((c) => c.reps === 0);

    activeQueue = [
        ...currentDueCards,
        ...incomingDue,
        ...currentNewCards,
        ...incomingNew,
    ];

    updateProgressUI();

    if (!completeScreen.classList.contains('hidden') && activeQueue.length > 0) {
        hideCompleteScreen();
        showNextCard();
    } else if (activeQueue.length === 0 && !currentCard) {
        renderEmptyOrWaitingState();
    }
}

function shuffleArray(array) {
    for (let i = array.length - 1; i > 0; i--) {
        const j = Math.floor(Math.random() * (i + 1));
        [array[i], array[j]] = [array[j], array[i]];
    }
}

function updateProgressUI() {
    let dueRemaining = activeQueue.filter((c) => c.reps > 0).length;
    let newRemaining = activeQueue.filter((c) => c.reps === 0).length;
    if (currentCard) {
        if (currentCard.reps > 0) dueRemaining++;
        else newRemaining++;
    }
    dueCountEl.textContent = dueRemaining;
    newCountEl.textContent = newRemaining;
}

function hideCompleteScreen() {
    clearInterval(countdownTimer);
    countdownTimer = null;
    completeScreen.classList.add('hidden');
    if (studyLoadingState) {
        studyLoadingState.classList.add('hidden');
    }
    cardContainer.classList.remove('hidden');
    interactionPanel.classList.remove('hidden');
}

function renderEmptyOrWaitingState() {
    if (studyLoadingState) {
        studyLoadingState.classList.add('hidden');
    }
    cardContainer.classList.add('hidden');
    interactionPanel.classList.add('hidden');
    completeScreen.classList.remove('hidden');

    clearInterval(countdownTimer);
    countdownTimer = null;

    if (!queueConfirmed) {
        completeFinishedState.classList.add('hidden');
        completeWaitingState.classList.remove('hidden');
        waitingTimerDisplay.textContent = '--:--';
        waitingMessage.textContent = '正在確認剩餘卡片…';
        return;
    }

    if (nextDueAt) {
        const targetTime = new Date(nextDueAt).getTime();
        if (!Number.isNaN(targetTime)) {
            const now = Date.now();
            const diffSeconds = Math.round((targetTime - now) / 1000);

            completeFinishedState.classList.add('hidden');
            completeWaitingState.classList.remove('hidden');

            if (diffSeconds > 0) {
                updateCountdownDisplay(targetTime);

                countdownTimer = setInterval(() => {
                    const remaining = updateCountdownDisplay(targetTime);
                    if (remaining <= 0) {
                        clearInterval(countdownTimer);
                        countdownTimer = null;
                        waitingMessage.textContent = '卡片已到期，正在載入...';
                        fetchCards(false);
                    }
                }, 1000);
            } else {
                waitingTimerDisplay.textContent = '00:00';
                waitingMessage.textContent = '卡片即將到期，正在向伺服器確認…';
                if (typeof document !== 'undefined' && !document.hidden && !pollTimer) {
                    startAutoPolling();
                }
            }
            return;
        }
    }

    completeWaitingState.classList.add('hidden');
    completeFinishedState.classList.remove('hidden');
    stopAutoPolling();
}

function updateCountdownDisplay(targetTime) {
    const remainingSeconds = Math.max(0, Math.round((targetTime - Date.now()) / 1000));
    const hours = Math.floor(remainingSeconds / 3600);
    const minutes = Math.floor((remainingSeconds % 3600) / 60);
    const seconds = remainingSeconds % 60;

    if (hours > 0) {
        waitingTimerDisplay.textContent = `${String(hours).padStart(2, '0')}:${String(minutes).padStart(2, '0')}:${String(seconds).padStart(2, '0')}`;
        waitingMessage.textContent = minutes > 0
            ? `下一張單字將於約 ${hours} 小時 ${minutes} 分鐘後可複習`
            : `下一張單字將於約 ${hours} 小時後可複習`;
    } else {
        waitingTimerDisplay.textContent = `${String(minutes).padStart(2, '0')}:${String(seconds).padStart(2, '0')}`;
        if (minutes > 0) {
            waitingMessage.textContent = `下一張單字將於約 ${minutes} 分鐘後可複習`;
        } else {
            waitingMessage.textContent = `下一張單字將於約 ${seconds} 秒後可複習`;
        }
    }
    return remainingSeconds;
}

function startAutoPolling() {
    stopAutoPolling();
    if (isSessionFinishedForToday()) return;
    pollTimer = setInterval(() => {
        if (isSessionFinishedForToday()) {
            stopAutoPolling();
            return;
        }
        if (!document.hidden) {
            fetchCards(true);
        }
    }, POLL_INTERVAL_MS);
}

function stopAutoPolling() {
    if (pollTimer) {
        clearInterval(pollTimer);
        pollTimer = null;
    }
}

function showNextCard() {
    if (studyLoadingState) {
        studyLoadingState.classList.add('hidden');
    }
    flipCard.classList.remove('can-flip');
    if (flipCard.dataset) {
        flipCard.dataset.revealed = 'false';
        flipCard.dataset.promptSide = 'front';
    }
    spellResultAlert.classList.add('hidden');
    spellResultAlert.className = 'spell-result-alert hidden';
    spellInput.value = '';
    reviewSubmitting = false;
    pendingReview = null;
    cardShownAt = null;
    setRatingButtonsSubmitting(false);

    if (activeQueue.length === 0) {
        currentCard = null;
        if (dictBtnBack) dictBtnBack.hidden = true;
        updateProgressUI();
        renderEmptyOrWaitingState();
        fetchCards(true);
        return;
    }

    cardContainer.classList.remove('hidden');
    interactionPanel.classList.remove('hidden');

    currentCard = activeQueue.shift();
    cardShownAt = Date.now();
    updateProgressUI();

    frontText.textContent = currentCard.front;
    backText.innerHTML = escapeHtml(currentCard.back).replace(/\n/g, '<br>');

    const typeText = currentCard.card_type === 'spell' ? '拼寫卡 (spell)' : '認得卡 (recognize)';
    const badgeClass = currentCard.card_type === 'spell' ? 'badge-spell-type' : 'badge-recognize-type';

    frontTypeBadge.textContent = typeText;
    frontTypeBadge.className = `badge ${badgeClass}`;
    backTypeBadge.textContent = typeText;
    backTypeBadge.className = `badge ${badgeClass}`;

    spellPanel.classList.add('hidden');
    ratingPanel.classList.add('hidden');
    showAnswerPanel.classList.add('hidden');

    if (currentCard.card_type === 'spell') {
        spellShownSide = Math.random() < 0.5 ? 'front' : 'back';

        if (spellShownSide === 'back') {
            spellPanel.classList.remove('hidden');
            showAnswerPanel.classList.add('hidden');
            requestAnimationFrame(() => spellInput.focus());
        } else {
            showAnswerPanel.classList.remove('hidden');
            flipCard.classList.add('can-flip');
        }
    } else {
        spellShownSide = 'front';
        showAnswerPanel.classList.remove('hidden');
        flipCard.classList.add('can-flip');
    }

    if (dictBtnBack) {
        dictBtnBack.hidden = spellShownSide === 'back';
    }

    if (flipCard.dataset) {
        flipCard.dataset.promptSide = spellShownSide;
        flipCard.dataset.revealed = 'false';
    }
}

function showAnswer() {
    if (!currentCard || showAnswerPanel.classList.contains('hidden')) return;
    if (flipCard.dataset) {
        flipCard.dataset.revealed = 'true';
    }
    flipCard.classList.remove('can-flip');
    showAnswerPanel.classList.add('hidden');
    ratingPanel.classList.remove('hidden');
}

function handleSpellingSubmit() {
    if (spellPanel.classList.contains('hidden') || !currentCard) return;
    const userInput = normalizeSpellText(spellInput.value);
    if (!userInput) {
        spellResultAlert.textContent = '請先輸入英文拼寫後再送出答案。';
        spellResultAlert.className = 'spell-result-alert spell-error';
        spellResultAlert.classList.remove('hidden');
        spellInput.focus();
        return;
    }

    const correctWord = normalizeSpellText(currentCard.front);

    if (typeof spellInput.blur === 'function') {
        spellInput.blur();
    }
    spellPanel.classList.add('hidden');
    spellResultAlert.classList.remove('hidden');
    ratingPanel.classList.remove('hidden');

    // Show front and back together so the correct answer and meaning can be compared.
    flipCard.classList.remove('can-flip');
    if (flipCard.dataset) {
        flipCard.dataset.revealed = 'true';
    }

    if (userInput === correctWord) {
        spellResultAlert.textContent = '🎉 拼寫正確！';
        spellResultAlert.className = 'spell-result-alert spell-success';
    } else {
        spellResultAlert.innerHTML = `
            <div class="spell-result-title">❌ 拼寫錯誤！</div>
            <div class="spell-result-details">
                <span>正確答案是：</span>
                <strong class="font-outfit font-lg">${escapeHtml(currentCard.front)}</strong>
                <span>您輸入的是：</span>
                <strong>${escapeHtml(spellInput.value)}</strong>
            </div>`;
        spellResultAlert.className = 'spell-result-alert spell-error';
    }
}

function isCsrfError(err) {
    if (!err || err.status !== 400) return false;
    return String(err.message || '').toLowerCase().includes('csrf');
}

async function refreshCsrfToken() {
    const timeout = createFetchTimeout();
    try {
        const fetchOptions = timeout.signal ? { signal: timeout.signal } : undefined;
        const res = await fetch('/study/api/csrf-token', fetchOptions);
        const data = await res.json().catch(() => ({}));
        if (!res.ok || !data.csrf_token) {
            return false;
        }
        csrfToken = data.csrf_token;
        if (csrfMeta && typeof csrfMeta.setAttribute === 'function') {
            csrfMeta.setAttribute('content', csrfToken);
        }
        return true;
    } catch (_err) {
        return false;
    } finally {
        timeout.clear();
    }
}

function submitReview(rating, hasRetriedCsrf = false) {
    if (reviewSubmitting || !currentCard || ratingPanel.classList.contains('hidden')) return;
    reviewSubmitting = true;
    queueVersion++;
    hideErrorBanner();
    const reviewedCardId = currentCard.id;
    const isRetrySameReview = pendingReview &&
        pendingReview.cardId === reviewedCardId &&
        pendingReview.rating === rating;
    const reviewRequestId = isRetrySameReview
        ? pendingReview.requestId
        : ((globalThis.crypto && crypto.randomUUID)
            ? crypto.randomUUID()
            : `${Date.now()}-${Math.random().toString(36).slice(2)}`);
    const duration = isRetrySameReview
        ? pendingReview.duration
        : (cardShownAt != null ? Math.max(0, Math.round(Date.now() - cardShownAt)) : 0);
    pendingReview = {
        cardId: reviewedCardId,
        rating,
        requestId: reviewRequestId,
        duration,
    };

    setRatingButtonsSubmitting(true, rating);

    const timeout = createFetchTimeout();
    const fetchOptions = {
        method: 'POST',
        headers: {
            'Content-Type': 'application/json',
            'X-CSRFToken': csrfToken,
        },
        body: JSON.stringify({
            card_id: reviewedCardId,
            rating: rating,
            request_id: reviewRequestId,
            duration: duration,
        }),
    };
    if (timeout.signal) {
        fetchOptions.signal = timeout.signal;
    }

    fetch('/study/api/review', fetchOptions)
        .then(async (res) => {
            const data = await res.json().catch(() => ({}));
            if (!res.ok) {
                const error = new Error(data.error || `HTTP ${res.status}`);
                error.status = res.status;
                throw error;
            }
            return data;
        })
        .then((data) => {
            timeout.clear();
            if (data.error) {
                throw new Error(data.error);
            }

            // Always remove the answered card. FSRS has already returned its
            // next due time; immediately re-queueing Again would bypass the
            // Learning/Relearning delay calculated by the scheduler.
            pendingReview = null;
            activeQueue = activeQueue.filter((card) => card.id !== reviewedCardId);
            queueConfirmed = false;
            queueVersion++;

            updateProgressUI();
            showNextCard();
        })
        .catch(async (err) => {
            console.error(err);
            timeout.clear();

            if (!hasRetriedCsrf && isCsrfError(err)) {
                const refreshed = await refreshCsrfToken();
                if (refreshed) {
                    reviewSubmitting = false;
                    submitReview(rating, true);
                    return;
                }
                reviewSubmitting = false;
                setRatingButtonsSubmitting(false);
                showErrorBanner('安全權杖（CSRF）已過期且自動更新失敗，請重新整理頁面後再試。', null, { sticky: true });
                return;
            }

            reviewSubmitting = false;
            setRatingButtonsSubmitting(false);

            if (isCsrfError(err)) {
                showErrorBanner('安全權杖（CSRF）已過期且自動更新失敗，請重新整理頁面後再試。', null, { sticky: true });
                return;
            }

            if (err.status === 404) {
                pendingReview = null;
                activeQueue = activeQueue.filter((card) => card.id !== reviewedCardId);
                const hadRemaining = activeQueue.length > 0;
                currentCard = null;
                queueConfirmed = false;
                queueVersion++;
                showErrorBanner(err.message || '此卡片已被刪除，已從本次學習佇列移除。', null, { sticky: true });
                updateProgressUI();
                showNextCard();
                if (hadRemaining || pendingFetch) {
                    fetchCards(true);
                }
                return;
            }

            if (err.status === 409) {
                pendingReview = null;
                activeQueue = activeQueue.filter((card) => card.reps > 0);
                const hadDueCards = activeQueue.length > 0;
                currentCard = null;
                queueConfirmed = false;
                showErrorBanner(err.message || '已達每日新卡上限，正在同步剩餘待複習卡片…', null, { sticky: true });
                showNextCard();
                if (hadDueCards || pendingFetch) {
                    fetchCards(true);
                }
                return;
            }

            const msg = err && err.name === 'AbortError'
                ? '送出作答逾時，請重試。'
                : (err && err.message ? err.message : '送出作答結果時發生錯誤！');
            showErrorBanner(msg, () => submitReview(rating));
            if (pendingFetch) {
                fetchCards(true);
            }
        });
}

function openDictionary(word) {
    if (!word || typeof word !== 'string' || !word.trim()) return;
    const cleanWord = encodeURIComponent(word.trim().replace(/\s+/g, '-'));
    const url = `https://dictionary.cambridge.org/dictionary/english-chinese-traditional/${cleanWord}`;
    window.open(url, '_blank', 'noopener,noreferrer');
}

function handleRecheckClick(button) {
    if (!button || button.disabled) return;
    button.disabled = true;
    const origHtml = button.innerHTML;
    button.innerHTML = '<span class="btn-spinner" aria-hidden="true"></span> 檢查中...';
    return fetchCards(false).finally(() => {
        button.disabled = false;
        button.innerHTML = origHtml;
    });
}

function handleSpellInputKeydown(e) {
    if (e.isComposing || e.keyCode === 229) return;
    if (e.key === 'Enter') {
        e.preventDefault();
        handleSpellingSubmit();
    }
}

function handleGlobalKeydown(e) {
    if (e.ctrlKey || e.metaKey || e.altKey || e.repeat) return;

    const activeEl = document.activeElement;
    const targetEl = e.target;
    const isTyping = (el) => {
        if (!el) return false;
        const tag = el.tagName;
        return tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || Boolean(el.isContentEditable);
    };
    if (isTyping(activeEl) || isTyping(targetEl)) return;

    if (e.key === ' ' || e.key === 'Spacebar') {
        const isDictBtnFocus = activeEl && (activeEl.id === 'dict-btn' || activeEl.id === 'dict-btn-back');
        const isInteractiveFocus = activeEl && !isDictBtnFocus && (activeEl.tagName === 'BUTTON' || activeEl.tagName === 'A');
        if (isInteractiveFocus) return;
        if (!showAnswerPanel.classList.contains('hidden')) {
            e.preventDefault();
            if (isDictBtnFocus && typeof activeEl.blur === 'function') {
                activeEl.blur();
            }
            showAnswer();
        } else if (!ratingPanel.classList.contains('hidden')) {
            e.preventDefault();
        }
        return;
    }

    if (!ratingPanel.classList.contains('hidden')) {
        if (e.key === '1') submitReview(1);
        else if (e.key === '2') submitReview(2);
        else if (e.key === '3') submitReview(3);
        else if (e.key === '4') submitReview(4);
    }
}

function setupEventListeners() {
    btnShowAnswer.addEventListener('click', showAnswer);

    flipCard.addEventListener('click', (e) => {
        if (e.target && typeof e.target.closest === 'function' && e.target.closest('button, a')) {
            return;
        }
        if (typeof window !== 'undefined' && window.getSelection && window.getSelection().toString()) {
            return;
        }
        if (!showAnswerPanel.classList.contains('hidden')) {
            showAnswer();
        }
    });

    spellSubmitBtn.addEventListener('click', handleSpellingSubmit);
    spellInput.addEventListener('keydown', handleSpellInputKeydown);
    spellInput.addEventListener('input', () => {
        if (!spellPanel.classList.contains('hidden')) {
            spellResultAlert.classList.add('hidden');
        }
    });

    const openDictLink = () => {
        if (!currentCard || !currentCard.front) return;
        if (flipCard?.dataset?.promptSide === 'back' && flipCard?.dataset?.revealed !== 'true') {
            return;
        }
        openDictionary(currentCard.front);
    };
    dictBtn.addEventListener('click', (e) => {
        e.stopPropagation();
        if (typeof dictBtn.blur === 'function') dictBtn.blur();
        openDictLink();
    });
    dictBtnBack.addEventListener('click', (e) => {
        e.stopPropagation();
        if (typeof dictBtnBack.blur === 'function') dictBtnBack.blur();
        openDictLink();
    });

    ratingButtons.forEach((btn) => {
        btn.addEventListener('click', () => {
            const rating = Number.parseInt(btn.getAttribute('data-rating'), 10);
            submitReview(rating);
        });
    });

    document.addEventListener('keydown', handleGlobalKeydown);

    if (btnRecheckNow) {
        btnRecheckNow.addEventListener('click', () => handleRecheckClick(btnRecheckNow));
    }
    if (btnRecheckFinished) {
        btnRecheckFinished.addEventListener('click', () => handleRecheckClick(btnRecheckFinished));
    }

    if (errorRetryBtn) {
        errorRetryBtn.addEventListener('click', () => {
            if (lastRetryAction) {
                lastRetryAction();
            }
        });
    }
    if (errorDismissBtn) {
        errorDismissBtn.addEventListener('click', hideErrorBanner);
    }

    document.addEventListener('visibilitychange', () => {
        if (document.hidden) {
            stopAutoPolling();
            return;
        }
        const dueArrived = Boolean(nextDueAt && new Date(nextDueAt).getTime() <= Date.now());
        if (dueArrived || Date.now() - lastFetchAt >= VISIBILITY_COOLDOWN_MS) {
            fetchCards(true);
        }
        if (!isSessionFinishedForToday()) {
            startAutoPolling();
        }
    });
}
