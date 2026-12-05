# Drive Stream

A web page with user accounts that streams downloads straight to Google Drive
without storing them on the server, so files larger than the server's disk work.

| Source | How it's handled |
|---|---|
| Torrents (magnet or `.torrent`) | Streamed through TorrServer; every piece is checked against the torrent's SHA-1 hashes and re-fetched if bad |
| Direct links | Streamed over HTTP, resuming with Range requests if the connection drops |
| File hosters (~100 sites) | The link is resolved to a direct download, then streamed |
| Mega files and folders | Decrypted on the fly; the file's MAC is checked before the upload is finished |
| Google Drive links | Copied server-side by Google (no data passes through the server) |
| Any rclone remote | `remote:path` copied with rclone |
| Video sites (yt-dlp) | Downloaded to temporary disk, merged with ffmpeg, uploaded, then deleted |

Every upload is checked: the MD5 (or SHA-256) the destination reports is compared
with what was sent. A failed or cancelled upload leaves nothing behind.

## Destinations

By default files go to the server's Google Drive. Each user can also add their own
destinations under **Destinations** (only they can see and use them):

| Destination | Setup | Notes |
|---|---|---|
| Their own Google Drive | Sign in with Google | Needs the admin's Google OAuth client (Settings). Uses the `drive.file` permission: the app only sees what it created |
| GoFile | Nothing, or an account token | One download link per transfer; GoFile deletes files nobody downloads for a while |
| BuzzHeavier | Nothing, or an account ID | Anonymous uploads expire after a few days; needs the file size in advance |
| Pixeldrain | API key | |
| Mega | Email + password | Via rclone; no two-factor accounts |
| Telegram | A chat or channel the bot can post in | Needs the bot settings (Settings); files over 2 GB are posted as 2 GB parts `.001`, `.002`, … (join with `cat name.0* > name`) |
| Internet Archive | S3 keys from archive.org/account/s3.php | Public; each transfer becomes an item |

Google Drive links copied to another account and every file-host upload stream
through the server (still without touching the disk).

**Admin setup for "Sign in with Google":** create an OAuth client of type *Web
application*, add the redirect URI shown in Settings, enable the Drive API and
publish the consent screen, then paste the client ID and secret into Settings.

```
source → TorrServer / HTTP / Mega → verify → rclone rcat → Google Drive
                     app.py web page (127.0.0.1:8192, password)
```

## Requirements

- Linux server with Python 3.10+, `rclone`, `ffmpeg`
- [TorrServer](https://github.com/YouROK/TorrServer) for torrents
- An rclone remote for your Google Drive (`rclone config`)

## Install

```bash
git clone https://github.com/aashath0317/mirror-leech.git ~/drivestream
cd ~/drivestream
python3 -m venv venv
venv/bin/pip install -r requirements.txt

# TorrServer: put the binary for your platform at ~/torrserver/TorrServer
mkdir -p ~/torrserver/data && chmod +x ~/torrserver/TorrServer

# services (start at boot even when you're logged out)
mkdir -p ~/.config/systemd/user
cp deploy/*.service ~/.config/systemd/user/
sudo loginctl enable-linger "$USER"
systemctl --user daemon-reload
systemctl --user enable --now torrserver

venv/bin/python app.py set-password <username>   # creates your admin account
systemctl --user enable --now drivestream
```

Then set the Drive remote and default folder in `state/config.json`
(for example `{"remote": "gdrive:", "default_dest": "Torrents"}`)
and restart: `systemctl --user restart drivestream`.

If TorrServer's data folder isn't `~/torrserver/data`, set
`TORRSERVER_DB=/path/to/config.db` in the drivestream service.

## Users

Sign in as an admin and open **Users** to add accounts.

| Role | Can |
|---|---|
| Admin | Everything: manage users, see and cancel everyone's transfers, rclone sources, YouTube cookies |
| User | Add downloads and manage only their own transfers |

Give a user a **Drive folder** (for example `Users/sam`) to keep all their uploads
inside it; leave it empty for the whole Drive. Everyone can change their own
password. Resetting a password, disabling or deleting an account signs that user
out everywhere. **Remember me** keeps a browser signed in for 30 days (across
restarts); without it the session ends when the browser closes.

Locked out? On the server run `venv/bin/python app.py set-password <username>`
(it re-enables the account), then `systemctl --user restart drivestream`.

## Files

| Path | What it is |
|---|---|
| `engine.py` | Torrent metadata, verified streaming, rclone upload |
| `sources.py` | Direct links, hosters, yt-dlp, Google Drive, Mega, rclone |
| `resolvers/` | Hoster link resolvers |
| `app.py` | Web server, login, job queue (one transfer at a time) |
| `destinations.py` | Users' own destinations, Google sign-in, GoFile / BuzzHeavier / Pixeldrain uploads |
| `tg.py` | Telegram uploads (streamed, split at 2 GB) |
| `static/` | The page (HTML, CSS, JS) |
| `deploy/` | systemd user services |
| `nginx-drivestream.conf` | Optional public HTTPS under `/drive/` |
| `state/` | Created at runtime: config and accounts, sessions, jobs, logs, cookies (never commit) |

## Opening the page

The app only listens on `127.0.0.1:8192`.

**SSH tunnel (nothing public):** on your computer run
`ssh -L 8192:127.0.0.1:8192 <user>@<your-server-ip>`, then open http://127.0.0.1:8192

**Public HTTPS:** add the blocks in `nginx-drivestream.conf` to an existing HTTPS
site, run `sudo nginx -t && sudo systemctl reload nginx`, and open
`https://<your-domain>/drive/`.

## Everyday commands

```bash
venv/bin/python app.py set-password <username>  # create an admin / reset a password
systemctl --user restart drivestream            # apply it
systemctl --user status drivestream torrserver  # are they running?
journalctl --user -u drivestream -f             # live log
venv/bin/pip install -U yt-dlp                  # when a video site stops working
```

## Limits

- Google allows about 750 GB of uploads per account per day.
- A transfer that breaks restarts that file from the beginning (Retry button).
- Torrent pieces are fetched in order, so weak swarms are slow; nothing is seeded back.
- YouTube and some other sites block datacenter IPs unless you upload a cookies.txt on the page.
