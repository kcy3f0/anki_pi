// Global UI Interactions: Theme, Flash Messages, Modals, Confirm Dialogs, ARIA Tabs, and Settings Controls

(function () {
    const themeToggleBtn = document.getElementById('theme-toggle');

    function updateThemeState() {
        if (!themeToggleBtn) return;
        const isDark = document.documentElement.classList.contains('dark-mode');
        themeToggleBtn.setAttribute('aria-pressed', String(isDark));
    }

    if (themeToggleBtn) {
        updateThemeState();
        themeToggleBtn.addEventListener('click', () => {
            const isDarkMode = document.documentElement.classList.toggle('dark-mode');
            localStorage.setItem('dark-mode', String(isDarkMode));
            updateThemeState();
        });
    }

    // Accessible Modal Manager
    let activeModal = null;
    let lastFocusedElement = null;
    let pendingConfirmForm = null;

    function getFocusableElements(container) {
        return Array.from(
            container.querySelectorAll(
                'a[href], button:not([disabled]), textarea:not([disabled]), input:not([disabled]):not([type="hidden"]), select:not([disabled]), [tabindex]:not([tabindex="-1"])'
            )
        ).filter((el) => el.offsetParent !== null);
    }

    function openModal(id) {
        const modal = document.getElementById(id);
        if (!modal) return;
        if (activeModal && activeModal !== modal) {
            closeModal(activeModal.id, { restoreFocus: false });
        }
        lastFocusedElement = document.activeElement;
        activeModal = modal;
        modal.classList.add('show');
        modal.setAttribute('aria-hidden', 'false');

        const focusables = getFocusableElements(modal);
        const preferred =
            modal.querySelector('#confirm-dialog-cancel') ||
            modal.querySelector('input:not([type="hidden"]):not([disabled]), textarea:not([disabled]), select:not([disabled])') ||
            focusables[0];
        if (preferred) {
            requestAnimationFrame(() => preferred.focus());
        }
    }

    function closeModal(id, options = { restoreFocus: true }) {
        const modal = id ? document.getElementById(id) : activeModal;
        if (!modal) return;
        modal.classList.remove('show');
        modal.setAttribute('aria-hidden', 'true');
        if (modal.id === 'confirm-dialog-modal') {
            pendingConfirmForm = null;
        }
        if (activeModal === modal) {
            activeModal = null;
        }
        if (options.restoreFocus && lastFocusedElement && typeof lastFocusedElement.focus === 'function') {
            if (document.contains(lastFocusedElement)) {
                lastFocusedElement.focus();
            }
            lastFocusedElement = null;
        }
    }

    window.openModal = openModal;
    window.closeModal = closeModal;

    document.addEventListener('click', (event) => {
        const openTrigger = event.target.closest('[data-modal-open]');
        if (openTrigger) {
            openModal(openTrigger.getAttribute('data-modal-open'));
            return;
        }

        const closeTrigger = event.target.closest('[data-modal-close]');
        if (closeTrigger) {
            closeModal(closeTrigger.getAttribute('data-modal-close'));
            return;
        }

        if (event.target.classList && event.target.classList.contains('modal')) {
            closeModal(event.target.id);
        }
    });

    document.addEventListener('keydown', (event) => {
        if (!activeModal) return;

        if (event.key === 'Escape') {
            event.preventDefault();
            closeModal(activeModal.id);
            return;
        }

        if (event.key === 'Tab') {
            const focusables = getFocusableElements(activeModal);
            if (focusables.length === 0) return;
            const first = focusables[0];
            const last = focusables[focusables.length - 1];
            if (event.shiftKey && document.activeElement === first) {
                event.preventDefault();
                last.focus();
            } else if (!event.shiftKey && document.activeElement === last) {
                event.preventDefault();
                first.focus();
            }
        }
    });

    // Global Form Confirmation Dialog (form[data-confirm])
    const TONE_CLASSES = ['btn-primary', 'btn-danger', 'btn-warning', 'btn-success'];

    function resolveConfirmButtonClass(tone) {
        if (tone === 'danger') return 'btn-danger';
        if (tone === 'warning') return 'btn-warning';
        if (tone === 'success') return 'btn-success';
        return 'btn-primary';
    }

    function openConfirmForForm(form) {
        const modal = document.getElementById('confirm-dialog-modal');
        const titleEl = document.getElementById('confirm-dialog-title');
        const messageEl = document.getElementById('confirm-dialog-message');
        const okBtn = document.getElementById('confirm-dialog-ok');
        if (!modal || !titleEl || !messageEl || !okBtn) {
            return false;
        }

        titleEl.textContent = form.dataset.confirmTitle || '確認操作';
        messageEl.textContent = form.dataset.confirm || '確定要執行此操作嗎？';
        okBtn.textContent = form.dataset.confirmOk || '確定';
        TONE_CLASSES.forEach((cls) => okBtn.classList.remove(cls));
        okBtn.classList.add(resolveConfirmButtonClass(form.dataset.confirmTone));

        pendingConfirmForm = form;
        openModal('confirm-dialog-modal');
        return true;
    }

    document.addEventListener('submit', (event) => {
        const target = event.target;
        const form = target && typeof target.closest === 'function' ? target.closest('form[data-confirm]') : null;
        if (!form || form.dataset.confirmed === 'true') {
            return;
        }

        event.preventDefault();
        openConfirmForForm(form);
    });

    // Accessible Tabs (e.g. exams.html)
    function activateTab(tabBtn) {
        const tablist = tabBtn.closest('[role="tablist"]');
        if (!tablist) return;
        const targetId = tabBtn.getAttribute('aria-controls') || tabBtn.getAttribute('data-tab-target');
        if (!targetId) return;

        const tabs = tablist.querySelectorAll('[role="tab"]');
        tabs.forEach((btn) => {
            const isSelected = btn === tabBtn;
            btn.classList.toggle('active', isSelected);
            btn.setAttribute('aria-selected', String(isSelected));
            btn.setAttribute('tabindex', isSelected ? '0' : '-1');
            const panelId = btn.getAttribute('aria-controls') || btn.getAttribute('data-tab-target');
            if (panelId) {
                const panel = document.getElementById(panelId);
                if (panel) {
                    panel.classList.toggle('active-content', isSelected);
                    panel.hidden = !isSelected;
                }
            }
        });
    }

    document.addEventListener('DOMContentLoaded', () => {
        // Initialize any server-opened modal (e.g. validation errors)
        const preOpenedModal = document.querySelector('.modal.show');
        if (preOpenedModal) {
            activeModal = preOpenedModal;
            preOpenedModal.setAttribute('aria-hidden', 'false');
            const focusables = getFocusableElements(preOpenedModal);
            if (focusables[0]) {
                requestAnimationFrame(() => focusables[0].focus());
            }
        }

        // Wire global confirmation OK / Cancel buttons
        const confirmOkBtn = document.getElementById('confirm-dialog-ok');
        if (confirmOkBtn) {
            confirmOkBtn.addEventListener('click', () => {
                const form = pendingConfirmForm;
                pendingConfirmForm = null;
                if (!form) {
                    closeModal('confirm-dialog-modal');
                    return;
                }
                form.dataset.confirmed = 'true';
                closeModal('confirm-dialog-modal', { restoreFocus: false });
                if (typeof form.requestSubmit === 'function') {
                    form.requestSubmit();
                } else {
                    form.submit();
                }
            });
        }

        const confirmCancelBtn = document.getElementById('confirm-dialog-cancel');
        if (confirmCancelBtn) {
            confirmCancelBtn.addEventListener('click', () => {
                closeModal('confirm-dialog-modal');
            });
        }

        // Flash message close button + auto-dismiss
        document.querySelectorAll('.flash-close').forEach((btn) => {
            btn.addEventListener('click', () => {
                const flash = btn.closest('.flash-message');
                if (flash) flash.remove();
            });
        });

        const flashes = document.querySelectorAll('.flash-message');
        flashes.forEach((flash) => {
            setTimeout(() => {
                if (flash.parentElement) {
                    flash.style.opacity = '0';
                    flash.style.transform = 'translateY(-8px)';
                    flash.style.transition = 'all 0.4s ease';
                    setTimeout(() => flash.remove(), 400);
                }
            }, 5000);
        });

        // Wire ARIA tablists
        document.querySelectorAll('[role="tablist"]').forEach((tablist) => {
            const tabs = Array.from(tablist.querySelectorAll('[role="tab"]'));
            tabs.forEach((tab, index) => {
                tab.addEventListener('click', () => activateTab(tab));
                tab.addEventListener('keydown', (event) => {
                    let nextIndex = null;
                    if (event.key === 'ArrowRight') nextIndex = (index + 1) % tabs.length;
                    else if (event.key === 'ArrowLeft') nextIndex = (index - 1 + tabs.length) % tabs.length;
                    else if (event.key === 'Home') nextIndex = 0;
                    else if (event.key === 'End') nextIndex = tabs.length - 1;
                    if (nextIndex !== null) {
                        event.preventDefault();
                        activateTab(tabs[nextIndex]);
                        tabs[nextIndex].focus();
                    }
                });
            });
        });

        // Settings Desired Retention Slider
        const slider = document.getElementById('desired-retention-slider');
        const valueDisplay = document.getElementById('desired-retention-value');
        if (slider && valueDisplay) {
            slider.addEventListener('input', () => {
                const percent = Math.round(parseFloat(slider.value) * 100);
                valueDisplay.textContent = `${percent}%`;
            });
        }
    });
})();
