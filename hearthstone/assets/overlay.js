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
let synchronizing = false;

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
    } else {
        unmanagedOverlays.delete(window);
        unmanagedInputState.delete(window);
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

function usableArea(window) {
    if (
        typeof workspace.clientArea === "function" &&
        typeof KWin !== "undefined" &&
        KWin.MaximizeArea !== undefined
    ) {
        const area = workspace.clientArea(KWin.MaximizeArea, window);
        if (area && area.width > 0 && area.height > 0) return area;
    }
    if (window.output && window.output.geometry) return window.output.geometry;
    return null;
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
                if (game.output && other.output && other.output !== game.output) continue;
                if (framesOverlap(gameFrame, other.frameGeometry)) return true;
            }
            return false;
        }
    }

    const active = workspace.activeWindow;
    const activeIsStack = Boolean(active && (games.has(active) || overlays.has(active)));
    const activeOnOtherScreen = Boolean(
        active && !activeIsStack && game.output && active.output && active.output !== game.output,
    );
    return Boolean(active && !activeIsStack && !activeOnOtherScreen && !active.desktopWindow);
}

function placeAndClampGame(game) {
    const primary = PRIMARY_DISPLAY ? resolvePrimaryScreen() : null;

    if (primary && game.output && game.output !== primary) {
        if (START_MAXIMIZED && game.fullScreen) {
            game.fullScreen = false;
        }
        game.frameGeometry = {
            x: primary.geometry.x,
            y: primary.geometry.y,
            width: Math.min(game.frameGeometry.width, primary.geometry.width),
            height: Math.min(game.frameGeometry.height, primary.geometry.height),
        };
        return;
    }

    if (!initializedGames.has(game)) {
        initializedGames.add(game);
        if (START_MAXIMIZED) {
            if (game.fullScreen) {
                game.fullScreen = false;
            }
            // Fit directly to the usable work area rather than calling setMaximize,
            // because Unity 6 rejects _NET_WM_STATE_MAXIMIZED and snaps back to its old size.
            const area = usableArea(game);
            if (area) {
                game.frameGeometry = {
                    x: area.x,
                    y: area.y,
                    width: area.width,
                    height: area.height,
                };
                return;
            }
        }
    }

    if (game.fullScreen) return;

    const area = usableArea(game);
    if (!area) return;

    const frame = game.frameGeometry;
    const width = Math.min(frame.width, area.width);
    const height = Math.min(frame.height, area.height);
    const x = Math.max(area.x, Math.min(frame.x, area.x + area.width - width));
    const y = Math.max(area.y, Math.min(frame.y, area.y + area.height - height));

    if (
        Math.abs(frame.x - x) > 1 ||
        Math.abs(frame.y - y) > 1 ||
        Math.abs(frame.width - width) > 1 ||
        Math.abs(frame.height - height) > 1
    ) {
        game.frameGeometry = { x, y, width, height };
    }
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

function synchronize() {
    if (synchronizing) return;
    synchronizing = true;
    try {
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
                active.output !== targetGame.output,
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
            for (const game of games) {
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
    } finally {
        synchronizing = false;
    }
}

function watch(window) {
    if (watched.has(window)) return;
    watched.add(window);
    identify(window);
    if (window.captionChanged)
        window.captionChanged.connect(() => {
            identify(window);
            synchronize();
        });
    if (window.minimizedChanged) window.minimizedChanged.connect(synchronize);
    if (window.frameGeometryChanged)
        window.frameGeometryChanged.connect(() => {
            identify(window);
            synchronize();
        });
    if (window.clientGeometryChanged) window.clientGeometryChanged.connect(synchronize);
    if (window.outputChanged) window.outputChanged.connect(synchronize);
    if (window.fullScreenChanged)
        window.fullScreenChanged.connect(() => {
            identify(window);
            synchronize();
        });
    if (window.keepAboveChanged) window.keepAboveChanged.connect(synchronize);
    if (window.windowClassChanged)
        window.windowClassChanged.connect(() => {
            identify(window);
            synchronize();
        });
    if (window.transientChanged) window.transientChanged.connect(synchronize);
    if (window.closed) {
        window.closed.connect(() => {
            watched.delete(window);
            games.delete(window);
            overlays.delete(window);
            unmanagedOverlays.delete(window);
            unmanagedInputState.delete(window);
            initializedGames.delete(window);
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
