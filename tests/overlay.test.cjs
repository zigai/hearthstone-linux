"use strict";

const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const template = readFileSync(path.join(__dirname, "../hearthstone/assets/overlay.js"), "utf8");

function renderScript({ primaryDisplay = "DP-1", startMaximized = true } = {}) {
    return template
        .replace('"__PRIMARY_DISPLAY__"', JSON.stringify(primaryDisplay))
        .replace("__START_MAXIMIZED__", startMaximized ? "true" : "false");
}

function signal() {
    const listeners = [];
    return {
        connect(listener) {
            listeners.push(listener);
        },
        emit(...args) {
            for (const listener of [...listeners]) listener(...args);
        },
    };
}

function windowFixture(caption, pid, overrides = {}) {
    const maximizeCalls = [];
    const window = {
        caption,
        pid,
        resourceClass: "steam_app_0",
        managed: true,
        minimized: false,
        fullScreen: false,
        keepAbove: false,
        noBorder: false,
        skipTaskbar: false,
        skipSwitcher: false,
        desktopWindow: false,
        dock: false,
        opacity: 1,
        desktopFileName: "",
        frameGeometry: { x: 100, y: 100, width: 1000, height: 740 },
        clientGeometry: { x: 104, y: 136, width: 992, height: 700 },
        setMaximize(vertical, horizontal) {
            maximizeCalls.push([vertical, horizontal]);
        },
        ...overrides,
        closed: signal(),
        clientGeometryChanged: signal(),
        outputChanged: signal(),
    };
    const geometryWrites = [];
    for (const property of ["caption", "frameGeometry", "minimized", "fullScreen", "keepAbove"]) {
        let value = window[property];
        window[`${property}Changed`] = signal();
        Object.defineProperty(window, property, {
            enumerable: true,
            get() {
                return value;
            },
            set(next) {
                if (property === "frameGeometry") geometryWrites.push({ ...next });
                if (value === next) return;
                value = next;
                window[`${property}Changed`].emit();
            },
        });
    }
    return { window, geometryWrites, maximizeCalls };
}

function host(
    windows,
    activeWindow = null,
    {
        primaryDisplay = "DP-1",
        startMaximized = true,
        screens = undefined,
        maximizeArea = null,
        stackingOrder = null,
    } = {},
) {
    const list = [...windows];
    const stack = stackingOrder ? [...stackingOrder] : null;
    const dbusCalls = [];
    const workspace = {
        activeWindow,
        screens,
        get stackingOrder() {
            return stack ? [...stack] : undefined;
        },
        windowList: () => [...list],
        windowAdded: signal(),
        windowRemoved: signal(),
        windowActivated: signal(),
        stackingOrderChanged: signal(),
        currentDesktopChanged: signal(),
        clientArea: maximizeArea ? () => maximizeArea : undefined,
    };
    const KWin = { MaximizeArea: 2 };
    const callDBus = (...args) => {
        dbusCalls.push(args);
    };
    vm.runInNewContext(
        renderScript({ primaryDisplay, startMaximized }),
        { workspace, KWin, callDBus },
        { filename: "overlay.js", timeout: 1000 },
    );
    return {
        dbusCalls,
        add(window) {
            list.push(window);
            if (stack) stack.push(window);
            workspace.windowAdded.emit(window);
        },
        activate(window) {
            if (stack && window) {
                const idx = stack.indexOf(window);
                if (idx !== -1) {
                    stack.splice(idx, 1);
                    stack.push(window);
                }
            }
            workspace.activeWindow = window;
            workspace.windowActivated.emit(window);
        },
        setStackingOrder(nextStack) {
            if (!stack) return;
            stack.splice(0, stack.length, ...nextStack);
            workspace.stackingOrderChanged.emit();
        },
        close(window) {
            list.splice(list.indexOf(window), 1);
            if (stack) {
                const idx = stack.indexOf(window);
                if (idx !== -1) stack.splice(idx, 1);
            }
            if (workspace.activeWindow === window) workspace.activeWindow = null;
            window.closed.emit();
            workspace.windowRemoved.emit(window);
        },
    };
}

function assertGeometry(actual, expected) {
    assert.deepEqual({ ...actual }, expected);
}

test("position follows client origin without resizing WPF", () => {
    const game = windowFixture("Hearthstone", 10);
    const overlay = windowFixture("HearthstoneOverlay", 20, { fullScreen: true });
    host([game.window, overlay.window], game.window);
    assertGeometry(overlay.window.frameGeometry, { x: 104, y: 136, width: 1000, height: 740 });
    assert.equal(overlay.window.noBorder, true);
    assert.equal(overlay.window.skipTaskbar, true);
    assert.equal(overlay.window.skipSwitcher, true);
    assert.equal(overlay.geometryWrites.length, 1);
});

test("fits game to usable work area without setMaximize and allows system fullscreen toggle afterward", () => {
    const dp1 = { name: "DP-1", geometry: { x: 1271, y: 473, width: 2259, height: 1271 } };
    const area = { x: 1271, y: 473, width: 2259, height: 1227 };
    const game = windowFixture("Hearthstone", 10, {
        output: dp1,
        fullScreen: true,
        frameGeometry: { x: 1271, y: 430, width: 2259, height: 1310 },
    });
    host([game.window], game.window, {
        primaryDisplay: "DP-1",
        startMaximized: true,
        screens: [dp1],
        maximizeArea: area,
    });

    assert.equal(game.window.fullScreen, false);
    assert.deepEqual(game.maximizeCalls, [], "must not call setMaximize because Unity snaps back");
    assertGeometry(game.window.frameGeometry, area);

    // User toggling fullscreen via KWin later must be respected without reverting.
    game.window.fullScreen = true;
    assert.equal(game.window.fullScreen, true);

    // Toggling fullscreen back off clamps oversized frames inside the usable work area.
    game.window.frameGeometry = { x: 1271, y: 430, width: 2259, height: 1310 };
    game.window.fullScreen = false;
    assert.equal(game.window.fullScreen, false);
    assertGeometry(game.window.frameGeometry, area);
});

test("unmanaged override-redirect Wine overlay hides via opacity when covered or minimized", () => {
    const dp1 = { name: "DP-1", geometry: { x: 1271, y: 473, width: 2259, height: 1271 } };
    const dp3 = { name: "DP-3", geometry: { x: 3530, y: 36, width: 1271, height: 2259 } };
    const game = windowFixture("Hearthstone", 10, {
        output: dp1,
        frameGeometry: { x: 1271, y: 473, width: 2259, height: 1227 },
    }).window;
    const browser = windowFixture("Browser", 30, {
        resourceClass: "helium",
        output: dp1,
        frameGeometry: { x: 1271, y: 473, width: 2259, height: 1227 },
    }).window;
    const tracker = windowFixture("Hearthstone Deck Tracker", 20, {
        output: dp3,
        frameGeometry: { x: 3600, y: 150, width: 1200, height: 600 },
    }).window;
    const unmanagedOverlay = windowFixture("", 20, {
        managed: false,
        resourceClass: "steam_app_default",
        output: dp1,
        frameGeometry: { x: 1271, y: 498, width: 2259, height: 1202 },
    }).window;

    // Browser is stacked above Hearthstone on DP-1 while unmanaged overlay sits on top of everything.
    const desktop = host([tracker, game, browser, unmanagedOverlay], browser, {
        screens: [dp1, dp3],
        stackingOrder: [tracker, game, browser, unmanagedOverlay],
    });
    assert.equal(unmanagedOverlay.opacity, 0);
    assert.deepEqual(desktop.dbusCalls, [
        [
            "io.github.hearthstone_linux.Overlay",
            "/Overlay",
            "io.github.hearthstone_linux.Overlay",
            "SetInputEnabled",
            false,
            "20",
        ],
    ]);

    // Focusing tracker on another monitor while browser STILL covers Hearthstone keeps overlay hidden
    // without emitting redundant D-Bus calls.
    desktop.activate(tracker);
    assert.equal(unmanagedOverlay.opacity, 0);
    assert.equal(desktop.dbusCalls.length, 1);

    // Focusing Hearthstone uncovers it and restores overlay opacity and input.
    desktop.activate(game);
    assert.equal(unmanagedOverlay.opacity, 1);
    assert.equal(desktop.dbusCalls.at(-1)[4], true);

    // Focusing tracker on right monitor while Hearthstone is uncovered keeps overlay visible.
    desktop.activate(tracker);
    assert.equal(unmanagedOverlay.opacity, 1);
    assert.equal(desktop.dbusCalls.length, 2);

    // Raising browser above Hearthstone via stacking order alone hides and disables input immediately.
    desktop.setStackingOrder([tracker, game, browser, unmanagedOverlay]);
    assert.equal(unmanagedOverlay.opacity, 0);
    assert.equal(desktop.dbusCalls.at(-1)[4], false);

    // Restoring Hearthstone on top restores visibility and input.
    desktop.setStackingOrder([tracker, browser, game, unmanagedOverlay]);
    assert.equal(unmanagedOverlay.opacity, 1);
    assert.equal(desktop.dbusCalls.at(-1)[4], true);

    // Minimizing Hearthstone hides the overlay and disables input immediately.
    game.minimized = true;
    assert.equal(unmanagedOverlay.opacity, 0);
    assert.equal(desktop.dbusCalls.at(-1)[4], false);

    // Replacing the unmanaged overlay while covered immediately disables input on the new window.
    desktop.close(unmanagedOverlay);
    const replacementOverlay = windowFixture("", 99, {
        managed: false,
        resourceClass: "steam_app_default",
        output: dp1,
        frameGeometry: { x: 1271, y: 498, width: 2259, height: 1202 },
    }).window;
    desktop.add(replacementOverlay);
    assert.equal(replacementOverlay.opacity, 0);
    assert.deepEqual(desktop.dbusCalls.at(-1).slice(4), [false, "99"]);

    // Restoring Hearthstone makes it visible and interactive again.
    game.minimized = false;
    assert.equal(replacementOverlay.opacity, 1);
    assert.deepEqual(desktop.dbusCalls.at(-1).slice(4), [true, "99"]);
});

test("does not invoke D-Bus overlay helper when no unmanaged overlay exists", () => {
    const dp1 = { name: "DP-1", geometry: { x: 0, y: 0, width: 2200, height: 1200 } };
    const browser = windowFixture("Browser", 30, {
        resourceClass: "firefox",
        output: dp1,
    }).window;
    const desktop = host([browser], browser, { screens: [dp1] });
    desktop.activate(browser);
    assert.deepEqual(desktop.dbusCalls, []);
});

test("managed overlay hides when game is minimized or covered on same display, stays visible when focusing another monitor", () => {
    const dp1 = { name: "DP-1", geometry: { x: 0, y: 0, width: 2200, height: 1200 } };
    const dp2 = { name: "DP-2", geometry: { x: 2200, y: 0, width: 1200, height: 2000 } };
    const game = windowFixture("Hearthstone", 10, { output: dp1 }).window;
    const overlay = windowFixture("HearthstoneOverlay", 20, { output: dp1 }).window;
    const sameScreenApp = windowFixture("Browser", 30, {
        resourceClass: "firefox",
        output: dp1,
    }).window;
    const otherScreenApp = windowFixture("Chat", 31, {
        resourceClass: "chat",
        output: dp2,
    }).window;
    const desktop = host([game, overlay, sameScreenApp, otherScreenApp], game, {
        screens: [dp1, dp2],
    });

    assert.equal(overlay.keepAbove, true);
    assert.equal(overlay.minimized, false);

    desktop.activate(otherScreenApp);
    assert.equal(overlay.keepAbove, true);
    assert.equal(overlay.minimized, false);

    desktop.activate(sameScreenApp);
    assert.equal(overlay.keepAbove, false);
    assert.equal(overlay.minimized, true);

    overlay.keepAbove = true;
    overlay.minimized = false;
    assert.equal(overlay.keepAbove, false);
    assert.equal(overlay.minimized, true);

    desktop.activate(game);
    assert.equal(overlay.keepAbove, true);
    assert.equal(overlay.minimized, false);

    game.minimized = true;
    desktop.activate(otherScreenApp);
    assert.equal(overlay.keepAbove, false);
    assert.equal(overlay.minimized, true);

    game.minimized = false;
    desktop.activate(game);
    assert.equal(overlay.keepAbove, true);
    assert.equal(overlay.minimized, false);
});

test("closing game minimizes overlay and a replacement game restores it", () => {
    const game = windowFixture("Hearthstone", 10).window;
    const overlay = windowFixture("HearthstoneOverlay", 20);
    const desktop = host([game, overlay.window], game);
    desktop.close(game);
    assert.equal(overlay.window.keepAbove, false);
    assert.equal(overlay.window.minimized, true);

    const replacement = windowFixture("Hearthstone", 11, {
        clientGeometry: { x: 700, y: 200, width: 800, height: 600 },
    });
    desktop.add(replacement.window);
    desktop.activate(replacement.window);
    assert.equal(overlay.window.minimized, false);
    assert.equal(overlay.window.keepAbove, true);
    assertGeometry(overlay.window.frameGeometry, { x: 700, y: 200, width: 1000, height: 740 });
});

test("routes game from side monitor to primary and fits usable area once output switches", () => {
    const dp2 = { name: "DP-2", geometry: { x: 0, y: 0, width: 1200, height: 2000 } };
    const dp1 = { name: "DP-1", geometry: { x: 1271, y: 473, width: 2259, height: 1271 } };
    const area = { x: 1271, y: 473, width: 2259, height: 1227 };
    const game = windowFixture("Hearthstone", 10, {
        output: dp2,
        frameGeometry: { x: 10, y: 100, width: 1000, height: 740 },
        clientGeometry: { x: 10, y: 125, width: 1000, height: 715 },
    });
    host([game.window], game.window, {
        primaryDisplay: "DP-1",
        startMaximized: true,
        screens: [dp2, dp1],
        maximizeArea: area,
    });
    assert.equal(game.window.frameGeometry.x, 1271);
    assert.equal(game.window.frameGeometry.y, 473);
    assert.equal(game.window.frameGeometry.width, 2259);

    // Once KWin moves the window onto DP-1 and emits outputChanged, work-area sizing runs there.
    game.window.output = dp1;
    game.window.outputChanged.emit();
    assertGeometry(game.window.frameGeometry, area);
});

test("detects covering windows across distinct KWin output wrapper objects with the same name", () => {
    const dp1a = { name: "DP-1", geometry: { x: 0, y: 0, width: 1920, height: 1080 } };
    const dp1b = { name: "DP-1", geometry: { x: 0, y: 0, width: 1920, height: 1080 } };
    const game = windowFixture("Hearthstone", 10, {
        output: dp1a,
        frameGeometry: { x: 0, y: 0, width: 1920, height: 1040 },
    }).window;
    const browser = windowFixture("Browser", 30, {
        resourceClass: "firefox",
        output: dp1b,
        frameGeometry: { x: 0, y: 0, width: 1920, height: 1040 },
    }).window;
    const unmanaged = windowFixture("", 20, {
        managed: false,
        output: dp1a,
        frameGeometry: { x: 0, y: 0, width: 1920, height: 1040 },
    }).window;

    const desktop = host([game, browser, unmanaged], browser, {
        primaryDisplay: "",
        startMaximized: false,
        screens: [dp1a],
        stackingOrder: [game, browser, unmanaged],
    });
    assert.equal(unmanaged.opacity, 0);
    assert.equal(desktop.dbusCalls.at(-1)[4], false);
});

test("ignores late window signals after close and restores unmanaged overlay when shrunk", () => {
    const dp1 = { name: "DP-1", geometry: { x: 0, y: 0, width: 1920, height: 1080 } };
    const game = windowFixture("Hearthstone", 10, {
        output: dp1,
        frameGeometry: { x: 0, y: 0, width: 1920, height: 1040 },
    }).window;
    const managed = windowFixture("HearthstoneOverlay", 20, {
        output: dp1,
        frameGeometry: { x: 0, y: 0, width: 1920, height: 1040 },
    }).window;
    const unmanaged = windowFixture("", 20, {
        managed: false,
        output: dp1,
        frameGeometry: { x: 0, y: 0, width: 800, height: 600 },
    }).window;

    const desktop = host([game, managed, unmanaged], game, {
        primaryDisplay: "",
        startMaximized: false,
        screens: [dp1],
    });
    desktop.close(game);
    assert.equal(managed.minimized, true);
    assert.equal(unmanaged.opacity, 0);

    // Late geometry update on closed game must not resurrect it.
    game.frameGeometry = { x: 1, y: 1, width: 1920, height: 1040 };
    assert.equal(managed.minimized, true);

    // Shrinking a hidden unmanaged overlay below 300x200 restores opacity and input.
    unmanaged.frameGeometry = { x: 0, y: 0, width: 200, height: 100 };
    assert.equal(unmanaged.opacity, 1);
    assert.equal(desktop.dbusCalls.at(-1)[4], true);
});
