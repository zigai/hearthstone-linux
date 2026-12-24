// KWin manages game window placement/work-area sizing and overlay visibility
// (including unmanaged override_redirect Wine overlays via opacity and X11 ShapeInput).
const PRIMARY_DISPLAY = "__PRIMARY_DISPLAY__";
const START_MAXIMIZED = __START_MAXIMIZED__;
const OVERLAY_DBUS_SERVICE = "io.github.hearthstone_linux.Overlay";
const OVERLAY_DBUS_PATH = "/Overlay";
const OVERLAY_DBUS_INTERFACE = "io.github.hearthstone_linux.Overlay";
const watched = new Set();
const games = new Set();
const overlays = new Set();
const unmanagedOverlays = new Set();
const unmanagedInputState = new Map();
const initializedGames = new Set();
const lastGameOutputs = new Map();
let synchronizing = false;
let resyncPending = false;

function isRelevantWindow(window) {
    const resClass = String(window.resourceClass || "");
    return /steam_app|hearthstone|battle\.net|hdt|wine/i.test(resClass);
}

function isManagedWindow(window) {
    return window.managed !== false;
}

function identify(window) {
    const caption = String(window.caption || "");
    const relevant = isRelevantWindow(window);
    const managed = isManagedWindow(window);
    const frame = window.frameGeometry;

    const isGame = managed && relevant && caption === "Hearthstone";
    const isManagedOverlay = managed && relevant && caption === "HearthstoneOverlay";
    const isUnmanagedOverlay =
        !managed && relevant && Boolean(frame && frame.width >= 300 && frame.height >= 200);
    const isBatch = managed && relevant && /launch-battlenet-and-hdt\.bat/i.test(caption);

    if (isGame) {
        games.add(window);
    } else {
        games.delete(window);
        initializedGames.delete(window);
        lastGameOutputs.delete(window);
    }

    if (isManagedOverlay) {
        overlays.add(window);
        window.noBorder = true;
        window.skipTaskbar = true;
        window.skipSwitcher = true;
    } else if (overlays.has(window)) {
        overlays.delete(window);
        window.noBorder = false;
        window.skipTaskbar = false;
        window.skipSwitcher = false;
    }

    if (isUnmanagedOverlay) {
        unmanagedOverlays.add(window);
    } else if (unmanagedOverlays.has(window)) {
        unmanagedOverlays.delete(window);
        const hadDisabledInput = unmanagedInputState.get(window) === false;
        unmanagedInputState.delete(window);
        if (window.opacity !== 1) window.opacity = 1;
        if (hadDisabledInput) syncUnmanagedOverlayInput(window, true);
    }

    if (isBatch) {
        window.skipTaskbar = true;
        window.skipSwitcher = true;
    }
}

function resolvePrimaryScreen() {
    if (!workspace.screens || workspace.screens.length === 0) return null;
    if (PRIMARY_DISPLAY) {
        const matched = workspace.screens.find((s) => s.name === PRIMARY_DISPLAY);
        if (matched) return matched;
    }
    return workspace.screens[0];
}

function isSameOutput(a, b) {
    if (!a || !b) return false;
    if (a === b) return true;
    return Boolean(a.name && b.name && a.name === b.name);
}

function usableAreaForOutput(output, window) {
    if (
        typeof workspace.clientArea === "function" &&
        typeof KWin !== "undefined" &&
        KWin.MaximizeArea !== undefined
    ) {
        let area = null;
        if (output && (!window || !isSameOutput(window.output, output))) {
            if (workspace.currentDesktop !== undefined && workspace.currentDesktop !== null) {
                area = workspace.clientArea(KWin.MaximizeArea, output, workspace.currentDesktop);
            }
        } else if (window) {
            area = workspace.clientArea(KWin.MaximizeArea, window);
        }
        if (area && area.width > 0 && area.height > 0) return area;
    }
    if (output && output.geometry) return output.geometry;
    if (window && window.output && window.output.geometry) return window.output.geometry;
    return null;
}

function applyFrameGeometry(window, target) {
    const frame = window.frameGeometry;
    if (
        frame &&
        Math.abs(frame.x - target.x) <= 1 &&
        Math.abs(frame.y - target.y) <= 1 &&
        Math.abs(frame.width - target.width) <= 1 &&
        Math.abs(frame.height - target.height) <= 1
    ) {
        return false;
    }
    window.frameGeometry = {
        x: target.x,
        y: target.y,
        width: target.width,
        height: target.height,
    };
    return true;
}

function framesOverlap(a, b) {
    if (!a || !b || a.width <= 0 || a.height <= 0 || b.width <= 0 || b.height <= 0) {
        return false;
    }
    return (
        a.x < b.x + b.width && a.x + a.width > b.x && a.y < b.y + b.height && a.y + a.height > b.y
    );
}

function isOnCurrentDesktop(window) {
    if (window.onAllDesktops) return true;
    if (!Array.isArray(window.desktops) || !workspace.currentDesktop) return true;
    return window.desktops.includes(workspace.currentDesktop);
}

function isGameCovered(game) {
    if (!game || game.minimized || !isOnCurrentDesktop(game)) return true;

    const stack = workspace.stackingOrder;
    if (Array.isArray(stack) && stack.length > 0) {
        const gameIndex = stack.indexOf(game);
        if (gameIndex !== -1) {
            const gameFrame = game.frameGeometry;
            for (let i = gameIndex + 1; i < stack.length; i++) {
                const other = stack[i];
                if (!other || other === game || !isManagedWindow(other)) continue;
                if (other.minimized || other.desktopWindow || other.dock || other.skipTaskbar) {
                    continue;
                }
                if (games.has(other) || overlays.has(other)) continue;
                if (!isOnCurrentDesktop(other)) continue;
                if (game.output && other.output && !isSameOutput(game.output, other.output))
                    continue;
                if (framesOverlap(gameFrame, other.frameGeometry)) return true;
            }
            return false;
        }
    }

    const active = workspace.activeWindow;
    const activeIsStack = Boolean(active && (games.has(active) || overlays.has(active)));
    const activeOnOtherScreen = Boolean(
        active &&
        !activeIsStack &&
        game.output &&
        active.output &&
        !isSameOutput(game.output, active.output),
    );
    return Boolean(active && !activeIsStack && !activeOnOtherScreen && !active.desktopWindow);
}

function placeAndClampGame(game) {
    const primary = PRIMARY_DISPLAY ? resolvePrimaryScreen() : null;
    const currentOutput = game.output || null;
    const previousOutput = lastGameOutputs.get(game) || null;
    const targetOutput = primary || currentOutput;

    if (primary && currentOutput && !isSameOutput(currentOutput, primary)) {
        const area = usableAreaForOutput(primary, game);
        if (!area) return;

        if (START_MAXIMIZED) {
            if (game.fullScreen) {
                game.fullScreen = false;
            }
            initializedGames.add(game);
            lastGameOutputs.set(game, primary);
            applyFrameGeometry(game, area);
            return;
        }

        const frame = game.frameGeometry;
        lastGameOutputs.set(game, primary);
        applyFrameGeometry(game, {
            x: area.x,
            y: area.y,
            width: Math.min(frame.width, area.width),
            height: Math.min(frame.height, area.height),
        });
        return;
    }

    const movedToDifferentOutput = Boolean(
        previousOutput && currentOutput && !isSameOutput(previousOutput, currentOutput),
    );

    if (
        !initializedGames.has(game) ||
        (START_MAXIMIZED && movedToDifferentOutput && !game.fullScreen)
    ) {
        if (START_MAXIMIZED) {
            if (!initializedGames.has(game) && game.fullScreen) {
                game.fullScreen = false;
            }
            // Fit directly to the usable work area rather than calling setMaximize,
            // because Unity 6 rejects _NET_WM_STATE_MAXIMIZED and snaps back to its old size.
            const area = usableAreaForOutput(targetOutput, game);
            if (area) {
                initializedGames.add(game);
                if (targetOutput) lastGameOutputs.set(game, targetOutput);
                applyFrameGeometry(game, area);
            }
            return;
        }

        if (targetOutput) {
            initializedGames.add(game);
            lastGameOutputs.set(game, targetOutput);
        }
    }

    if (currentOutput) {
        lastGameOutputs.set(game, currentOutput);
    }

    if (game.fullScreen) return;

    const area = usableAreaForOutput(targetOutput, game);
    if (!area) return;

    const frame = game.frameGeometry;
    const width = Math.min(frame.width, area.width);
    const height = Math.min(frame.height, area.height);
    const x = Math.max(area.x, Math.min(frame.x, area.x + area.width - width));
    const y = Math.max(area.y, Math.min(frame.y, area.y + area.height - height));
    applyFrameGeometry(game, { x, y, width, height });
}

function syncUnmanagedOverlayInput(overlay, enabled) {
    if (typeof callDBus !== "function") return;
    const pid = overlay.pid ? String(overlay.pid) : "";
    callDBus(
        OVERLAY_DBUS_SERVICE,
        OVERLAY_DBUS_PATH,
        OVERLAY_DBUS_INTERFACE,
        "SetInputEnabled",
        Boolean(enabled),
        pid,
    );
}

function synchronizeOnce() {
    const active = workspace.activeWindow;
    const visibleGames = Array.from(games).filter((w) => !w.minimized);

    for (const game of visibleGames) {
        placeAndClampGame(game);
    }

    for (const overlay of overlays) {
        let targetGame = null;
        if (
            overlay.transientFor &&
            games.has(overlay.transientFor) &&
            !overlay.transientFor.minimized
        ) {
            targetGame = overlay.transientFor;
        } else if (visibleGames.length > 0) {
            targetGame = visibleGames[0];
        }

        const covered = !targetGame || isGameCovered(targetGame);
        const show = Boolean(targetGame) && !covered;
        const activeIsStack = Boolean(active && (games.has(active) || overlays.has(active)));
        const activeOnOtherScreen = Boolean(
            targetGame &&
            active &&
            !activeIsStack &&
            targetGame.output &&
            active.output &&
            !isSameOutput(targetGame.output, active.output),
        );
        const above = show && (activeIsStack || activeOnOtherScreen);

        if (!show) {
            if (overlay.keepAbove) overlay.keepAbove = false;
            if (!overlay.minimized) overlay.minimized = true;
            continue;
        }

        if (overlay.minimized) overlay.minimized = false;
        if (overlay.keepAbove !== above) overlay.keepAbove = above;

        const client = targetGame.clientGeometry;
        const frame = overlay.frameGeometry;
        if (Math.abs(frame.x - client.x) > 1 || Math.abs(frame.y - client.y) > 1) {
            overlay.frameGeometry = {
                x: client.x,
                y: client.y,
                width: frame.width,
                height: frame.height,
            };
        }
    }

    for (const overlay of unmanagedOverlays) {
        let targetGame = null;
        const overlayFrame = overlay.frameGeometry;
        for (const game of visibleGames) {
            if (framesOverlap(overlayFrame, game.frameGeometry)) {
                targetGame = game;
                break;
            }
        }
        if (!targetGame && visibleGames.length > 0) {
            targetGame = visibleGames[0];
        }

        const show = Boolean(targetGame) && !isGameCovered(targetGame);
        const targetOpacity = show ? 1 : 0;
        if (overlay.opacity !== targetOpacity) {
            overlay.opacity = targetOpacity;
        }
        if (unmanagedInputState.get(overlay) !== show) {
            unmanagedInputState.set(overlay, show);
            syncUnmanagedOverlayInput(overlay, show);
        }
    }
}

function synchronize() {
    if (synchronizing) {
        resyncPending = true;
        return;
    }
    synchronizing = true;
    try {
        for (let pass = 0; pass < 3; pass++) {
            resyncPending = false;
            synchronizeOnce();
            if (!resyncPending) break;
        }
    } finally {
        synchronizing = false;
        resyncPending = false;
    }
}

function watch(window) {
    if (watched.has(window)) return;
    watched.add(window);
    identify(window);
    const onIdentifyAndSync = () => {
        if (!watched.has(window)) return;
        identify(window);
        synchronize();
    };
    const onSync = () => {
        if (!watched.has(window)) return;
        synchronize();
    };
    if (window.captionChanged) window.captionChanged.connect(onIdentifyAndSync);
    if (window.minimizedChanged) window.minimizedChanged.connect(onSync);
    if (window.frameGeometryChanged) window.frameGeometryChanged.connect(onIdentifyAndSync);
    if (window.clientGeometryChanged) window.clientGeometryChanged.connect(onSync);
    if (window.outputChanged) window.outputChanged.connect(onSync);
    if (window.fullScreenChanged) window.fullScreenChanged.connect(onIdentifyAndSync);
    if (window.keepAboveChanged) window.keepAboveChanged.connect(onSync);
    if (window.windowClassChanged) window.windowClassChanged.connect(onIdentifyAndSync);
    if (window.transientChanged) window.transientChanged.connect(onSync);
    if (window.closed) {
        window.closed.connect(() => {
            if (!watched.has(window)) return;
            watched.delete(window);
            games.delete(window);
            overlays.delete(window);
            unmanagedOverlays.delete(window);
            unmanagedInputState.delete(window);
            initializedGames.delete(window);
            lastGameOutputs.delete(window);
            synchronize();
        });
    }
    synchronize();
}

workspace.windowList().forEach(watch);
workspace.windowAdded.connect(watch);
if (workspace.windowRemoved) workspace.windowRemoved.connect(synchronize);
workspace.windowActivated.connect(synchronize);
if (workspace.stackingOrderChanged) workspace.stackingOrderChanged.connect(synchronize);
if (workspace.currentDesktopChanged) workspace.currentDesktopChanged.connect(synchronize);
