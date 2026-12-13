# SentrySDR

Self-hosted radio monitoring. SentrySDR tunes RTL-SDR receivers, records each transmission as a separate call, and gives approved users a PWA for live listening, recordings, schedules, and aircraft and ship maps.

It supervises existing tools instead of reimplementing them: `rtl_fm`, `ffmpeg`, `readsb` and tar1090, `AIS-catcher`, `dsd-fme`, `acarsdec` and (for 978 MHz UAT) `dump978-fa`. It can also upload calls to Broadcastify Calls, RDIO Scanner and ClearCut, and share aircraft, ship and ACARS data with community services.

## How it fits together

- **One application, two roles.** `node.role` in the configuration file selects `master` or `slave`.
- **Master:** holds users, recordings and ACARS messages, serves the web UI, runs schedules, and uploads calls to Broadcastify Calls, RDIO Scanner and ClearCut. By default it listens on loopback only, so publish it through a tunnel or reverse proxy. Direct access by local IP is opt-in.
- **Slave:** opens no listening ports. It dials out to the master, takes its configuration from the master's UI, and sends everything back. If the link drops, it keeps recording its last assignment and uploads the calls when the link returns.
- **One target per SDR at a time,** unless it's [multi-channel](#multi-channel-sdrs), when several voice targets inside its span share it. A schedule takes over its source for its window. See [Schedules](#schedules).
- **Locks.** An administrator can tick **Lock this assignment** on the Sources page. Other users then can't change that SDR's assignment or schedules, its target, or its squelch profiles, and can't measure it. There's no password. Locks set with a password in an older version stay locked, and their passwords are deleted on upgrade.
- **Recordings stand alone.** Each keeps its own copy of the source and target names, so it stays searchable after that setup is deleted.

## Install

### Requirements

- **System:** Debian 12 or newer, or Raspberry Pi OS (Bookworm or newer), with systemd. Other Linux systems work, but you install the packages yourself (see the top of `scripts/install.sh`). Python 3.11 or newer.
- **Master:** any 64-bit machine that stays on. It holds the recordings, so give it disk space: about 0.25 MB per minute of recorded audio. It also needs Node.js and npm to build the web interface, which the script installs.
- **Slave:** a Raspberry Pi 3B or newer works for one or two SDRs. Each SDR uses one USB port, and see [USB connections](#usb-connections) and [USB buffer memory](#usb-buffer-memory).
- **SDRs:** RTL-SDR sticks (RTL2832U), each with a unique serial number. Sticks often ship with the same serial; give each its own with `rtl_eeprom -s <serial>`, one stick plugged in at a time.

### Master

```sh
git clone <this repository> SentrySDR && cd SentrySDR
sudo ./scripts/install.sh master --with-decoders   # leave out --with-decoders for voice calls only
```

The script installs packages, creates the `sentrysdr` user, copies the application to `/opt/sentrysdr`, installs the exact tested Python packages from `requirements.lock`, builds the web interface, and installs the systemd service. It doesn't start anything. `--with-decoders` also builds readsb, tar1090, AIS-catcher, dsd-fme, acarsdec and dump978-fa into `/opt/sentrysdr/.vendor`; without them, ADS-B, AIS, digital voice and ACARS targets show a fault.

1. **Find your SDRs:** `sudo -u sentrysdr /opt/sentrysdr/.venv/bin/python -m sentrysdr -c /etc/sentrysdr/sentrysdr.toml list-sdrs`. It prints a line to paste into the configuration.
2. **Configure:** edit `/etc/sentrysdr/sentrysdr.toml`. At least set `sdr.serials`, `server.public_url` (the address people will use), `server.timezone`, and `[proxy]` to match how you publish it (see [Publishing the master](#publishing-the-master)). The [example](config/master.example.toml) explains each setting.
3. **Create the first administrator:** `sudo -u sentrysdr /opt/sentrysdr/.venv/bin/python -m sentrysdr -c /etc/sentrysdr/sentrysdr.toml create-admin`. There are no default accounts or passwords. Running it again for the same email resets that password.
4. **Start it:** `sudo systemctl enable --now sentrysdr`, then check `systemctl status sentrysdr`.
5. **Publish it** with a tunnel or reverse proxy, then sign in.
6. **In the web interface:** add each SDR under **Admin > SDR sources** (and **Detect from the stick**), add targets, and assign them on the Sources page. Turn off **Let people request accounts** under **Admin > Settings** if you don't want sign-up requests.

The script also blacklists the kernel's DVB-T driver, which would otherwise claim the sticks, and raises the kernel's [USB buffer memory](#usb-buffer-memory) limit. Reboot once after installing, or unplug and replug the sticks.

### Slave

1. On the master, go to **Admin > Nodes**, enter a name, and select **Create token**. The token is shown once and lasts 24 hours.
2. On the slave: `sudo ./scripts/install.sh slave --with-decoders`, then `list-sdrs` as above.
3. Edit `/etc/sentrysdr/sentrysdr.toml`: `master.url` (any address that reaches the master; see the [example](config/slave.example.toml)), `master.enrollment_token`, and `sdr.serials`.
4. `sudo systemctl enable --now sentrysdr`. The slave swaps the token for its own key and appears as online under **Admin > Nodes**. You can then remove the token line.
5. On the master, add the slave's SDRs under **Admin > SDR sources**.

Run the same version on the master and every slave. To retire a slave, select **Revoke** under **Admin > Nodes**; it disconnects and needs a new token to come back.

Before you rely on it, read [USB connections](#usb-connections), and [Storing recordings on another drive](#storing-recordings-on-another-drive) if recordings won't stay on the system disk.

## Storing recordings on another drive

Set `recordings_dir` in the master's `[storage]` section. Slaves only hold calls until the master has them, so the drive belongs on the master.

The service runs as the `sentrysdr` user inside a sandbox, so a new location needs **both** of these, or the service won't start:

1. **File ownership.** Create the folder yourself and give it to the service user. Do this before the first start, and again if you create or copy anything there as root or your own account:

   ```sh
   sudo install -d -o sentrysdr -g sentrysdr -m 750 /media/external/SentrySDR
   sudo chown -R sentrysdr:sentrysdr /media/external/SentrySDR
   sudo -u sentrysdr mkdir -p /media/external/SentrySDR/recordings/.tmp && echo OK
   ```

2. **Sandbox access.** Run `sudo systemctl edit sentrysdr` and add the lines below. An override survives re-running `install.sh`, while edits to the unit file itself don't.

   ```ini
   [Unit]
   RequiresMountsFor=/media/external

   [Service]
   ReadWritePaths=/media/external/SentrySDR
   ```

The error tells you which one is missing:

| Error | Cause | Fix |
|---|---|---|
| `Permission denied` | The `sentrysdr` user doesn't own the folder or can't reach it | Step 1. If it still fails, `namei -l <path>` shows which parent folder blocks it |
| `Read-only file system` | The sandbox is blocking the path | Step 2 |

`create-admin` and other commands run from a shell are outside the sandbox, so they can work while the service still fails. A traceback from `create-admin` means it stopped before saving anything, so run it again after the fix.

- **Mount it first.** Check with `findmnt -T /media/external`. If it shows `/`, the drive isn't mounted, and files would go to the system disk. Mount it by UUID in `/etc/fstab` with `nofail`. With `RequiresMountsFor`, the master then won't start without the drive instead of quietly filling the system disk.
- **Use ext4 if you can.** exFAT and NTFS don't store Linux ownership, so `chown` won't work on them. Set the owner when mounting instead, with `uid=sentrysdr,gid=sentrysdr,umask=027`. Keep `data_dir` off those filesystems, because the database can be unreliable there.
- **Moving existing recordings.** Stop the service, copy them with `sudo rsync -a`, and update `recordings_dir`. Recordings are stored by relative path, so they keep working.
- **If the drive disconnects while running,** saving and playing recordings fail until it's back and the service is restarted, and calls recorded in that time may be lost.
- **Back up `data_dir` separately,** including `secret.key`. Recordings can't be found without the database.

## Publishing the master

| Method | Example | Inbound ports |
|---|---|---|
| Cloudflare Tunnel | [cloudflared.example.yml](deploy/cloudflared.example.yml) | None |
| Tailscale | `tailscale serve --bg 8642`, and add the `https://….ts.net` address to `extra_origins` | None on the public internet |
| Caddy | [Caddyfile.example](deploy/Caddyfile.example) | 80, 443 |
| nginx | [nginx.example.conf](deploy/nginx.example.conf) | 80, 443 |
| Cloudflare Tunnel, then nginx on another machine | [nginx-tunnel.example.conf](deploy/nginx-tunnel.example.conf) | 8642, from your network only |

**Set `[proxy]` to match your method.** Bans, rate limits and audit logs need the real client address. With this unset, every visitor appears to come from the proxy's address, and the rate limit on sign-ins is shared by everyone.

[nftables.example.conf](deploy/nftables.example.conf) is a default-deny firewall. Review it before loading it.

### Using a local IP address

A tunnel or proxy is the better choice, but you can also open the master directly at `http://<ip>:8642` from your own network:

```toml
[server]
bind_host = "0.0.0.0"
local_access = true
```

- **Who can connect:** only private, link-local, loopback and Tailscale addresses, plus anything in `trusted_proxies`. Other addresses get a 403. Everyone still has to sign in.
- **Which addresses work:** any private or Tailscale IP of the machine, with no further setup. To use a name such as `minipc.lan`, add `http://minipc.lan:8642` to `extra_origins`.
- **What you give up:** plain http isn't encrypted, so anyone on your network who can see the traffic can read passwords and session cookies. Don't use it on a shared network, and never forward the port from the internet. Browsers also won't install the PWA without HTTPS; the site itself still works.
- **Slaves:** a slave can use `http://<ip>:8642` as `master.url`. Its enrollment token and device key travel unencrypted too, unless the address is on Tailscale or another VPN.
- **`allow_public_bind`:** setting this turns off the address restriction, so leave it off.

This can run alongside a proxy. Requests through the proxy still get Secure cookies, and those through the local address don't.

## Users and permissions

Anyone can request an account at the sign-in page, unless **Let people request accounts** is off under **Admin > Settings**. A request does nothing until an administrator approves it under **Admin > Users**. From there an administrator can also change a user's role, see their sessions and history, reset their password or two-factor login, disable them, and ban their email or address. Disabling a user or resetting their password signs them out. **Admin > Bans** takes addresses and ranges too. Everyone can turn on two-factor login and change their password under **My account**.

| Permission | Listener | Operator | Admin |
|---|---|---|---|
| Listen live, play and download recordings, see maps and messages | Yes | Yes | Yes |
| Assign SDRs, make schedules, measure noise, save squelch profiles | | Yes | Yes |
| Add and edit targets | | Yes | Yes |
| Protect recordings, request ClearCut transcripts | | Yes | Yes |
| Lock assignments, delete recordings, manage SDRs, antennas, nodes, users and settings | | | Yes |
| Create, assign and schedule rtl_tcp targets | | | Yes |

Each permission except the admin-only ones can be allowed or denied per user, under **Admin > Users > Manage**. A protected recording is never deleted automatically, and has to be unprotected before an admin can delete it. **Admin > Audit log** records sign-ins, changes and refusals, with the user and address.

## Admin settings

| Section | Holds |
|---|---|
| Users, Bans, Audit log | Accounts and access, as above |
| SDR sources | Each SDR's name, description, antenna, gain, frequency correction and capabilities |
| Antennas | Antennas and their frequency ranges |
| Nodes | Slaves: create a one-time enrollment token, or revoke a slave |
| Settings | How long recordings, ACARS messages and emergencies, and audit logs are kept (0 keeps them forever); a size limit for recordings; sign-ups; the map tile server; a backup download |
| Tone-outs | The fire and EMS pages SentrySDR names: each one's A and B tones, with CSV import. See [Tone-outs](#tone-outs) |
| Uploads and feeds | The Broadcastify, ClearCut and RDIO server addresses; upload systems, each with its own ID and API key; the airframes.io station ID and address |
| Email | The mail server for alert emails, and the daily limit. See [Email alerts](#email-alerts) |
| Warnings | Every current health warning, including muted and hidden ones |

Upload API keys and the mail server password are never shown again once saved. Leave a key's box blank to keep it.

## Security model

- **Access:** signing up only requests an account. Every data route needs a signed-in, approved user, and a test fails if a new route forgets this.
- **Passwords:** Argon2id, at least 12 characters. Sign-in attempts are limited per account (8 in 15 minutes) and per address (30), and so are password checks when changing your email or two-factor settings, so a stolen session can't be used to guess the password. A wrong password costs the same time whether or not the account exists, and pending or banned status is only revealed to someone who knew the password. After 8 failures, even the right password is refused for up to 15 minutes, so someone guessing can lock an account out for that long.
- **Two-factor sign-in:** TOTP, optional per user. Each code works once. Turning it off needs the password and a current code.
- **Sessions:** random tokens stored only as hashes, which expire after 14 days without use. Changing a password signs out your other sessions; an admin disabling an account or resetting its password signs it out everywhere. Expired sessions are deleted hourly.
- **Least privilege:** what each role can do is in [Users and permissions](#users-and-permissions). Users who can't manage targets don't receive upload IDs or feed addresses, and only those who can assign SDRs see who assigned them.
- **Secrets at rest:** TOTP seeds, upload API keys and the mail server password are encrypted with `secret.key` in the data folder. Back up that file with the database, and keep both private.
- **Browser protections:** strict CSP, `HttpOnly`, `Secure` and `SameSite=Strict` cookies (not `Secure` over a plain-http local address), Host and Origin checks, and a custom header on every change, so other sites can't make requests as you. tar1090 is the one exception: it needs inline scripts, so it gets a looser CSP on its own path. Aircraft data it shows is cleaned of anything but plain characters first, because it can come from a slave.
- **Radio tools:** run as argv lists, never through a shell, with all values validated first, including those arriving from the network. Decoders open no ports, with one opt-in exception: the local data port below.
- **Slaves:** each enrolls with a one-time token that expires in 24 hours, then uses its own key, stored only as a hash on the master and revocable from **Admin > Nodes**. A slave can only report on its own SDRs. What it sends is checked: call details and times, and limits on aircraft and ship lists (3,000 each) and ACARS messages (600 a minute per SDR), so a compromised slave can't fill the master's memory or database. Recordings are limited to 256 MB and must be MP3.
- **Email:** alerts go only to an address its owner confirmed with a link sent to it, so nobody can sign up with someone else's address and have mail sent there. Confirmation and turn-off links carry a random or keyed token, checked in constant time, and are rate limited per address. Names in a subject can't add mail headers. Each user is limited to 3 confirmations an hour and the daily cap of alerts.
- **Outbound connections:** only the uploads, feeds and mail server you turn on. Aggregator addresses are fixed in the code, so a master can switch a slave's feeds on or off but can't point them anywhere else. The airframes.io feed sends only acarsdec's own message fields and your station ID.
- **Local data port:** the optional port for fr24feed and piaware is bound to 127.0.0.1 on the node with the SDR. readsb opens no other ports.
- **rtl_tcp:** has no password, so its address is set only in each machine's own configuration file, defaulting to loopback, and every interface or a public address needs `allow_public`. Only administrators can put an SDR on it. A slave never takes the address from the master.
- **SDRs:** only serials in `sdr.serials` are ever opened. Other dongles stay free for other software. Duplicate serials are refused; fix them with `rtl_eeprom -s`.
- **Service:** runs as the unprivileged `sentrysdr` user under a strict systemd sandbox: no capabilities, the system read-only, only its data and log folders writable, and USB as the only device. The application folder is owned by root, so the service can't change its own code. The configuration file is readable only by root and the service, and the database and keys only by the service. If you move `recordings_dir` or `log_dir`, see [Storing recordings on another drive](#storing-recordings-on-another-drive).
- **Dependencies:** Python packages are installed at the exact versions in `requirements.lock`, and the web interface's from `web/package-lock.json`, so an install never picks up an untested release. The decoders are built from their projects' current source.
- **Encryption on the air:** encrypted digital traffic isn't decoded. Check the rules on recording and sharing radio traffic where you operate.

## Decoder status

| Tool | Status |
|---|---|
| `rtl_fm` (NFM, FM, AM, WFM) | Run on a real RTL-SDR, including recording and live audio |
| `readsb`, tar1090 | Run on a real RTL-SDR with real aircraft |
| `AIS-catcher` | Run on a real RTL-SDR, and its output checked with a known message; no live ship received yet |
| `acarsdec` | Not yet run on a real stick: tested against a stand-in that follows acarsdec's documented options and JSON output |
| `rtl_tcp` | Run through SentrySDR on a real RTL-SDR: streams samples at the default rate, the connected-program status follows a client, and it stops cleanly. Not yet tried with GQRX itself |
| `dsd-fme` | DMR tested on air: a real simplex transmission recorded and played back clearly, with correct speed and call splitting, and live audio in step. P25, NXDN, D-STAR and YSF use the same pipeline but haven't been tested on air |

Squelch, calls and noise measurement have been tested on air with NFM on three tuners: R820T (NESDR Mini), R828D and FC0012. Wideband FM hasn't been tested on air yet. Noise readings and squelch numbers differ between them, so measure each stick.

## USB connections

> **Warning: avoid USB 3.0 hubs and stacked hubs.** Use the computer's own ports or a powered USB 2.0 hub, with one hub between the computer and the stick.

RTL-SDRs are USB 2.0 devices, and a bad connection can look like a radio problem. With three sticks behind a powered USB 3.0 hub and two further levels of hub, we saw:

- failed USB resets, and a stick dropping off the bus
- `rtl_fm` taking about 4 seconds to start instead of about 1, or failing with `Failed to set center freq`
- `rtl_fm` not responding when told to stop
- noise readings around 35 dB too high, which would suggest a squelch that misses real calls (this one lined up with the reset errors, but we couldn't reproduce it)

The same sticks ran with no USB errors when plugged straight into the computer. We didn't separate USB 3.0 from the stacked hubs as the cause, so avoid both. Short extension cables were fine.

To check for trouble, including on a slave:

```sh
journalctl -k | grep -i -E "cannot reset|not accepting address|descriptor read"
```

Any of those lines means the connection needs attention, so fix it before you measure noise or trust a squelch setting. `USB disconnect` on its own is normal when you unplug something.

Sticks opening at the same moment compete on the USB bus. In testing, with four sticks opening together on each of three different hubs, opens took up to 4.8 seconds instead of 1.2, with USB timeouts and hub port resets; one at a time, they never did. So each machine starts its SDRs 1.5 seconds apart. That covers starting the service, a slave reconnecting, and a stick being plugged back in. A machine with 8 SDRs takes about 12 seconds to have them all running. Restarting one SDR only waits if another SDR on that machine started in the last 1.5 seconds.

A stick that was last closed uncleanly, for example when a tool was killed, can come up with USB errors and then send nothing. When an SDR shows USB errors as it starts, SentrySDR restarts it once so it opens cleanly, and the Sources page notes the time. If it happens again within a minute, it's left running with the note. Seeing this often points to the hub or cable.

If a stick is unplugged, its source shows **SDR disconnected** within a few seconds, and starts again by itself within a few seconds of being plugged back in. That works for every target type, including decoders that hang instead of quitting when their stick disappears: each running SDR checks every 3 seconds that its stick is still on the USB bus, using the kernel's device list, which opens nothing. Other SDRs keep running, and a call in progress is saved.

If an SDR still seems stuck, administrators have two buttons:

- **Restart** an SDR, under **Admin > SDR sources**, or on the Sources page next to an SDR showing a fault. It stops that SDR's tool and starts it again. Other SDRs aren't affected.
- **Restart service** on a machine, under **Admin > Nodes**, for the master or a slave. Every SDR on it stops for about 10 seconds and calls in progress are saved; systemd then starts it again (`Restart=always` in the service file). Only use this under systemd: run by hand, the service just stops.

Both work on slaves, need the slave to be online and running this version, and are recorded in the audit log.

A stick that stays connected but stops working may not show a fault, because it looks the same as a closed squelch. Try **Restart** first.

### USB buffer memory

Every SDR on a machine shares one kernel limit on USB buffer memory, `usbfs_memory_mb`. The default is 16 MB, and each running stick uses about 4 MB, so with four or more sticks the last tool to start can't get its buffers. It stops at once, and the stick and USB connection are fine. The kernel log shows nothing. SentrySDR recognizes it, and the source's fault says it **couldn't get USB buffer memory**. Older versions showed `RTLSDR: lost device` from AIS-catcher, or a bare "exited" from other tools. Moving the target to another stick doesn't help, because the limit is for the whole machine.

`scripts/install.sh` raises the limit to 256 MB, now and at every boot, with [`deploy/sentrysdr-usbfs.conf`](deploy/sentrysdr-usbfs.conf). On a machine installed before that, or a slave you set up by hand:

```sh
cat /sys/module/usbcore/parameters/usbfs_memory_mb          # 16 is the default
sudo install -m 0644 deploy/sentrysdr-usbfs.conf /etc/tmpfiles.d/
sudo systemd-tmpfiles --create /etc/tmpfiles.d/sentrysdr-usbfs.conf
```

Then press **Restart** on the SDR that was failing. The file sets the limit to exactly 256 MB, so if you'd set it higher, or to 0 for no limit, edit the file first.

All the sticks on one USB 2.0 bus also share its 480 Mbit/s. A USB 3.0 port doesn't help, because USB 2.0 devices run on the computer's USB 2.0 bus wherever they're plugged in; `lsusb -t` shows which bus each stick is on. Around eight sticks at ADS-B and AIS sample rates is close to the practical limit of one bus. Past that, add a second USB controller.

When a tool stops for any other reason, the fault shows its last few lines of output, newest last. The journal has the same lines in its "restarting" entry.

## Listening

- **Live:** **Listen** on the Sources page plays an SDR as it hears it.
- **Autoplay:** tick **Autoplay new calls** on the Recordings page, or in an SDR's **Calls** list on the Sources page, and each new call plays once it's finished, one after another. On the Recordings page it follows the current search. Untick it, or leave the page, and it stops.
- **Scanner:** the Scanner page plays new calls from the channels you tick, like a scanner. **Hold** stays on the channel that's playing, **Skip** moves to the next call, and **Just played** lists the last ten. Your channels are remembered in that browser.
- **Tone chips:** a call heard on a target with tone squelch or tone-outs shows what it carried as a chip: its CTCSS tone, DCS code, or the named tone-out it matched. Select a chip to filter the list to calls carrying that tone.

Only calls that finish after you start are played, never a backlog. Browsers only play sound after a click on the page, so autoplay starts from the tick or **Start scanning**; if one still blocks it, select **Play** once.

## Map

The Maps page shows aircraft from every ADS-B receiver, and ships from every AIS one, merged.

- **Receiver:** the info box for an aircraft or ship says which SDR's data it came from.
- **1090 and 978:** aircraft heard over 978 MHz UAT are green, and 1090 MHz ADS-B ones are blue; a legend above the map shows which is which.
- **Trails:** a line behind each aircraft for its last 10 minutes.
- **Receivers:** give an SDR a location (latitude, longitude, and optionally antenna height) under **Admin > SDR sources**, and it shows as a square. Anyone who can see maps sees where it is.
- **Coverage:** for each located ADS-B receiver, an outline through the farthest aircraft it has heard in each 10° direction. Positions over 450 km away are ignored as bad decodes. It's saved, so it survives restarts, and starts again if the receiver is moved.

Trails and coverage can each be turned off above the map.

## Aircraft and ship emergencies

SentrySDR watches the ADS-B and AIS data every receiver already reports, from slaves too, for emergencies. An aircraft or ship in one is drawn larger and in red on the map with its label always showing (everything else is blue, or green for 978 MHz UAT), and listed in a banner above the map.

| Kind | What's watched for |
|---|---|
| Aircraft | Squawk 7700 (general emergency), 7600 (radio failure) and 7500 (unlawful interference), and the separate emergency status newer transponders send: general, medical (lifeguard), minimum fuel, no radio, unlawful interference, downed |
| Ships | AIS search-and-rescue transmitters (AIS-SART, MMSI 970...), man-overboard beacons (972...), EPIRBs (974...), and the aground and not-under-command navigation statuses |

- **No false alarms from one bad decode:** an aircraft must show a squawk or status for 10 seconds, over at least 3 updates, before it counts. AIS messages carry a checksum and these values are set on purpose, so they count at once.
- **One event per emergency:** however many receivers hear it, until it hasn't been seen for 5 minutes. If it starts again after that, it's a new event. A restart carries on the same event rather than alerting again.
- **The record:** **Alerts > Emergencies** lists every one recorded, with the flight or ship name, registration or callsign, ICAO address or MMSI, when it started and ended, the last position and altitude, and how far it was from the SDR that heard it first. They're kept as long as ACARS messages. Anyone with the Maps permission can see it.
- **Your alerts:** under **Alerts > Keywords and email**, choose which kinds you want listed under **New alerts**, and how far away you care about (within 25, 50, 100 or 200 km of the SDR that heard it, or anywhere). Distance needs that SDR's location set; one without a location always counts. By default everything is chosen except aground and not under command, which ships often leave set by mistake.
- **Email:** tick **Email me about these straight away**, with email alerts turned on (see [Email alerts](#email-alerts)). An emergency is emailed at once, even inside your gap between emails, with anything else waiting; the subject starts with EMERGENCY. It still counts toward the daily limit.

A 7500 squawk is very rarely a real hijacking: it's usually a mis-set transponder, corrected within a minute or two. AIS navigation statuses need slaves upgraded to this version; AIS beacons and all aircraft emergencies work with slaves as they are.

## Keyword alerts

Under **Alerts > Keywords and email**, each user keeps their own words and phrases to watch for, in call transcripts, ACARS messages, or both. Matching ignores case and takes whole words: "fire" matches "Fire!" but not "firefighter", and a phrase matches across a line break. Only you see your keywords.

- **Alerts:** the menu shows how many new calls and messages matched since you last looked, including a call whose transcript arrived later. The **Alerts** page lists them; **Mark all seen** clears the count.
- **Important:** matching calls and messages are outlined in red with the words they matched, and **Important only** on the Recordings and Messages pages shows just those. Anyone with the Protect permission can also **Mark important** by hand, which everyone then sees as important, and which protects a call from automatic deletion.
- **Email:** see [Email alerts](#email-alerts).

## Email alerts

Each user sets up their own, under **Alerts > Keywords and email**, and they go only to that user's own account address. Nobody else sees what you watch for.

What can send you an email:

- **Keywords** ticked **Email**. A call matches once its ClearCut transcript arrives, so its email comes then, not when the call ends.
- **Channels:** every call on a target you pick, with or without a transcript.
- **Aircraft:** every ACARS message from a registration or flight, typed as the Messages page shows it (N123UA, UA0123).
- **Marked important**, if you tick it: a call or message someone marks important by hand.
- **Aircraft and ship emergencies**, if you tick it: see [Aircraft and ship emergencies](#aircraft-and-ship-emergencies). These go at once.

You only get what your permissions let you see: calls need **Play recordings**, ACARS needs **Maps**. Losing a permission stops those emails. Nothing from before you turned emails on is sent.

**Confirming your address.** Turning emails on sends a confirmation link to your address, good for 24 hours; nothing else is sent until you open it. Changing your email address under **My account** needs a new confirmation, and old links stop working. At most 3 confirmation emails an hour per user.

**How often.** The first alert is emailed at once. After that you get at most one email every 5, 15 or 60 minutes (your choice), with everything since in it, up to 25 items, and a link to the Alerts page for the rest. The server also caps how many alert emails anyone gets a day (50 by default); the last one says so.

**What's in an email.** For each call or message: the channel or flight, the time (in the master's time zone), why it matched, the transcript or message text, and a link straight to it in SentrySDR. Opening the call still needs signing in, and the audio stays on your server.

**Turning them off.** Untick **Email me alerts**, or use the link at the bottom of any email. That link opens a page with a button rather than turning emails off at once, because mail scanners open every link in an email. Mail apps that offer one-click unsubscribe (Gmail, Outlook, Apple Mail) turn them off directly. Your keywords and watches stay either way.

**Watches follow the target.** A channel watch is on the target, not the SDR: renaming it, changing its frequency, or moving it to another SDR (or removing the SDR) keeps the watch. Deleting the target removes the watch with it.

### Setting up email (admins)

Under **Admin > Email**, give SentrySDR an SMTP server to send through. It doesn't run its own mail server.

| Setting | Notes |
|---|---|
| Send alert emails | The switch for everyone. Off by default |
| Most emails per person per day | 1 to 1000. Confirmation emails don't count |
| Server, Encryption, Port | STARTTLS on 587 or TLS on 465. Certificates are checked. **None** is only allowed for a mail server on the same machine (localhost), so a password never crosses the network unencrypted |
| Username, Password | The password is stored encrypted with `secret.key` and never shown again. For Gmail or Outlook, make an app password |
| From | An address the server may send as, like `SentrySDR <alerts@example.com>`. Mail from an address the server doesn't own is often refused or marked as spam |

**Send me a test email** sends to your own address with the saved settings. If the mail server starts refusing alerts, admins and operators see a warning, and SentrySDR waits 5 minutes before trying again; nothing is lost, the waiting alerts go once it works.

## Schedules

On the Schedule page, a schedule puts an SDR on a target for a while. It **repeats every week** on chosen days and times, or runs **once** between two dates and times, such as 9:00 to 11:00 on 22 November. One-off schedules can last up to 31 days, and stay listed as finished afterwards. Times are in the master's time zone (`server.timezone`), whatever the browser's is.

**When it ends,** each schedule either:

- **goes back:** the SDR returns to its normal assignment, or to nothing if it had none. This is the default.
- **keeps this target:** the schedule's target becomes the SDR's normal assignment, even if it had none before.

Keeping only happens when the time runs out, not when someone turns the schedule off early. It still happens if the service was down at the end time, once it's back. If an administrator has locked the SDR's assignment since, it's left alone and the audit log says so. If two schedules overlap on one SDR, the one created first wins. On a [multi-channel SDR](#multi-channel-sdrs), a schedule can instead add its target as one more channel for its window.

## Antennas

Describe each antenna under **Admin > Antennas**: name, type, length and the frequency ranges it works on. Use **+ Add** for each band, so a dual-band antenna gets two ranges. Then choose the antenna on each SDR under **Admin > SDR sources**. One antenna can feed several SDRs, for example through a splitter.

Rate each range **Ideal**, **Usable** or **Deaf**. Ranges can overlap, and the best rating covering a frequency counts. With 100 to 200 MHz Ideal and 80 to 220 MHz Usable, 110 MHz is Ideal and 205 MHz is Usable. So a Deaf range only matters where no Ideal or Usable range also covers it. Ranges saved before ratings existed count as Ideal.

How a target's frequency rates on an SDR's antenna:

- **Ideal:** nothing is said.
- **Usable:** the target pickers mark it **(antenna usable)**, and assigning or scheduling it adds a note.
- **Deaf, or outside every range:** the pickers mark it **(may not suit)**, choosing it says why, and assigning or scheduling it shows a warning.

Any of them can still be assigned, because an antenna often hears more than its rated bands. An antenna with no ranges isn't checked. Removing an antenna leaves its SDRs with none set.

An older database's antenna type and frequency range on each source are turned into antennas on first start. Sources with the same type and range share one.

## Stick capabilities

Under **Admin > SDR sources**, each SDR can record what it can do: its tuner, frequency range, gain steps and uses. **Detect from the stick** reads the tuner and gain steps from the stick itself, on the master or a slave, and fills in that tuner's usual range. It pauses the stick for a few seconds and saves nothing until you select **Save**. Every field can be edited by hand.

- A target outside the stick's range, or of a kind the stick isn't ticked for, is marked **(may not suit)** in the target pickers and warns when assigned or scheduled. It still runs. Analog voice, digital voice, ADS-B, AIS and ACARS are checked; Broadcast FM also counts for WFM targets.
- The sticks only support their own gain steps: anything in between is rounded to the nearest. Once a stick's steps are known, its gain boxes become a list of those steps plus AGC, and other values are refused. A gain saved before the steps were known stays until changed, shown with the step it really gets. Detect moves the gain to the nearest step.
- Without steps, for example before Detect or when the stick is open in another program, the gain box takes any number.
- Anything left blank isn't checked. The description shows on the Sources page under the SDR's name.

## ACARS

ACARS is the short text messages aircraft send on VHF. An ACARS target lists the channels to decode: **North America** and **Europe** fill in the usual ones, and **+ Add** adds others. One stick decodes all of a target's channels at once with `acarsdec`, so they must fit within 2 MHz. North America's fifth channel, 129.125 MHz, doesn't fit with the other four, so it needs its own target and stick. Gain matters: acarsdec's AGC usually sits at maximum, so set a fixed gain on the stick.

Messages appear on the **Messages** page, newest first, and update by themselves. Search by flight, registration, label or text, choose **Oldest first**, or narrow it to a date range. **Clear** goes back to the full list, newest first, including from a link to one aircraft's messages. Recordings has the same order and Clear, and both pages, like Emergencies, have Newer and Older above the list as well as below. New messages and calls only appear by themselves on the first page, newest first. Messages with no text, mostly link checks, are hidden unless you tick **Show messages with no text**. On the ADS-B map, an aircraft that sent messages in the last hour links to them, matched by registration through tar1090's aircraft database. Flight numbers aren't matched, because ACARS and ADS-B use different airline codes. Its registration opens the aircraft's record in a new tab: the FAA's registry for a US N-number, with FlightAware beside it, and FlightAware for other countries. Registrations come from tar1090's aircraft database, so they only show when tar1090 is installed. If two sticks hear the same message, it's kept once.

To feed [airframes.io](https://airframes.io), set a **Station ID** under **Admin > Uploads and feeds**, for example `KE-KSEA-ACARS`: your initials, the nearest airport's ICAO code, then ACARS. Then tick **Feed messages to airframes.io** on the target. No account is needed. Messages are kept for 30 days by default, set under **Admin > Settings**. Messages from a slave are lost while its link to the master is down.

acarsdec needs cJSON to build: `libcjson-dev` on Debian and Raspberry Pi OS, which `install.sh --with-decoders` installs.

## Sharing ADS-B and AIS

Turn sharing on per target, on the Targets page.

Sharing runs wherever the target runs, on the master or a slave, and stops when the SDR moves to another target. A slave whose link to the master drops keeps sharing for its last assignment.

**ADS-B aggregators:** tick ADS-B Exchange, airplanes.live, adsb.lol or adsb.fi under **Aggregators** in the Sharing box of an ADS-B target. readsb connects out to each one, using the addresses from each service's own setup script; no account or sign-up is needed. Each SDR has its own random feeder ID, which the services use to tell feeders apart. Admins can see it by editing the SDR under **Admin > SDR sources**, for feeder stats pages that ask for it. Keep it private: anyone with it could feed data as that receiver. The Sources page shows whether each one is connected; it checks every 10 seconds. To confirm data is arriving, use the feeder check on each service's website, which finds your feed by your public IP address.

**FlightRadar24 and FlightAware** need their own programs, `fr24feed` and `piaware`, installed on the machine with the ADS-B stick (the master or a slave). Tick **Offer data to fr24feed or piaware** on the ADS-B target, and choose a port (30005 is the usual one). SentrySDR then offers Beast data on `127.0.0.1` only. The Sources page shows how many programs are reading it.

- **FlightAware:** install the `piaware` package with FlightAware's instructions, then run `sudo piaware-config receiver-type other`, `sudo piaware-config receiver-host 127.0.0.1` and `sudo piaware-config receiver-port 30005`, and restart piaware. Claim the feeder on FlightAware's site.
- **FlightRadar24:** install `fr24feed` with FlightRadar24's instructions. In its sign-up, choose a Beast receiver over TCP (network), host `127.0.0.1`, port `30005`.
- **Don't let either install its own decoder.** `dump1090-fa`, or a dump1090 that fr24feed sets up, would open an RTL-SDR itself and take a stick from SentrySDR. If one got installed, stop and disable it.
- MLAT isn't set up by SentrySDR. Both programs do their own MLAT if you give them your antenna's location.
- The programs keep running when the SDR moves to another target, and reconnect when it comes back. SentrySDR doesn't start or stop them.
- Each ADS-B target on one machine needs its own port. If two running at once share one, the second can't open it and shows a fault on the Sources page.

**AIS:** on an AIS target:

- **aiscatcher.org:** tick **Share with the aiscatcher.org community feed**. It's sent without a station key, so it isn't linked to an aiscatcher.org account.
- **MarineTraffic, AISHub and VesselFinder:** register a station with the service first. Each gives you a UDP host and port. Tick **Send to** for that service and enter both. Up to six destinations per target.
- UDP can't confirm delivery, so the Sources page only lists where data is being sent. Check the service's station page to confirm it's arriving.

## Web tuner

Tune around with an SDR from the browser, like GQRX: a spectrum and waterfall, any center frequency the stick can reach, and your own channel with its own mode. It works the same for an SDR on a slave, through the master.

1. Under **Targets**, add a target of type **Tuner**. Its frequency is only where the SDR starts.
2. Assign it to an SDR on the **Sources** page. Nothing is recorded while an SDR is a tuner.
3. Open it from **Tuner** in the menu, or **Open tuner** next to that SDR on Sources. Each tuner opens in its own tab. A [multi-channel SDR](#multi-channel-sdrs) can be opened too while it records, view only.

A tuner opens in a window of its own, laid out like GQRX for a desktop screen: your channel's frequency across the top, the spectrum and waterfall filling the left, and tabs on the right. It isn't made for a phone held upright.

- **The frequency readout:** hover over a digit and use the mouse wheel or the up and down keys to step it, or click a digit's top or bottom half. Typing a number over a digit replaces it. **Go to MHz** and **Go** take a frequency typed in full. For the owner the readout is what they hear, and tuning past the edge of the span moves the SDR to follow; for anyone else it's their own channel, which never moves the SDR.
- **Spectrum and waterfall:** click to tune there, in the step you choose. Drag the shaded channel to move it, or drag its edge to change the filter; the mouse wheel steps up and down. Hovering shows the frequency and level under the pointer.
- **Receiver:** mode (NFM, AM, WFM mono, WFM stereo, USB, LSB, CW), filter width, step, squelch, volume and the signal meter. WFM stereo also shows the station's RDS name and text. Press **Start audio** first: browsers don't play sound until you've pressed something.
- **Morse:** CW mode decodes what you hear, and NFM and AM can decode a Morse ID sent as a tone, such as a repeater identifying itself or an airport VOR's ident. Tick **Decode** under Morse; the text, its speed in WPM and the tone's pitch show under the signal meter. It learns the speed as it goes, so the first letter or two may change once it has. Steady machine-sent Morse decodes well down to a weak signal; hand-sent Morse with uneven timing, fading, or another signal within the filter will bring mistakes, as with any decoder. In NFM and AM it waits for one steady tone, so speech isn't decoded as Morse. Most CW is on HF, below 30 MHz, which the tuner can only reach with a stick that tunes there itself, such as an RTL-SDR Blog V4, and an HF antenna.
- **SDR**, only for the tuner's owner, and marked as changing the SDR for everyone: center frequency, sample rate (the width of the span, 0.25 to 2.4 MHz), gain, and handing the tuner over. Type any frequency the stick can tune; there are no bands to set up first. Moving the center moves your channel with it, as in GQRX.
- **FFT:** the waterfall's range, how much of the height the spectrum takes, and how much the spectrum line is averaged. These change only what you see. Until you set the range, it's chosen from the first second of signal.
- **Bookmarks:** yours, kept with your account on the master, so they're the same on every SDR, on every machine. As in GQRX, a bookmark can be in several folders, each folder has a color, and you tick the folders to show; bookmarks in them also appear as labels across the top of the spectrum, and clicking one tunes there. Right-click a bookmark or folder, or use its **…** button, to edit, rename or remove it. **Add a bookmark** starts with your channel's frequency and mode. Choosing a bookmark outside the span moves the span there, if you own the tuner. **Import and export** read and write SentrySDR's own JSON, GQRX's `bookmarks.csv` (tags and their colors included) and SDR++'s frequency manager lists. GQRX and SDR++ keep less, so a round trip through them can lose notes, or turn a mode into its nearest equivalent.

**One owner at a time:** up to 8 people can be on a tuner at once, and one of them owns it: its center frequency, sample rate and gain. Nobody owns a tuner until someone with the **Web tuner** permission presses **Take the tuner**. The owner keeps it until they press **Release**, hand it over under **SDR** to someone else on it who has that permission, or close the window; it isn't passed on by itself. An admin can **Take it over** from anyone. Everyone else sees no SDR controls: they pick their own frequency, mode and filter inside the span, and hear only their own channel.

**Who can use it:** listening on a tuner needs **Listen live**. Owning one needs **Web tuner**, which admins and operators have and an admin can give anyone under **Admin > Users**. Opening a tuner is recorded in the audit log. An open tuner checks every 15 seconds that its user is still signed in and allowed, and that the SDR is still a tuner.

**What it costs:** the SDR's own machine does the work and sends the browser only waterfall rows and compressed audio: about 0.1 Mbit/s of waterfall, plus 0.1 to 0.5 Mbit/s of audio depending on the mode. On a desktop computer, a tuner takes about 5% of one core, each extra listener well under 1%, and WFM stereo about 5% more. A Raspberry Pi 4 is roughly 5 to 8 times slower per core, so allow a quarter to a third of a core per tuner, more with stereo. While nobody has it open, a tuner reads the stick and does nothing else.

**numpy:** the tuner needs numpy, which `install.sh` installs from a prebuilt package. There's none for 32-bit Raspberry Pi OS, so on that the install carries on without it, and a tuner target there shows a fault saying so. Everything else works. Use 64-bit Raspberry Pi OS for a slave that should run a tuner.

**How it's kept private:** the tuner runs rtl_tcp bound to 127.0.0.1 on a private port, with SentrySDR as its only client, so unlike an [rtl_tcp target](#rtl_tcp-using-an-sdr-from-gqrx-or-sdr) nothing on the network can connect to the stick. Browsers reach it only through the master, over a websocket signed in like the rest of the site. The websocket only opens for a page on this site's own address, so another site can't open one using your sign-in.

## rtl_tcp: using an SDR from GQRX or SDR++

An **rtl_tcp** target hands an SDR to `rtl_tcp`, so a program such as GQRX or SDR++ can use it over the network. Nothing is recorded while it does. Each SDR has its own port, so several can serve rtl_tcp at once, on the master and on any slave.

> **rtl_tcp has no password or encryption.** Anyone who can reach its port can take over the stick and pull its raw samples. Only expose it on networks you trust.

1. **Choose the address,** on each machine that will serve rtl_tcp: in its `/etc/sentrysdr/sentrysdr.toml`, under `[rtl_tcp]`, set `bind` to that machine's LAN or Tailscale address, then restart the service. The default, `127.0.0.1`, only accepts connections from the machine itself, for example through an SSH tunnel. Listening on every interface (`0.0.0.0`) or a public address is refused unless you also set `allow_public = true`. This is in the configuration file, not the web interface, so not even an administrator account can open a stick to the internet.
2. **Check the port** under **Admin > SDR sources**. Each SDR gets one automatically, 1234 and up, unique per machine. If the machine has a firewall, allow that port from your network (see [nftables.example.conf](deploy/nftables.example.conf)).
3. **Make a target** on the Targets page with the type **rtl_tcp**, and a starting frequency.
4. **Assign it** to the SDR on the Sources page, or schedule it. The SDR's status then shows the address to use, such as `192.168.1.20:1234`, and whether a program is connected.
5. **In GQRX**, choose the device *Other* and paste the device string the SDR's status shows, such as `rtl_tcp=192.168.1.20:1234,buffers=16,psize=16384`; the buffer settings help over a network. In SDR++, choose the RTL-TCP source and enter the address and port.

- Only administrators can create, assign or schedule rtl_tcp targets. Operators see them, and can still move an SDR onto another target, which closes the port.
- rtl_tcp serves one program at a time. The program sets the frequency, gain and sample rate itself.
- The stream is about 2 to 5 MB/s, depending on the sample rate. That's fine on a local network, but slow or costly over a mobile or metered link.
- A slave's rtl_tcp is reached directly at the slave, not through the master, so the device running GQRX needs a route to the slave, such as being on the same network or Tailscale.

## Multi-channel SDRs

An SDR picks up a slice of radio about 2 MHz wide. Normally it records one channel from it, with `rtl_fm`. **Multi-channel** records several NFM, FM and AM targets from the same slice at once, each as its own channel: its own squelch, calls, uploads and live audio.

On the Sources page, open **Change assignment** and choose **Multi-channel**, then add channels. **Also fits** lists the targets that would fit alongside the ones already there, nearest first; one that doesn't fit is refused, with the reason. **Single channel** goes back to `rtl_fm`, keeping the first channel. It's the tested path, so use it when one channel is all an SDR needs.

- **Fitting.** Every channel must sit within about 2 MHz of the others. SentrySDR picks the centre and the sample rate itself: the lowest rate that fits, to save CPU, with no channel on the stick's centre spike or near the edges of the span. Tuned to shows what it chose.
- **One gain for the SDR.** All its channels share the SDR's gain, set under Admin > SDR sources. A very strong channel can drown weak ones next to it; lower the gain or move one to another stick. Each channel keeps its own squelch, from its target or a [squelch profile](#tuning-call-detection); a profile's gain only applies on a single-channel SDR.
- **Measuring.** **Measure noise** on a running channel reads it from the live stream for 10 seconds, at the SDR's gain, without pausing the other channels.
- **Uploads** are per call, so each channel goes to its own target's Broadcastify Calls, ClearCut and RDIO settings, as if it had its own SDR.
- **Changing the set** (adding or removing a channel, or the gain) briefly restarts the SDR, so a call in progress on another channel ends and is saved. Changing a channel's squelch or volume doesn't.
- **Schedules** on a multi-channel SDR either **take over the SDR**, as on any SDR, or **add as a channel**: the target joins its channels for the window while they carry on. One set to add that doesn't fit alongside them at the time takes the SDR over instead, and saving it warns if that's how it stands. After a takeover, every channel comes back. A schedule set to keep its target adds it as one more channel when it ends, if it fits; if not, it's skipped and the audit log says why.
- **Locks** cover every channel.
- **The web tuner** can open a multi-channel SDR while it records, with **View in tuner** on the Sources page: its waterfall, with the recorded channels labelled in red, and your own channel anywhere inside its span. It's view only: nobody can take it or move it, and recording carries on. The waterfall only costs CPU while someone has it open.
- **Only NFM, FM and AM.** Digital voice, ADS-B, AIS, ACARS, rtl_tcp and the web tuner still take the whole stick.

**How many channels.** Each SDR can record up to 8 channels at once, or a number an administrator sets under Admin > SDR sources, up to 16. **Check this machine** there times the DSP on the machine the SDR is plugged into, at a typical span and the widest, allowing about 3 times the DSP's own time for the rest of recording, and recommends how many keep it under half of real time. It needs no stick, so nothing pauses. It's a cursory check: the Sources page shows each multi-channel SDR's real **processing load**, how long its processing takes compared with the radio it covers, and warns past 70%. Over 100% it would fall behind and drop audio. As a guide, 14 channels on one stick took about 14% on a desktop; a Raspberry Pi 4 is roughly 5 to 8 times slower per core.

Multi-channel uses the same DSP as the [web tuner](#web-tuner), so it needs numpy, and isn't available on 32-bit Raspberry Pi OS. Its recordings come from that DSP rather than `rtl_fm`; it has been tested on air with NFM on an R820T.

## Tuning call detection

**Narrowband or wideband FM:** choose NFM for 12.5 kHz channels, which is all public safety and business radio from 150 to 174 and 421 to 512 MHz since 2013. Choose FM for 25 kHz channels with 5 kHz deviation: ham repeaters, low band (25 to 50 MHz), which was never narrowbanded, and some older systems. RadioReference lists these as FMN and FM. Wideband FM through NFM sounds loud and distorted on peaks; narrowband through FM sounds quiet.

A call is whatever passes the target's **squelch**, in dB. If it's below the noise, the squelch never closes, and you get back-to-back `max_call_seconds` recordings of static. After 10 minutes open, the Sources page shows a warning. Leave the squelch empty to record continuously, split into `max_call_seconds` pieces.

The noise level changes a lot with stick, frequency, mode, gain and antenna, so one number doesn't suit every target. On an R828D stick with AGC, for example, noise read about −39 dB at 444.85 MHz but about −20 dB at 154 MHz.

**Squelch uses the web tuner's scale:** a channel's power in dB against the stick's full scale, the number on the tuner's signal meter. So you can find a level in the [web tuner](#web-tuner) and type it into a target or profile. Two things keep the numbers comparable:

- **Use the same stick and gain.** Gain moves the noise and the signal together, so a level found at 30 dB of gain doesn't suit 40 dB, or AGC.
- **Allow a dB or two for noise.** The recorder hears a slightly wider channel than the tuner's filter: about 16 kHz for narrowband FM, 24 kHz for wideband FM and 16 kHz for AM. Against the tuner set to 12.5, 16 and 10 kHz, it reads noise about 1, 2 and 2 dB higher. A steady signal reads the same in both.

The recorder can't use a squelch below about −75 dB for NFM and AM, −72 dB for wideband FM, −66 dB for digital voice, or −55 dB for WFM. Anything lower acts like that floor, which is still far below any stick's noise.

Squelch numbers from older versions are converted to dB when you upgrade.

**Squelch profiles** hold this per stick and target. On the Sources page, open **Squelch profiles** on an SDR, choose a target and gain, and select **Measure noise** while the channel is quiet. Measuring works for SDRs on slaves too, and pauses that SDR for about 10 seconds. It suggests a squelch 6 dB above the quiet end of the noise. Save the suggestion, then raise it if noise still records or lower it if weak calls are missed.

- A profile replaces the target's squelch and the source's gain when that target runs on that SDR. Other SDRs and targets keep their own settings.
- Changing a target's frequency or mode removes its profiles, because the readings no longer apply.
- Saving a profile applies straight away if that target is running.
- Measuring and saving need the `assign` permission. If the SDR's assignment is locked, only an administrator can do either.
- Master and slaves must run the same version for measuring to work on a slave.

A new source's gain box starts at 40.2 dB. Leave it empty for automatic gain (AGC). 0 is a real 0 dB, not automatic, and may miss most calls. Existing sources keep their setting.

Noise also changes with how a stick is connected, and rises when other sticks run nearby. Measure each SDR in its final position with the others running, and measure again if it records noise by itself.

With nothing else running, `sentrysdr measure --serial <serial> --mhz 444.85 --mode nfm` takes the same reading from the terminal.

## Uploads

Set server URLs and keys in **Admin > Uploads and feeds**, then turn uploads on per target, in the Uploads box on the Targets page. Uploads go from the master, including calls recorded on slaves. Failed uploads retry with increasing delays, up to 12 attempts, and the result shows on each recording.

A target's **Volume** setting applies to its recordings, uploads and live audio. It doesn't affect squelch. Any setting other than 0 dB also removes DC, which stops a tuning offset from clipping the start of a call.

An NFM or FM target's **Filter mode** takes its CTCSS (PL) tone out of recordings, uploads and live audio, as a radio does before its speaker. Without it, the tone (67 to 254 Hz) is heard as a hum under every call, and ClearCut's tone decoder can mistake it for a paging tone.

- **High (300 Hz, steep):** as sharp as a radio's filter. Every standard tone, up to 254.1 Hz, is at least 50 dB down, and voice from 300 Hz up is untouched.
- **Medium (300 Hz):** a gentler slope. About 46 dB off a 179.9 Hz tone and 0.5 dB off the voice, but only about 23 dB off the highest tones (241.8 Hz and up). New targets start with this.
- **Low (250 Hz):** gentler still, about 20 dB off a 179.9 Hz tone, and little off the highest tones.
- **Off:** keeps everything, including DCS codes, which also sit below 300 Hz.

New NFM and FM targets start on Medium, and so did ones from before the setting existed, since de-emphasis would otherwise make their hum louder.

It applies on single- and multi-channel SDRs, and changing it needs no restart. The web tuner doesn't use it.

NFM and FM audio is always **de-emphasised**, as on every two-way radio. Transmitters boost treble by 6 dB an octave across the voice band, and receivers cut it back. Without that cut, recordings sound thin and the hiss between words is louder. SentrySDR uses the usual narrowband value, 750 µs (a corner at 212 Hz), scaled so 700 Hz is unchanged and calls stay about as loud as before. It applies on single- and multi-channel SDRs and in the web tuner, and DC (a carrier's frequency error) is taken out first so it isn't lifted too.

De-emphasis also lifts a CTCSS tone, by about 9 to 11 dB against the voice, so with **Filter mode** off the hum is louder than it used to be. Leave the tone filter on unless you need what's below 300 Hz.

### Tone squelch

An NFM or FM target's **Tone squelch** works like a radio's: only calls carrying the channel's CTCSS tone or DCS code are kept, so other users of a shared channel, distant stations and intermod aren't recorded or uploaded.

- **Off:** every call is kept, and nothing is measured. No CPU is used.
- **Detect only:** every call is kept, and tagged with the tone or code it carried, such as `179.9 Hz` or `DCS 664N`. This is how to find a channel's tone.
- **CTCSS tone** or **DCS code:** only calls with that tone or code are kept. They're tagged too.

How it works, as a scanner does it:

- While a call is on air, the band under 300 Hz is kept at a low rate, before the tone filter takes the tone out.
- With a tone or code set, when the call ends every quarter second is checked, with a one-second window around it, for that tone (holding a real share of the band, and well above the tones either side of it in the table) or that code (at least two whole codewords).
- Only the stretches with it are kept. A repeater's tail after the tone stops is cut off, so is anyone else who keys up within the hang time, and a gap in the tone of under 0.75 seconds doesn't split the call. A call with none of it is dropped. The recording's start time moves to where the tone begins.
- **Detect only** names the tone from a call's first 3 seconds; three seconds separates the closest tones, 2.4 Hz apart.
- It costs about 10 ms of CPU per call on a laptop, and nothing on a target with it off.
- **Live audio isn't gated:** it opens on any signal, as monitoring with tone squelch off does. The SDR shows on air for calls that are then dropped.
- **DCS polarity:** a code sent inverted reads as its partner (023 inverted is 047). A DCS rule without a polarity accepts both, and tags say which was heard.
- On air, against a county's published tones, every call carrying its channel's tone was kept whole, calls with another agency's tone on a shared channel were dropped, and repeater tails were cut.

The tag shows on each recording.

### Call levels

A target's **Even out each call's level** brings every recorded call to the same level, so a hot mic next to a weak portable doesn't make listeners reach for the volume on Broadcastify or ClearCut.

- Each call gets one gain, worked out when it ends from its speech, not the gaps between words, so nothing pumps the way a compressor would.
- Speech goes to -20 dBFS, plus the target's **Volume**, which still trims it.
- At most 12 dB up or 12 dB down, and never so far that a peak goes over -1 dBFS.
- It's applied by the ffmpeg command that already encodes the MP3, so it costs almost nothing: one look over the call's samples.
- Recordings and uploads only. Live audio is heard as it comes in, before a call has ended, so it keeps the fixed Volume.
- New audio targets start with it on, and targets from before it start off.

### Tone-outs

A target set to **Decode tone-outs** finds fire and EMS pages in its calls: two-tone sequential pages (Motorola Quick Call II and the like, an A tone for about a second then a B tone for about three) and single long tones. A call can carry several pages before the reset tone, and every one is kept and tagged. A page followed by its reset tone — a 1000 Hz clear, as many systems send — is kept with the page and shown on its chip, and never mistaken for the start of another, or for the A tone of a later page. Each one is named from the target's tone table, tagged on the recording, and emailed to anyone who follows it.

- **Admin > Tone-outs:** tone-outs live in named tables, each holding the agencies and tone pairs for one place or set of channels. A target that decodes tone-outs picks its table on the Targets page, and its heard pages are named from that table. Existing setups start with everything in a **Default** table, which can't be renamed or deleted. Each entry has a name, A tone and B tone (none for a long tone). Paste a CSV to add many: name, A, B, notes. A heard tone matches a listed one within 1.5%, as most decoders do. A page that matches nothing is still tagged, as an unknown tone-out with its tones, so you can add it.
- **Alert settings > Tone-outs to email about:** follow particular tone-outs, or any. These emails go as soon as the call is saved, without waiting for your gap between emails, as emergencies do.
- **When:** the page is found while the call is on air, and the email can go once the call ends and is saved. A long dispatch after the tones delays it by that long.
- **CPU:** a pitch check every 50 ms plus a purity check, about 6 ms a second of audio on a laptop, only while a call is on air, and only on targets with it on. Off costs nothing.
- In testing it found pages down to about 6 dB signal to noise, and nothing in voice.

### P25 data packets

A digital target also logs decoded control and status messages — network and RFSS site identity, synchronization broadcasts with the system clock, system information, and similar messages — in **Recordings**. They are tagged with the target, source, frequency and time like a call, but have no audio, download or transcript, are never uploaded, and show **Data only - no voice** where a call's uploads would be. Identical repeats from the same channel are suppressed for 30 seconds, and the entries follow the normal recording retention.

### Upload systems

Broadcastify Calls, ClearCut and RDIO Scanner are set up the same way:

1. In **Admin > Uploads and feeds > Upload servers**, enter each service's address once. It's shared by all of that service's systems.
2. Under **Upload systems**, add each system: the service, a name, the service's own ID for it, and its API key. Saved keys are never shown again.
3. On each target, turn on the upload, then choose the system and enter the talkgroup (for Broadcastify, the frequency slot).

So one SentrySDR can feed several systems on the same service, each with its own key. A system can't be removed while a target uploads to it.

Before this, ClearCut and RDIO had one API key each in settings, and each target had the system ID typed in. Upgrading turns each system ID in use into an upload system holding the old key, points those targets at it, and removes the old keys from settings. A target with a system ID but no key saved ends up with a system marked **no API key**, and its calls aren't sent until a key is added.

### Broadcastify Calls

Replaces trunk-recorder's `broadcastify_uploader` for conventional channels. Broadcastify must already have approved your node: apply at broadcastify.com/apply/calls, and each frequency needs a matching RadioReference entry. See Broadcastify's [upload API](https://support.broadcastify.com/hc/en-us/articles/360049971311-Broadcastify-Calls-Ingest-Upload-API) and [production status page](https://www.broadcastify.com/calls/status/).

- **Keep the clock right.** Broadcastify requires accurate time, and it rejects or wrongly deduplicates calls with bad timestamps. Each call's time comes from the machine that recorded it, so check the master and every slave with `timedatectl`, which should say `System clock synchronized: yes`. A Pi usually has no battery-backed clock, so it needs network time.
- **Credentials are separate per environment.** Production credentials only work on `https://api.broadcastify.com/call-upload`. Development credentials are issued separately and only work on `https://api.broadcastify.com/call-upload-dev`. Don't try one on the other.

1. In **Admin > Uploads and feeds > Upload systems**, add each node as a Broadcastify Calls system with its system ID and API key, then select **Check credentials**. This sends no call.
2. On each target, turn on **Upload calls to Broadcastify Calls**, then choose the system and the frequency's slot. Slots are on Broadcastify's Manage Calls Systems page, under Node Frequencies.

All uploads go from the master, including calls recorded on slaves. A call Broadcastify skips counts as finished, and a call it rejects, or refuses for a bad API key, is not retried. The reason shows on the recording, and other calls keep uploading. Broadcastify refuses a call that arrives more than about a minute after it started (`REJECTED-CALL-SKEW-TOO-LONG`), so:

- Each destination has its own upload queue. A slow or unreachable ClearCut or RDIO server can't hold up Broadcastify, which is what made every Broadcastify call late when ClearCut stopped answering.
- Broadcastify's queue looks for new calls every second, sends the newest first, up to three at a time, and gives up on a reply after 15 seconds.
- Other failures retry every 10 seconds. A call already more than 58 seconds past its start isn't sent at all; it's marked **Too late for Broadcastify** instead, so calls held during an outage or by an offline slave don't use up attempts. They stay in SentrySDR.

`No-Freq-Table-Entry-For-Upload` means Broadcastify can't match the call to a frequency on that node. Check the system, the target's slot and its frequency against **Node Frequencies** on the Manage Calls Systems page. Stop any other uploader on the same slot before you switch.

### RDIO Scanner

1. In your RDIO Scanner admin, create an API key, and note the system and talkgroup IDs the channel should appear under.
2. In **Admin > Uploads and feeds**, enter the RDIO server's address, such as `https://rdio.example.com`. SentrySDR posts calls to its `/api/call-upload`.
3. Under **Upload systems**, add an RDIO Scanner system with its system ID and the API key.
4. On each target, turn on **Upload calls to RDIO Scanner**, choose the system and enter the talkgroup.

### Duplicate channels

- A Broadcastify slot can only belong to one target, and saving a second is refused.
- Saving a target with the same frequency and mode as another, or giving an SDR a channel that another SDR can also record, shows a warning.
- If two SDRs do record the same target at once, both recordings are kept, but only the first copy of each call is uploaded. The other shows as skipped.

### ClearCut transcripts

ClearCut makes the transcript itself after a call is uploaded, either automatically or on request, and adds it to its copy of the call.

- **Setup:** the server address in settings, a ClearCut upload system with its system ID (such as `us-ny-monroe`) and API key, then on each target that system and the talkgroup.
- **Automatic:** once a minute, for talkgroups with calls still waiting, SentrySDR reads ClearCut's call list and copies any finished transcripts. It keeps looking for 24 hours after each call.
- **On request:** **Get transcript** under a recording asks ClearCut to transcribe that call. Admins and operators can do this by default, limited to 30 requests per user per hour, because each one uses transcription time on the ClearCut server.
- **Matching:** a recording is matched to its ClearCut call by system, talkgroup and start time. ClearCut only lists recent calls, so on a very busy talkgroup a call can scroll off the list before it's matched.

ClearCut has no published API docs. The upload format comes from the `clearcut_uploader` plugin in [galenguyer/trunk-recorder](https://github.com/galenguyer/trunk-recorder/tree/clearcut), and the read and transcribe calls from [ClearCut_Mobile](https://github.com/aidan-lemay/ClearCut_Mobile).

## Upgrading

On the master and each slave:

```sh
cd SentrySDR && git pull
sudo ./scripts/install.sh master        # or slave; add --with-decoders to rebuild the decoders too
sudo systemctl restart sentrysdr
```

Re-running the script keeps the configuration file, database, recordings and keys. It replaces `/opt/sentrysdr`, so don't keep anything of your own there. Database changes apply on the first start. The decoders only need rebuilding with `--with-decoders` if you want newer versions of them. Upgrade the master and slaves together: measuring, detecting and restarting SDRs on a slave need matching versions. **Admin > Nodes** shows each machine's version and a build ID that changes with any change to the code, and warns when a slave's differs from the master's.

## Health warnings

Admins and operators see a banner at the top of every page when something needs attention. It's checked every 30 seconds:

- a slave offline for more than 5 minutes, or running a different version from the master
- an SDR in use that shows a fault, such as **SDR disconnected**
- uploads that failed in the last day
- a machine whose clock isn't synced, or is more than 5 seconds off the master's (Broadcastify rejects calls with wrong times)
- a recordings disk with less than 2 GB or 5% free
- protected recordings that alone exceed the recordings size limit

Each warning links to the page to look at. Health warnings only appear in SentrySDR; they aren't emailed.

**Acknowledging.** Failed uploads have already happened, and usually can't be fixed from SentrySDR, so that warning has an **Acknowledge** button, in the banner and under **Admin > Warnings**. It clears the warning for everyone, admins and operators, until another upload fails after that; the new warning counts only the failures since. Each warning says which services failed, and acknowledging is in the audit log. Use this rather than a mute, which would hide new failures too.

**Muting.** **Admin > Warnings** lists every current warning, including hidden ones, and says why each is hidden. An admin can mute any warning for 1 hour to 1 week, or until they unmute it. A mute is that admin's own: other admins and operators still see the warning. A mute follows what the warning is about (that slave being offline, that SDR's fault, failed uploads), so it still applies if the warning clears and comes back, until it runs out. Mutes for warnings that have cleared are listed there too, so they can be removed. The banner's **Mute** link opens that section.

**Don't warn if offline.** For a slave or SDR that is offline on purpose at times, tick **Don't warn if offline** on the slave under **Admin > Nodes**, or **Don't warn if its stick is unplugged** on the SDR under **Admin > SDR sources**. This hides the warning for everyone, admins and operators alike. On an SDR it covers only an unplugged or missing stick: other faults still warn. Hidden warnings still show under **Admin > Warnings**.

A recordings **size limit** under **Admin > Settings** (0 means none) deletes the oldest unprotected recordings once all of them together pass it, as well as the limit in days.

## Backups

The quickest way is **Download backup** under **Admin > Settings**: it asks for your password again, and gives one file holding a consistent copy of the database and `secret.key`, taken while the service runs. Recordings aren't in it. It's recorded in the audit log, and the file holds every account and API key, so keep it private.

To back up by hand, everything the master knows is in `data_dir` (`/var/lib/sentrysdr` by default):

- `sentrysdr.db`: users, settings, SDRs, targets, schedules, recordings' details, ACARS messages. Back it up while the service is stopped, or with `sqlite3 sentrysdr.db ".backup /path/to/copy.db"` while it runs.
- `secret.key`: decrypts the upload API keys and two-factor secrets in the database. Without it, those have to be entered again. Keep it as private as the database.
- `recordings/`, unless you moved `recordings_dir`.

Keep `/etc/sentrysdr/sentrysdr.toml` too. A slave only holds calls waiting to upload, and its key in `data_dir`; a lost slave can be revoked and enrolled again.

## Ports and firewall

| What | Port | Who needs to reach it |
|---|---|---|
| Master web interface | 8642, on 127.0.0.1 by default | Only the tunnel or proxy on the same machine. With `local_access`, devices on your own network |
| Slave | None, unless it serves rtl_tcp | Nothing: slaves only connect out to the master |
| Local data port for fr24feed or piaware | The port you choose, on 127.0.0.1 only | Only programs on the same machine |
| rtl_tcp, while an SDR is on an rtl_tcp target | That SDR's port (1234 and up), on `rtl_tcp.bind` | The devices running GQRX or SDR++. Loopback by default |

Outbound, the master connects to the upload and feed services you turn on, and to your mail server (usually port 587 or 465) if email alerts are on; slaves connect to the master and, if you turn them on, the ADS-B and AIS services. [nftables.example.conf](deploy/nftables.example.conf) is a default-deny firewall for the master.

## Logs and troubleshooting

- **Service log:** `journalctl -u sentrysdr -f`. A file copy is in `log_dir` (`/var/log/sentrysdr`), with `audit.log` holding sign-ins and changes.
- **Won't start:** `journalctl -u sentrysdr -n 50` usually names the problem. A configuration error says which setting. `Permission denied` or `Read-only file system` means a moved folder; see [Storing recordings on another drive](#storing-recordings-on-another-drive).
- **An SDR shows "SDR not connected" or "SDR disconnected":** check it's plugged in, `list-sdrs`, that its serial is in `sdr.serials` on the right node, that no other stick has the same serial, and that nothing else (GQRX, SDR++, `dump1090-fa`) has it open. It starts again by itself once it can.
- **An SDR seems stuck:** select **Restart** on it, or **Restart service** under **Admin > Nodes** (see [USB connections](#usb-connections)).
- **"couldn't get USB buffer memory", or a tool that exits as soon as it starts, often on whichever SDR started last:** raise the machine's limit; see [USB buffer memory](#usb-buffer-memory).
- **A tuner shows "the web tuner needs numpy":** install it with `sudo /opt/sentrysdr/.venv/bin/pip install --only-binary=:all: -r /opt/sentrysdr/requirements-tuner.lock`, then restart the service. On 32-bit Raspberry Pi OS there's no package for it; see [Web tuner](#web-tuner).
- **"tool not installed":** that target needs a decoder. Re-run the install with `--with-decoders`.
- **Records nothing, or only static:** see [Tuning call detection](#tuning-call-detection) and [USB connections](#usb-connections).
- **Upload failures** show on each recording, with the service's reply.
- **Slave offline:** on the slave, `journalctl -u sentrysdr` shows why it can't reach the master. Check `master.url` and the clock (`timedatectl`).
- **Forgotten admin password:** run `create-admin` again with the same email.

## Development

```sh
python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'
.venv/bin/python -m pytest
npm --prefix web ci && npm --prefix web run build
./scripts/build-decoders.sh     # optional; builds into the git-ignored .vendor/
```

Create an admin with `sentrysdr -c <config> create-admin`. Run with `sentrysdr -c <config> run`.

Tests use fake radio tools, so they need `ffmpeg` but no SDR. Run them on Python 3.11 as well as your own version: Raspberry Pi OS ships 3.11, and some asyncio behavior differs. In app code, use `aio.wait_for`, never `asyncio.wait_for`, which can lose a cancellation on 3.11 (a test enforces this).

To update a Python dependency: upgrade it in the dev venv, run the tests and `pip-audit`, then regenerate `requirements.lock` with only the runtime packages. Check the web interface's with `npm audit --omit=dev`.
