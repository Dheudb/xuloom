# Linux and Omarchy

**English** · [简体中文](linux_zh.md)

The Linux x64 build works with **X11** and has experimental support for **Omarchy with Hyprland**. On Hyprland, use one active display. AnyDive can’t control other Wayland desktops yet. Run it as your regular user. Don’t grant root or raw input device access.

## 1. Install the desktop tools

**On Omarchy**, check the [wlrctl AUR package](https://aur.archlinux.org/packages/wlrctl) before installing it. You may already have some of these tools.

```sh
sudo pacman -S --needed grim wtype xorg-xwayland
yay -S --needed wlrctl
```

**On X11**, install `xdotool` instead.

For the tray icon, your desktop needs a status notifier host. To save an API key, unlock Secret Service or KWallet.

## 2. Build AnyDive

Use Node.js 24. Run `npm ci` and `npm start` in the repository, or `npm run dist` to build locally. Use your actual binary path for shortcuts. Preview suppresses desktop input. Select Control to test execution.

## 3. Set up shortcuts on Omarchy

Hyprland can intercept Ctrl + Space and Esc. Run `omarchy menu keybindings --print` to check for conflicts, then copy the [AnyDive shortcuts and window rules](../packaging/omarchy/anydive.lua) into `~/.config/hypr/bindings.lua`. These rules use Omarchy’s Lua configuration and keep the bar floating.

| Shortcut | Terminal command | What it does |
| --- | --- | --- |
| Super + Alt + O | `anydive` | Open AnyDive or bring the bar back. |
| Super + Alt + Esc | `anydive --stop` | End the session and hide the bar. |

If AnyDive is outside your `PATH`, use the absolute path in both bindings. Try the stop shortcut before asking a model to control your desktop.

## 4. Check your setup

Close private windows and open a blank document. Try these commands in the AnyDive bar.

| Type in the bar | What to check |
| --- | --- |
| `label Hello` | A temporary label appears on the desktop. |
| `screenshot` | Paste the captured image into a local image editor. |
| `type Hello` | The word “Hello” appears in the document when focus returns. |
| `scroll down` | Point at a scrollable page and check that it moves. |

If you use display scaling, check that the pointer lands where you expect. **Stop if a click is off target.** On Linux, AnyDive can detect pointer movement during a task but can’t reliably detect when you start typing.

## If something doesn’t work

- **The bar or pointer is misplaced.** The bar uses XWayland for positioning. On Hyprland, AnyDive reads the display size and cursor position with `hyprctl` and moves the pointer with the Lua dispatcher. See [Omarchy bindings](https://github.com/basecamp/omarchy/blob/master/config/hypr/bindings.lua) and [Hyprland dispatchers](https://wiki.hypr.land/configuring/core/dispatchers/).
- **Typing, clicking or capture fails.** On Hyprland, `wtype` sends keystrokes, `wlrctl` handles clicks and scrolling, and `grim` captures screenshots. Screen recording uses Electron and may require desktop portal support.
- **An app won’t open.** Check its visible desktop entry name and ensure `gio launch` is available. Restart to refresh the local application catalog.
