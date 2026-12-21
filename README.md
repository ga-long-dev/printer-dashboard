# Printer Dashboard

A plain-English status page for the **Canon PIXMA iP8720** (it works with most network printers). The printer has no screen, only blinking lights, so this shows what it's doing instead:

- **Status at a glance:** Ready, Printing, or exactly what's wrong (out of paper, paper jam, cover open, ink out...) and how to fix it.
- **Ink levels** for all six tanks, with the cartridge number to buy.
- **Stuck print jobs:** spots jobs stuck in the Mac's print queue, with a one-click **Clear** or **Resume**.
- **Mac notifications** when a problem appears.
- **"Unused too long" reminder** after 10 days without printing, with a one-page color refresher so the nozzles don't dry out.
- **Finds the printer again** by itself if the router gives it a new network address.
- **Updates itself** once a day from this repository.

No Canon app, no login, nothing extra to install: it's a single Python file that uses only what comes with macOS.

![Dashboard screenshot](docs/screenshot.png)

## Install on a Mac

1. Download [`printer_dashboard.py`](printer_dashboard.py) (click the file, then the download button) and leave it in **Downloads**. While this repository is private, only its owner can download it, so AirDrop the file to anyone else for this one-time install.
2. Open **Terminal** (press ⌘-Space, type "Terminal") and run:

   ```bash
   python3 ~/Downloads/printer_dashboard.py --install
   ```

3. The dashboard opens at **http://localhost:8720**. From now on it runs in the background and starts when you log in. You can close Terminal and delete the downloaded file.

The first time, macOS may ask a few things:

- **Install command line developer tools?** Click Install. That's Apple's free package that includes Python.
- **python3 would like to find devices on your local network:** click **Allow**, or the dashboard can't see the printer. If you missed it: System Settings → Privacy & Security → Local Network → turn on python3.
- **Notifications** appear under "Script Editor". Allow them in System Settings → Notifications if you want alerts.

### Add a Dock icon

With the dashboard open in **Brave** or **Chrome**: menu → *Save and share* (or *Cast, save and share*) → **Install page as app**. In **Safari**: File → **Add to Dock**. Then drag the new app to the Dock.

## Updates

Each installed copy checks this repository once a day and updates itself, then restarts in a few seconds. There's also a **Check for updates** link at the bottom of the dashboard.

**If this repository is private,** Macs can't download from it without a key. Either make the repository public (Settings → General → Danger Zone → Change visibility), or give each Mac a read-only key:

1. On GitHub: your profile picture → **Settings → Developer settings → Personal access tokens → Fine-grained tokens → Generate new token**.
2. Repository access: **Only select repositories** → `printer-dashboard`. Permissions: **Contents → Read-only**. Pick an expiry date.
3. Copy the token, then on each Mac run the command below and paste it when asked:

   ```bash
   python3 ~/Library/Application\ Support/Printer\ Dashboard/printer_dashboard.py --set-update-token
   ```

## Handy commands

The installed copy lives in `~/Library/Application Support/Printer Dashboard/`.

| What | Command (add after `python3 <path to printer_dashboard.py>`) |
| --- | --- |
| Print the status in Terminal | `--check` |
| Update now | `--update` |
| Let phones on your Wi-Fi open the dashboard | `--install --lan` |
| Point it at a specific printer | `--printer 192.168.1.45` |
| Turn off autostart | `--uninstall` |

Settings are saved in `~/.printer_dashboard.json`. The background log is `~/Library/Logs/printer-dashboard.log`.

## Troubleshooting

- **"Printing…" while a job prints:** normal. The iP8720 doesn't answer status questions while it's receiving a job; the page catches up when it finishes.
- **"Can't reach the printer":** check it's on and connected to Wi-Fi. If it moved to a new network address, the dashboard finds it again within a few minutes. A DHCP reservation in your router keeps its address fixed.
- **"Not tracked" ink:** the printer stopped measuring that tank. This happens after a refilled or non-Canon tank is used, or after overriding an "ink has run out" error. A new genuine tank brings tracking back.
- **Something looks wrong:** open **Technical details** at the bottom of the page. It shows exactly what the printer reported.

## How it works

The dashboard asks the printer for its status with **IPP**, the standard network printing protocol (the same one AirPrint uses), so it needs no password. It finds the printer with Bonjour, reads the Mac's print queue with the built-in CUPS tools (`lpstat`, `cancel`, `cupsenable`, `lp`), and serves the page on `localhost:8720`. Everything runs on your own network; nothing is sent anywhere except the daily update check to GitHub.
