# Cartridge-Commander
Web-based management and automation for IBM TL2000 LTO tape libraries. Backup, restore, verify, schedule, and monitor via MQTT/Home Assistant integration.

## Running on Unraid (Docker > Add Container)

The container needs to shell out to `mtx`/`mt`/`sg_logs` on the host's SCSI
generic and tape devices, so it must be built as a real image rather than
run against a bare `python:3.11-slim` with dependencies installed at every
container start (slower restarts, and a hard failure if Docker Hub/apt
mirrors are unreachable when the container comes up).

### 1. Build the image on your Unraid box

SSH into Unraid, clone this repo somewhere under `/mnt/user` (e.g.
`/mnt/user/appdata/cartridge-commander-src`), then:

```bash
cd /mnt/user/appdata/cartridge-commander-src
docker build -t cartridge-commander:latest .
```

Re-run that `docker build` any time you pull new changes; Unraid's Docker
tab will pick up the local tag without needing a registry.

### 2. Add Container

In the Unraid GUI, **Docker > Add Container**, and fill in:

| Field | Value |
|---|---|
| Repository | `cartridge-commander:latest` |
| Network Type | Bridge |
| Port | Container `8080` → Host `8099` (or whatever's free) |

**Path mappings**

| Container Path | Host Path | Notes |
|---|---|---|
| `/var/lib/tl2000` | `/mnt/user/appdata/cartridge-commander` | index DB, schedules, backup records — must persist |
| `/mnt` (or narrower, e.g. `/mnt/user/backups`) | matching host path | wherever `BACKUP_ROOT`/`RESTORE_ROOT` point |

**Device mappings** — add one "Device" entry per device the app talks to.
Unraid uses the same path on both sides of the mapping, so each value is
entered once, and **the matching env var must be that identical bare path**:

| Device entry | Matching variable | Notes |
|---|---|---|
| `/dev/tape-changer` | `TL_CHANGER` | the changer (see [Stable device paths](#stable-device-paths-recommended)) |
| `/dev/nst0` | `TL_TAPE` | the tape drive, non-rewinding |
| `/dev/tape-drive-sg` | `SG_DEVICE` | drive's generic device, only if using health polling |

> **Enter device variables as a bare path — no colons.** Docker's underlying
> flag uses `host:container` syntax (`--device=/dev/sg10:/dev/sg10`), and a
> colon that ends up in the *variable* (`TL_CHANGER=:/dev/sg10`) makes it a
> relative path that cannot resolve. `mtx` then just exits non-zero and the UI
> reports **0 tapes with the drive offline** — which looks like a hardware
> fault but is a typo. The app validates these paths at startup
> and logs an explicit `CONFIG ERROR` instead of failing silently.

Passing explicit `--device` entries is enough for the container (running
as root by default) to read/write those nodes — **you do not need
`--privileged=true`**. Privileged mode hands the container every device
and capability on the host, which is unnecessary blast radius once the
specific devices are mapped, and can mask the day your `/dev/sg*` numbering
shifts (a privileged container silently still has access; a non-privileged
one fails loudly, telling you the mapping is stale).

### Stable device paths (recommended)

`/dev/sgN` numbering is **not stable** — it's assigned in enumeration order
at boot, so it can shift any time another SCSI/USB storage device is added,
removed, or the library gets power-cycled after other devices have already
come up. If your changer suddenly starts reporting a "Request Sense:
Illegal Request" error, or the app reports 0 tapes despite the library being
inventoried fine by hand, this renumbering is almost always why:

```bash
# find which /dev/sgN is currently the changer (PDT type 8) vs. the drive (type 1)
dmesg | grep -i "Attached scsi generic"
docker exec -it <container> sg_inq /dev/sgN   # confirm vendor/model per node
```

Rather than run those by hand every reboot, [`scripts/identify-devices.sh`](scripts/identify-devices.sh)
does the whole sweep for you and prints paste-ready values. Add it to the
Unraid **User Scripts** plugin as a new script and hit "Run Script" — it's
read-only (it reads SCSI identity out of sysfs and never moves the picker arm)
so it's safe to run any time, even mid-backup.

It reads each device's SCSI Peripheral Device Type from
`/sys/class/scsi_generic/*/device/type` — `8` is the changer, `1` is the drive
— so it needs no extra packages and has no command output to misparse. It
pairs the drive with its `/dev/nstN` node, reports whether the udev symlinks
below are active, and prints the exact values to set in
**Docker > CartridgeCommander > Edit**, one per line with no `host:container`
syntax to paste by mistake.

To stop chasing this every time, pin the devices by vendor/model instead of
by number using the udev rule in [`udev-rules/99-tl2000.rules`](udev-rules/99-tl2000.rules)
(edit the `model` match if your drive generation differs from the IBM
ULT3580-HH6 it ships with). On Unraid, `/etc/udev/rules.d` doesn't survive a
reboot — the OS is rebuilt from the flash drive each boot — so the rule has
to live under `/boot/config` and get installed by the `go` script:

```bash
mkdir -p /boot/config/udev-rules
cp udev-rules/99-tl2000.rules /boot/config/udev-rules/
```

Append to `/boot/config/go`:

```bash
mkdir -p /etc/udev/rules.d
cp /boot/config/udev-rules/*.rules /etc/udev/rules.d/
udevadm control --reload-rules
udevadm trigger
```

Run those three lines by hand once (or reboot) to pick up the rule
immediately. `/dev/tape-changer` and `/dev/tape-drive-sg` will now always
point at the right hardware, and Docker resolves `--device` symlinks at
container start — so after the next reboot, just restarting the container
picks up whatever `sgN` udev assigned this time, with no template edits.
Point `TL_CHANGER`/`SG_DEVICE` (and the matching `--device` flags) at these
symlinks instead of raw `/dev/sgN` paths.

**Variables** (env vars) — only set what differs from the defaults:

| Variable | Purpose |
|---|---|
| `TL_CHANGER` | changer `/dev/sgN` path (default `/dev/sg12`) |
| `TL_TAPE` | tape drive `/dev/nstN` path (default `/dev/nst0`) |
| `SG_DEVICE` | drive's `/dev/sgN` for `sg_logs` health data (optional) |
| `TL_WEBUI_PASSWORD` | sets a password on the web UI / API |
| `BACKUP_ROOT` | root directory backups are allowed to read from |
| `RESTORE_ROOT` | root directory restores are written to |
| `MQTT_HOST`, `MQTT_PORT`, `MQTT_USER`, `MQTT_PASS` | MQTT broker for Home Assistant discovery |
| `HA_URL`, `HA_TOKEN` | Home Assistant notifications (long-lived token) |
| `TL_POLL_SECONDS` | how often the UI polls changer/drive status |
| `ICON_PATH` | favicon/page icon served at `/icon.png` (default `/var/lib/tl2000/icon.png`) |
| `ALLOW_TAPE_SPANNING` | let a backup larger than its tape's free space continue on further tapes (default `true`; also switchable on the Retention page) |
| `STARTUP_QUICK_SCAN` | run a quick barcode scan on container start so present tapes don't show as archived (default `true`) |
| `LOG_LEVEL` | container log (`docker logs`) verbosity: `INFO` (default) or `DEBUG` to also print every status poll command and its output, read-only API requests, per-file archive lines and thread names |
| `LOG_HTTP_REQUESTS` | `quiet` (default) skips the UI's `/api/status` polling, `/healthz`, static files and icons; `all` logs every request; reads slower than 5 s are logged either way |
| `LOG_PROGRESS_SECONDS` | while a job or startup step is running, how often the container log reports its progress and the app's memory, CPU and disk use (default `60`, `0` = off) |

See the top of `app.py` for the full list of tunables (GFS retention,
verify sampling, pre/post-backup hooks, etc.) — every one is an
environment variable with a sane default.

The GFS retention keep counts (`GFS_DAILY_KEEP`, `GFS_WEEKLY_KEEP`,
`GFS_MONTHLY_KEEP`) seed the defaults, but they can also be edited and saved
from the **Retention** page in the UI; the saved values
are persisted and take precedence over the env vars.

Archived tapes (pulled from the library, by hand or as found by an inventory)
stay in GFS retention: their backups keep counting as restore points while
they are away, and the **Retention** page lists them as recyclable ("Not in
library") once retention lets them go. Put one back and run a scan (the
startup quick scan does this) and it is used exactly as if it had never left:
overwritten from the start if it is past retention, kept and appended to (or
skipped as full) if not; the inventory log says which. Backup history keeps
its newest 500 records in full and, beyond that, every backup still on a
tape, so a tape archived for years is not forgotten. Tapes whose history was
already trimmed before this was fixed can be made reusable with **Reset
catalog** on the Tape catalog page.

`TAPE_FULL_RESERVE_PCT` (default `5`, range 5–50) sets when a tape counts as
full: once its free space is at or below that percentage of its capacity,
backups stop selecting it and the **Tape catalog** flags it as ready to
archive, with a suggested label to write on the cartridge (e.g.
`Photo & Appdata 2026-09-01 – 2026-10-20`). Set it higher to retire tapes
whose leftover space is too small for your usual backup, e.g. `20` to treat a
2.5 TB tape with 0.5 TB left as full. It can also be changed next to the tape
selection strategy on the **Retention** page; the saved value takes precedence.

When a tape in the library becomes full (after a backup, an inventory, or a
higher threshold), a **Tape full** notification names the tape and its slot so
you know to swap it out. It is on by default; turn it off, or edit its message,
under **Settings → Notifications / Message templates**. Each fill is announced
once: a tape is announced again only after it has been erased or recycled and
filled anew. Tapes that were already full when this alert was added are not
announced.

### How backups are laid out on tape

Each backup is one tape file (a tar stream closed by a filemark), and new
backups are **appended** after whatever is already on the tape. A tape marked
*available*, one GFS retention says is *recyclable*, a blank tape, or any tape
when `ERASE_BEFORE_BACKUP=true` is instead written from the start, and the
catalog marks the backups that were on it as overwritten.

**Backups can span tapes.** When a backup is bigger than the free space on
its tape, it continues on another one: `mbuffer` writes straight to the drive
and, when the drive reports end of tape, the app returns that tape to its slot,
loads the next one (picked the same way as the first) and the stream carries
on. Nothing is split up front, and files can be cut across tapes; the tapes
are linked in the catalog as parts 1, 2, 3… of the same backup. Linked tapes
show a link icon in the tape catalog, the tape drawer lists every backup on a
tape together with the other tapes each one continues on, and the Activity
records show the whole chain.

Restore and verify read a spanned backup from its first tape onwards,
loading each tape in turn, whichever of its tapes you opened. Every tape of
the chain has to be in the library. Retention keeps or recycles a spanned
backup's tapes together, and erasing any one of them marks the backup as no
longer restorable.

Spanning is on by default. It can be turned off on the **Retention** page
(or with `ALLOW_TAPE_SPANNING=false`), and it needs `mbuffer`, which is in the
image. With spanning off, a backup that no single tape can hold is refused
before anything is written.

On first start after upgrading from a version that always wrote from the
start of the tape, the catalog is corrected once: older backup records on a
tape that a later backup overwrote are marked *overwritten*, since only the
newest one is still on the tape.

### Container logs

`docker logs` (Unraid: the container's **Logs** button) shows what the app
is actually doing: a startup summary of the configuration, every changer/drive
command it runs (`$ mtx -f /dev/sg12 load 3 0 -- ok in 41.2s`) and any that
fail with their exit code and error, the tar/mbuffer/dd pipeline for each
backup, restore, verify and index read, every job's progress messages, UI
button presses and MQTT commands with their result, and full tracebacks for
unexpected errors. The UI's own 5-second status polling and the healthcheck
are left out so they don't drown everything else; see `LOG_LEVEL` and
`LOG_HTTP_REQUESTS` above to change that.

While a job runs, a `[progress]` line reports every minute (every 5 minutes
once it has run for 10 and is still moving) what it is doing. If it has stopped
moving, the line says for how long and which code or command it is waiting on.
A `Resources` line next to it shows the app's memory, CPU and disk use and the
server's load and available memory:

```
[progress] Inventory running for 3m 0s: scanning, 0/22 slots -- "Moving picker arm…" | no progress for 2m 0s, in: state.py:327 run_cmd < inventory_worker.py:252 inventory_worker
[progress] Waiting on command for 2m 58s: $ mtx -f /dev/sg12 inventory
[progress] Resources -- app: memory 48 MB, CPU 1%, disk read 0.0 B/s, write 2.1 KB/s | host: load 1.4, 20110 MB memory available
```

Slow page loads and library status queries, and app memory above 1 GB, are
logged as warnings.

### Health check

The image's `HEALTHCHECK` hits `GET /healthz`, which responds immediately
without touching the changer or drive — safe to poll even mid-backup.

### Updating

Restarting the container alone never picks up new code — a container is
bound to the exact image snapshot it was created from, not just the image
tag, so rebuilding `cartridge-commander:latest` doesn't change what an
already-running container is executing. [`scripts/update.sh`](scripts/update.sh)
stops the container, re-downloads the repo, and rebuilds the image tag;
it deliberately does **not** recreate/start the container itself. After it
finishes, go to **Docker > `CartridgeCommander` > Edit > Apply** (no fields
need changing) — this makes Unraid recreate the container from its own
saved template against the freshly built image and start it. Recreating
via the template this way (rather than scripting a hardcoded `docker run`)
means there's no risk of the update script's flags drifting out of sync
with whatever you've actually configured in the GUI.

This is a good candidate for Unraid's User Scripts plugin: paste the
script in as a new script and trigger it manually (a "Run Script" click)
rather than on a schedule — auto-pulling and swapping in unreviewed
upstream changes to a container driving physical hardware, unattended,
is worth avoiding.

## Local testing

`docker-compose.yml` mirrors the layout above for testing on a dev box
before rolling it into Unraid's Add Container UI:

```bash
docker compose up --build
```
