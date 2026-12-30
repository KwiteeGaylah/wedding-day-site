# Wedding day site

A small, self-hosted website for a one-day wedding: live order of program, guest photo sharing, blessings, TV slideshow and a live camera from a phone. Python standard library + Docker, no build step.

The repository ships with **demo data** (Daniel & Grace, 12 June 2027). Change everything from the admin page, or edit `app/content.default.json`.

## Screenshots

| Program | Photos | Blessing | Admin |
|---|---|---|---|
| <img src="docs/screenshots/guest-program.jpg" width="200" alt="Order of program with the current item highlighted"> | <img src="docs/screenshots/guest-photos.jpg" width="200" alt="Photo sharing page"> | <img src="docs/screenshots/guest-blessing.jpg" width="200" alt="Send a blessing page"> | <img src="docs/screenshots/admin.jpg" width="200" alt="Admin: run the program with a big Next button"> |

**TV:** photos and blessings take turns on the big screen, with the current program item and a QR code to share photos.

<img src="docs/screenshots/tv-photo.jpg" width="49%" alt="TV slideshow showing a guest photo"> <img src="docs/screenshots/tv-blessing.jpg" width="49%" alt="TV slideshow showing a blessing">

The photos in the screenshots are generated demo images.

## What it does

Guests scan the QR code at the venue and get three simple pages:

- **Program:** the order of program, with a salmon "Happening now" banner that follows the ceremony live.
- **Photos:** take or choose photos; they go to the big screen and are saved for the couple.
- **Blessing:** send a written blessing.

For the couple and helpers (all need the admin password):

| Page | Use it on | What it does |
|---|---|---|
| `/admin` | any phone or laptop | Move "Now" through the program (Next / Back, or tap an item); hide, approve or delete photos and blessings; edit the program; export everything. |
| `/tv` | the laptop plugged into the TV | Full-screen slideshow of new photos and blessings, the current program item and the QR code. Switch what it shows with keys **1** (photos) and **2** (live camera), the on-screen bar (move the mouse), or the admin's **TV** tab. **F** = full screen. |
| `/camera` | the phone that films | Press **Go live**, then switch the TV to *Live camera*. If the camera isn't streaming, the TV keeps the slideshow and shows "Waiting for the live camera". |

The MC runs the program from the admin **Program** tab on a phone: big **Next ▶** button at the bottom (shows the next item), ◀ to go back, tap any item to jump, **Undo** after each change. The screen stays awake on that tab.

### Editing the program

Admin → **Settings** → *Order of program*: one item per line. Start a line with `#` to make a section title, e.g. `# Reception`. Section titles are skipped by Next / Back.

### Live camera notes

- Video goes directly from the phone to the TV laptop when they can reach each other (e.g. same Wi-Fi), with about half a second of delay.
- If they can't (phone on mobile data, TV on Starlink, guest Wi-Fi that isolates devices), it goes automatically through the relay on the server (coturn, container `kr-turn`, ports 3478 and 49160-49200/udp). Delay is about 1 second, and it uses about 2-3 Mbps upload on the phone and the same download on the TV's connection.
- It needs the `https://` address (browsers only allow the camera on secure pages).
- Keep the filming phone plugged in. "Send sound" is off by default to avoid echo through the PA.

## Exports

Admin → Settings (or the buttons on the Photos / Blessings tabs):

- **All photos (ZIP):** full-size photos named by number and guest name.
- **Excel:** a Blessings sheet and a Photos sheet.
- **Blessings CSV** and a full **database backup**.

From the command line: `scp -r root@<server>:/opt/wedding/data ./wedding-data`

## Deploy or update

From this folder in Git Bash:

```bash
SERVER=root@<server> DOMAIN=wedding.example.com ./deploy.sh         # upload, build, start; installs the nginx site the first time
SERVER=root@<server> DOMAIN=wedding.example.com ./deploy.sh https   # same, plus a Let's Encrypt certificate
```

The first run creates `/opt/wedding/.env` on the server with a random admin password:

```bash
ssh root@<server> grep PASSWORD /opt/wedding/.env
```

Re-running `deploy.sh` never touches the data (`/opt/wedding/data`) or `.env`, and doesn't change other sites on the server.

DNS: point your domain at the server. If it is behind Cloudflare, set SSL/TLS to **Full (strict)** after `./deploy.sh https`.

The live-camera relay (coturn) is set up by `deploy.sh` too: it adds `TURN_SECRET` and `TURN_HOST` to `/opt/wedding/.env` and opens ports 3478 (udp+tcp) and 49160-49200/udp in `ufw`. `TURN_HOST` must be the server's public IP: if `SERVER` uses a host name, run it as `TURN_HOST=203.0.113.10 SERVER=... ./deploy.sh`. If your cloud provider has its own firewall, open the same ports there.

### Your own photos and QR code

Replace the demo images in `app/static/img/`: `couple.jpg` and `couple.webp` (463 × 692), `og.jpg` (1200 × 630 link preview), `icon-180.png`. The TV shows `qr-photos.png`; make one for your domain:

```bash
pip install segno
python -c "import segno; segno.make('https://wedding.example.com/#photos').save('app/static/img/qr-photos.png', scale=10, border=2)"
```

## How it is built

- `app/server.py`: Python 3.12, standard library only. SQLite database plus a photos folder in `data/`.
- `app/static/`: `index.html` (guests), `admin.html`, `tv.html`, `camera.html`, self-hosted fonts and images.
- Photos are resized on the guest's phone (max 1600 px, about 300 KB) before upload, so sending is fast on busy Wi-Fi.
- `Dockerfile` and `docker-compose.yml` run one container on `127.0.0.1:18090`; the host nginx (`deploy/nginx-wedding.conf`) forwards the domain to it.

## Run locally

```bash
cd app
WEDDING_ADMIN_PASSWORD=test SECURE_COOKIE=0 python server.py   # http://localhost:8000
```

Server logs: `ssh root@<server> "cd /opt/wedding && docker compose logs -f --tail 100"`

## License

MIT, see [LICENSE](LICENSE). The fonts in `app/static/fonts/` (Lora, Great Vibes, Cormorant) are under the SIL Open Font License.
