/**
 * ComfyUI-llama-cpp-vlm
 * Long Combo menus (especially prompt presets) become scrollable.
 *
 * We intentionally apply this only to LiteGraph context menus that contain
 * many entries. Normal short Combo menus keep ComfyUI's default behavior.
 */
(function () {
    "use strict";

    const EXTENSION_NAME = "llama-cpp-vlm.prompt-preset-scroll";
    const MENU_CLASS = "llama-cpp-scrollable-menu";
    const MIN_ITEMS = 12;
    const MAX_HEIGHT = "min(70vh, 620px)";

    function applyScrollableMenu(menu) {
        if (!menu || !menu.classList || menu.classList.contains(MENU_CLASS)) {
            return;
        }

        const entries = menu.querySelectorAll(":scope > .litemenu-entry");
        if (entries.length < MIN_ITEMS) {
            return;
        }

        menu.classList.add(MENU_CLASS);
        menu.style.maxHeight = MAX_HEIGHT;
        menu.style.overflowY = "auto";
        menu.style.overflowX = "hidden";
        menu.style.overscrollBehavior = "contain";
        menu.style.scrollbarGutter = "stable";
    }

    function scanMenus(root) {
        if (!(root instanceof Element) && root !== document) {
            return;
        }

        if (root.matches && root.matches(".litecontextmenu")) {
            applyScrollableMenu(root);
        }

        root.querySelectorAll?.(".litecontextmenu").forEach(applyScrollableMenu);
    }

    function install() {
        if (window.__llamaCppPromptPresetScrollInstalled) {
            return;
        }
        window.__llamaCppPromptPresetScrollInstalled = true;

        const style = document.createElement("style");
        style.dataset.llamaCppPromptPresetScroll = "true";
        style.textContent = `
            .litecontextmenu.${MENU_CLASS} {
                max-height: ${MAX_HEIGHT} !important;
                overflow-y: auto !important;
                overflow-x: hidden !important;
                overscroll-behavior: contain;
                scrollbar-gutter: stable;
            }
        `;
        document.head.appendChild(style);

        // LiteGraph creates ContextMenu as a DOM node. Observe newly-created
        // menus instead of replacing LiteGraph's ContextMenu implementation.
        const observer = new MutationObserver((mutations) => {
            for (const mutation of mutations) {
                for (const node of mutation.addedNodes) {
                    if (node.nodeType === Node.ELEMENT_NODE) {
                        scanMenus(node);
                    }
                }
            }
        });
        observer.observe(document.body, { childList: true, subtree: true });

        scanMenus(document);

        // LiteGraph's legacy ContextMenu installs a capture-phase wheel
        // handler that moves the menu. Stop that handler for our scrollable
        // menus so the browser can scroll the menu itself.
        document.addEventListener("wheel", (event) => {
            const target = event.target instanceof Element
                ? event.target.closest(`.litecontextmenu.${MENU_CLASS}`)
                : null;
            if (!target) {
                return;
            }
            event.stopImmediatePropagation();
        }, true);
    }

    function registerWithComfy() {
        const app = window.app;
        if (app && typeof app.registerExtension === "function") {
            app.registerExtension({
                name: EXTENSION_NAME,
                setup() {
                    install();
                },
            });
            return true;
        }
        return false;
    }

    if (!registerWithComfy()) {
        window.addEventListener("load", () => {
            if (!registerWithComfy()) {
                install();
            }
        }, { once: true });
    }
})();
