# The Primary Window is found by its configured title and pulled back out of the tray

The automator only ever knew a hard-coded window title, `Telegram`, and only looked at the windows Windows shows on screen. Two ordinary situations broke it. A community fork whose window carries another name was never found, so the setup sequence never finished. And Telegram's own "minimize to tray" hides the window instead of minimizing it: the process is still running, so the automator skipped the launch, while every click missed because the window was not on screen.

We decided three things:

1. **The title is a setting.** `PRIMARY_WINDOW_TITLE` names the first Telegram window, defaulting to `Telegram`. The match is exact, deliberately: the window search also returns any window that merely mentions the title, and taking one of those would click into a stranger's window.
2. **A hidden window is brought back.** A minimized window is restored the ordinary way. A window hidden by the tray is found in the Windows window list (which, unlike the normal search, includes hidden windows), skipping tool windows and owned windows so a helper window is never mistaken for the app. It is put back on screen by the one shared raise helper (`window_raise.raise_window`), without moving or resizing it; whether that helper also asks for the front is the raise-mode setting's business, not this path's. This runs on launch, in every monitor cycle while the process is running, and before a click retry.
3. **The fixed working size follows every return.** The first window is put at 800x600 (100%-scale pixels, times the Scale Factor) after each launch and after each bring-back, because the Click Targets are measured against exactly that size. The size stays a constant, not a setting. A window already on screen is left alone, so the automator never fights a user who resized it between cycles.

## Considered Options

- **Read the title from the Telegram program's file name** — rejected: the window title belongs to the app's UI, not to the file name, and forks rename both independently.
- **Substring title matching** — rejected: a live check found an unrelated editor window whose title merely mentioned the app's name. A wrong click is worse than no click.
- **Ask the tray icon to open the window (a simulated click on the notification area)** — rejected: the tray's layout and the icon's position change with every Windows build and with what else is running; the window list is a stable Windows question.
- **Kill and relaunch Telegram whenever its window is missing** — rejected as the first response: it costs a cooldown and reopens the Target Window for nothing when a window is only hidden.
- **Make the working size a setting** — rejected: the Click Targets are measured against it, so a second size setting is a way to break targeting while looking configurable.

## Consequences

- A fork with any window title works by naming that title; nothing else changes.
- The process check and the window check are now separate questions: a running process with no on-screen window is not treated as healthy.
- A window that is truly gone (not hidden, not minimized) keeps the old path: Click Retry, then Recovery.
- Each cycle gains one cheap window-list question while Telegram is running; the log stays quiet unless the window actually had to be brought back.
- The window never fights Windows for the foreground: a background program is not given one, and a mouse click needs no front. `SwitchToThisWindow` proved to be no escape hatch, so it is gone; a window that cannot be put on screen at all is one plain sentence and a failed step.
