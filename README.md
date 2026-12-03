<p align="center">
  <picture>
    <source media="(prefers-reduced-motion: reduce)" srcset="assets/logo.png">
    <img src="assets/logo-animated.webp" alt="Drawbridge" width="800">
  </picture>
</p>

# Drawbridge

Google is taking a while to add AirDrop support to my Android phone, so I built it myself.

Right-click a photo, a file, or even a whole folder on my Mac and it's on my phone in a few seconds. Send something from the phone and it lands on the Mac. No cable, no emailing myself, no cloud.

## What I wanted

- One click to send
- Local Wi-Fi only
- Optional encryption

## What it is

All it is, is a few Python scripts plus the [LocalSend](https://localsend.org) app on my phone. Nothing to install on the Mac, it runs on the Python macOS already has. I don't have to launch anything either, the receiver runs in the background all the time and starts again after a reboot.

- **Mac to phone:** select files or folders in Finder, right-click, Send to Phone. You get a notification when it starts, when it lands, and if something went wrong.
- **Phone to Mac:** send from LocalSend and it shows up in `~/Drawbridge`, with one notification per batch saying who sent it.
- **Offline:** it all goes over your Wi-Fi, or the phone's hotspot with no internet at all.

<p align="center">
  <img src="assets/send-to-phone.png" alt="Send to Phone in the Finder right-click menu" width="560">
</p>

It's a pretty small problem, but it might be the most useful thing I've vibe coded (with Opus 5.5). Sending lab PDFs, Word docs, Excel sheets or screenshots to my phone instantly is insanely convenient.

## How it works

Drawbridge talks the same open protocol as the LocalSend app and hooks it into macOS: a Quick Action in the right-click menu for sending, and a launchd service for receiving. A bunch of files or a folder goes over as one batch, so the phone only asks once. It remembers the last phone it found, so the next send skips the network search. Files are saved to a temp file and only renamed once they're complete, so a dropped connection doesn't leave a broken half file behind. Encryption is optional and works end to end.

## Setup

Phone, once:

1. Install LocalSend, open it, enable Quick Save.
2. Android settings: set LocalSend's battery usage to Unrestricted.

Mac, once:

1. Clone or download this repo.
2. Double-click `Install Right-Click Menu.command` (first run: right-click, Open, Open).
3. Double-click `Install Always-On Receiver.command`.

## Use

- Mac to phone: select files or folders, right-click, Quick Actions, Send to Phone. LocalSend must be open or backgrounded on the phone. Allow the one-time macOS folder permission prompt. Hidden files such as `.DS_Store` are left out of folders.
- Phone to Mac: in LocalSend, Send, pick files, choose your Mac. It shows up under the Mac's own name (System Settings, General, Sharing). Files arrive in `~/Drawbridge`.
- Scripts: `python3 drawbridge/send_to_phone.py video.mp4 notes.pdf ~/Pictures/Trip`
- Which phone will it use? `python3 drawbridge/send_to_phone.py --find` looks and tells you, without sending anything.

## If something fails

| Symptom | Fix |
|---|---|
| Send does nothing | Read `~/Library/Logs/Drawbridge/send.log`. Usually LocalSend is closed on the phone, or it is open but Android has put it to sleep |
| Nothing arrives on the Mac | `launchctl list \| grep drawbridge` should show 0. Log: `~/Library/Logs/Drawbridge/receiver.log` |
| Receiver log says port 53317 is already in use | Something else on this Mac is already receiving, usually the LocalSend desktop app or a second copy of the receiver. Quit one of them, or set a different `mac.port` in the config |
| The phone shows the Mac as "MacBook" | An older config set that name. Clear `mac.alias` in `~/Library/Application Support/drawbridge/config.json` to use the Mac's own name, then run `Install Always-On Receiver.command` again |
| Phone never found | Open LocalSend on the phone and leave it on screen, then send again. Drawbridge asks over multicast and then scans the network, but the phone only answers while its LocalSend server is actually running. If your network blocks both, put the phone's IP in `phone.host` in `~/Library/Application Support/drawbridge/config.json` |

## Uninstall

Double-click `Uninstall Right-Click Menu.command` and `Uninstall Always-On Receiver.command`. To remove every trace, also delete `~/Library/Application Support/drawbridge` and `~/Library/Logs/Drawbridge`. Received files in `~/Drawbridge` are left alone.

## Security

TLS keys are generated locally and never committed. HTTP mode is cleartext on your LAN, so use encryption on both ends if that matters. The receiver accepts files from any LocalSend sender on your network, so do not run it on networks you do not trust.

## Changelog

**2026-12-02**
- New logo: "draw" over "bridge", and the dot on the i sends a ripple through the letters, like the AirDrop and Wi-Fi symbols.
- Folders: right-click a folder and everything inside gets sent. Hidden files like `.DS_Store` are skipped.
- Faster sends: it remembers the last phone, so it doesn't search the network every time. It also stopped picking up the Mac's own receiver by mistake.
- One notification per batch instead of one per file, and it says who sent it.
- The Mac shows up on the phone under its own name instead of "MacBook".
- `--find` shows which phone it would send to without sending anything.
- Clear error when port 53317 is already taken, plus an uninstaller for the right-click menu.

**2026-09-06**
- Fixed phone discovery, which never actually worked. It now asks the network for the phone and scans for it if that fails, so it shows up in about four seconds.
- Logs moved to `~/Library/Logs/Drawbridge`, because macOS was deleting them from `/tmp`.

**2026-08-31**
- First release: right-click Send to Phone, always-on receiver, optional encryption.

## License

MIT. Independent project, not affiliated with LocalSend or Apple. AirDrop is a trademark of Apple Inc.
