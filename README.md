<p align="center">
  <img src="assets/logo.svg" alt="Drawbridge" width="720">
</p>

# Drawbridge

Right-click a file on your Mac. Send it to your Android phone. That's it.

## The problem

AirDrop does not work with most Android phones. A few new ones (recent Pixels and Samsungs) got it, everyone else is stuck emailing themselves files or plugging in a cable.

## The solution

Drawbridge puts AirDrop's convenience on any Android phone:

- **Send:** select files or folders in Finder, right-click, Send to Phone. Done. A notification says when it starts, when it lands, and what went wrong if it did not.
- **Receive:** files from the phone land in `~/Drawbridge` with one notification per batch, saying who sent them. A background service is always listening, even after reboots.
- **Nothing to install on the Mac.** No dependencies, no package managers. It runs on the Python that comes with macOS. The phone runs the free [LocalSend](https://localsend.org) app.
- **No cloud.** Everything moves over your Wi-Fi, or the phone's own hotspot with zero internet.

<p align="center">
  <img src="assets/send-to-phone.png" alt="Send to Phone in the Finder right-click menu" width="560">
</p>

## How it works

Drawbridge speaks the same open protocol as the LocalSend app, and wires it into macOS: a right-click menu item for sending and a background service for receiving. Selecting multiple files (or a folder) sends them as one batch with a single prompt on the phone. The last phone it found is remembered, so the next send starts right away instead of searching the network first. Files are written to a temp file and renamed only when complete, so a dropped connection never leaves you a half-written fake. Transfers can be encrypted end to end.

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

## License

MIT. Independent project, not affiliated with LocalSend or Apple. AirDrop is a trademark of Apple Inc.
