# SentrySDR

SentrySDR is a self-hosted radio monitor for RTL-SDR receivers. It records each transmission as a separate call and gives approved users a PWA for live listening, recordings, schedules, and aircraft and ship maps.

SentrySDR supervises existing tools instead of reimplementing them: `rtl_fm`, `ffmpeg`, `readsb` and `tar1090`, `AIS-catcher`, `dsd-fme`, `acarsdec`, and `dump978-fa` for 978 MHz UAT. It can upload calls to Broadcastify Calls, RDIO Scanner, and ClearCut. It can also share aircraft, ship, and ACARS data with community services.

## Documentation map

Use this map to choose the section that matches your task.

| Reader intent | Section | Use it for |
|---|---|---|
| Learn by doing | [Tutorials](#tutorials) | Install a master or slave and connect the first SDR |
| Complete a task | [How-to guides](#how-to-guides) | Operate storage, publishing, alerts, uploads, and troubleshooting |
| Look up a fact | [Reference](#reference) | Check permissions, settings, ports, limits, and decoder status |
| Understand the design | [Explanation](#explanation) | Learn the architecture, roles, and security model |

## Tutorials

Follow these tutorials to install and connect a working system.

### Requirements

Confirm these prerequisites before you install SentrySDR.

- **System:** Use Debian 12 or newer, or Raspberry Pi OS Bookworm or newer, with systemd. Other Linux systems work, but you MUST install the packages yourself; see the top of `scripts/install.sh`. Use Python 3.11 or newer.
- **Master:** Use any 64-bit machine that stays on. The master holds recordings, so allow about 0.25 MB per minute of recorded audio. It needs Node.js and npm to build the web interface; `scripts/install.sh` installs them.
- **Slave:** Use a Raspberry Pi 3B or newer for one or two SDRs. Each SDR uses one USB port. See [USB connections](#usb-connections) and [USB buffer memory](#usb-buffer-memory).
- **SDRs:** Use RTL-SDR sticks (RTL2832U), each with a unique serial number. Sticks often ship with the same serial. Set each serial with `rtl_eeprom -s <serial>`, one stick plugged in at a time.

### Install the master

Install the master first; it holds the database, recordings, and web interface.

1. Clone the repository:

   ```bash
   git clone <this repository> SentrySDR
   ```

2. Change to the repository directory:

   ```bash
   cd SentrySDR
   ```

3. Install the master:

   ```bash
   sudo ./scripts/install.sh master --with-decoders
   ```

   Leave out `--with-decoders` for voice calls only.

`scripts/install.sh` installs packages, creates the `sentrysdr` user, and copies the application to `/opt/sentrysdr`. It installs the exact tested Python packages from `requirements.lock`, builds the web interface, and installs the systemd service. It does not start anything. `--with-decoders` also builds `readsb`, `tar1090`, `AIS-catcher`, `dsd-fme`, `acarsdec`, and `dump978-fa` into `/opt/sentrysdr/.vendor`. Without those decoders, ADS-B, AIS, digital voice, and ACARS targets show a fault.

1. Find your SDRs:

   ```bash
   sudo -u sentrysdr /opt/sentrysdr/.venv/bin/python -m sentrysdr -c /etc/sentrysdr/sentrysdr.toml list-sdrs
   ```

   The command prints a line to paste into the configuration.

2. Configure the master. Edit `/etc/sentrysdr/sentrysdr.toml`. You MUST set `sdr.serials`, `server.public_url` (the address people will use), `server.timezone`, and `[proxy]`. The [example](config/master.example.toml) explains each setting. See [Publishing the master](#publishing-the-master) for proxy values.

3. Create the first administrator:

   ```bash
   sudo -u sentrysdr /opt/sentrysdr/.venv/bin/python -m sentrysdr -c /etc/sentrysdr/sentrysdr.toml create-admin
   ```

   SentrySDR has no default accounts or passwords. Running the command again for the same email resets that password.

4. Start the service:

   ```bash
   sudo systemctl enable --now sentrysdr
   ```

5. Check the service state:

   ```bash
   systemctl status sentrysdr
   ```

6. Publish the master with a tunnel or reverse proxy. Follow [Publishing the master](#publishing-the-master).

7. Sign in to the web interface.

8. Add each SDR under **Admin > SDR sources**. Select **Detect from the stick** to fill in capabilities.

9. Add targets.

10. Assign targets on the Sources page.

11. Optional: turn off **Let people request accounts** under **Admin > Settings**.

`scripts/install.sh` also blacklists the kernel's DVB-T driver, which would otherwise claim the sticks. It also raises the kernel's [USB buffer memory](#usb-buffer-memory) limit. Reboot once after installing, or unplug and replug the sticks.

### Install a slave

Install a slave to record SDRs on another machine and send data to the master.

1. On the master, open **Admin > Nodes**.
2. Enter a name and select **Create token**. The token is shown once and lasts 24 hours.
3. On the slave, install the slave role:

   ```bash
   sudo ./scripts/install.sh slave --with-decoders
   ```

4. On the slave, find your SDRs with the `list-sdrs` command from [Install the master](#install-the-master).
5. On the slave, edit `/etc/sentrysdr/sentrysdr.toml`. Set `master.url`, `master.enrollment_token`, and `sdr.serials`. Use any address that reaches the master; see the [example](config/slave.example.toml).
6. Start the slave:

   ```bash
   sudo systemctl enable --now sentrysdr
   ```

7. Verify the slave appears as online under **Admin > Nodes**. The slave swaps the token for its own key. You can then remove the token line.
8. On the master, add the slave's SDRs under **Admin > SDR sources**.

Run the same version on the master and every slave. To retire a slave, select **Revoke** under **Admin > Nodes**. The slave disconnects and needs a new token to come back.

Before you rely on the system, read [USB connections](#usb-connections). Read [Storing recordings on another drive](#storing-recordings-on-another-drive) if recordings will not stay on the system disk.

## How-to guides

Use these guides to complete specific operational tasks.

### Upgrading

Upgrade the master and every slave together so their versions match.

1. Change to the repository directory:

   ```bash
   cd SentrySDR
   ```

2. Pull the new code:

   ```bash
   git pull
   ```

3. Run the installer for the machine's role:

   ```bash
   sudo ./scripts/install.sh master
   ```

   Use `slave` on a slave. Add `--with-decoders` to rebuild the decoders too.

4. Restart the service:

   ```bash
   sudo systemctl restart sentrysdr
   ```

Re-running the script keeps the configuration file, database, recordings, and keys. It replaces `/opt/sentrysdr`, so do not keep your own files there. Database changes apply on the first start. Rebuild decoders with `--with-decoders` only when you want newer decoder versions.

You MUST upgrade the master and slaves together. Measuring, detecting, and restarting SDRs on a slave need matching versions. **Admin > Nodes** shows each machine's version and a build ID. The build ID changes with any code change. The page warns when a slave differs from the master.

### Storing recordings on another drive

Set `recordings_dir` in the master's `[storage]` section to move recordings. Slaves only hold calls until the master has them, so the drive belongs on the master.

The service runs as the `sentrysdr` user inside a sandbox. A new location MUST have both file ownership and sandbox access, or the service will not start.

1. Create the directory:

   ```bash
   sudo install -d -o sentrysdr -g sentrysdr -m 750 /media/external/SentrySDR
   ```

2. Give the directory to the service user:

   ```bash
   sudo chown -R sentrysdr:sentrysdr /media/external/SentrySDR
   ```

3. Verify the service user can write:

   ```bash
   sudo -u sentrysdr mkdir -p /media/external/SentrySDR/recordings/.tmp && echo OK
   ```

   Do these steps before the first start. Repeat them if you create or copy anything there as root or your own account.

4. Open the service override:

   ```bash
   sudo systemctl edit sentrysdr
   ```

5. Add the override lines:

   ```ini
   [Unit]
   RequiresMountsFor=/media/external

   [Service]
   ReadWritePaths=/media/external/SentrySDR
   ```

   An override survives re-running `install.sh`. Edits to the unit file itself do not survive.

The error tells you which requirement is missing:

| Error | Cause | Fix |
|---|---|---|
| `Permission denied` | The `sentrysdr` user does not own the folder or cannot reach it | File ownership steps. If it still fails, `namei -l <path>` shows which parent folder blocks it |
| `Read-only file system` | The sandbox blocks the path | Sandbox access steps |

`create-admin` and other shell commands run outside the sandbox. They can work while the service still fails. A traceback from `create-admin` means it stopped before saving anything. Run it again after the fix.

- **Mount it first:** Check with `findmnt -T /media/external`. If it shows `/`, the drive is not mounted, and files would go to the system disk. Mount it by UUID in `/etc/fstab` with `nofail`. With `RequiresMountsFor`, the master will not start without the drive instead of quietly filling the system disk.
- **Use ext4 if you can:** exFAT and NTFS do not store Linux ownership, so `chown` will not work on them. Set the owner when mounting instead with `uid=sentrysdr,gid=sentrysdr,umask=027`. Keep `data_dir` off those filesystems because the database can be unreliable there.
- **Moving existing recordings:** Stop the service, copy them with `sudo rsync -a`, and update `recordings_dir`. SentrySDR stores recordings by relative path, so they keep working.
- **Drive disconnects while running:** Saving and playing recordings fail until the drive returns and the service restarts. Calls recorded in that time may be lost.
- **Back up `data_dir` separately:** Include `secret.key`. Recordings cannot be found without the database.

### Publishing the master

Publish the master through a tunnel or reverse proxy, and set `[proxy]` to match the method.

| Method | Example | Inbound ports |
|---|---|---|
| Cloudflare Tunnel | [cloudflared.example.yml](deploy/cloudflared.example.yml) | None |
| Tailscale | `tailscale serve --bg 8642`, and add the `https://….ts.net` address to `extra_origins` | None on the public internet |
| Caddy | [Caddyfile.example](deploy/Caddyfile.example) | 80, 443 |
| nginx | [nginx.example.conf](deploy/nginx.example.conf) | 80, 443 |
| Cloudflare Tunnel, then nginx on another machine | [nginx-tunnel.example.conf](deploy/nginx-tunnel.example.conf) | 8642, from your network only |

**Set `[proxy]` to match your method.** Bans, rate limits, and audit logs need the real client address. With `[proxy]` unset, every visitor appears to come from the proxy's address. The sign-in rate limit is then shared by everyone.

[nftables.example.conf](deploy/nftables.example.conf) is a default-deny firewall. Review it before loading it.

#### Using a local IP address

A tunnel or proxy is the better choice. You MAY open the master directly at `http://<ip>:8642` from your own network instead.

```toml
[server]
bind_host = "0.0.0.0"
local_access = true
```

- **Who can connect:** Only private, link-local, loopback, and Tailscale addresses, plus anything in `trusted_proxies`. Other addresses get a 403. Everyone still has to sign in.
- **Which addresses work:** Any private or Tailscale IP of the machine works with no further setup. To use a name such as `minipc.lan`, add `http://minipc.lan:8642` to `extra_origins`.
- **What you give up:** Plain HTTP is not encrypted. Anyone on your network who can see traffic can read passwords and session cookies. Do not use it on a shared network. Never forward the port from the internet. Browsers also will not install the PWA without HTTPS; the site itself still works.
- **Slaves:** A slave can use `http://<ip>:8642` as `master.url`. Its enrollment token and device key travel unencrypted unless the address is on Tailscale or another VPN.
- **`allow_public_bind`:** Setting this turns off the address restriction. Leave it off.

This mode can run alongside a proxy. Requests through the proxy still get Secure cookies. Requests through the local address do not.

### USB connections

Use the computer's own ports or a powered USB 2.0 hub with one hub between the computer and the stick.

> **Warning:** Avoid USB 3.0 hubs and stacked hubs. Use the computer's own ports or a powered USB 2.0 hub, with one hub between the computer and the stick.

RTL-SDRs are USB 2.0 devices. A bad connection can look like a radio problem. With three sticks behind a powered USB 3.0 hub and two further hub levels, we saw:

- failed USB resets and a stick dropping off the bus
- `rtl_fm` taking about 4 seconds to start instead of about 1 second, or failing with `Failed to set center freq`
- `rtl_fm` not responding when told to stop
- noise readings around 35 dB too high, which would suggest a squelch that misses real calls

The noise reading lined up with the reset errors, but we could not reproduce it. The same sticks ran with no USB errors when plugged straight into the computer. We did not separate USB 3.0 from the stacked hubs as the cause, so avoid both. Short extension cables were fine.

Check for USB trouble on any machine, including a slave:

```bash
journalctl -k | grep -i -E "cannot reset|not accepting address|descriptor read"
```

Any matching line means the connection needs attention. Fix it before you measure noise or trust a squelch setting. `USB disconnect` alone is normal when you unplug something.

Sticks that open at the same moment compete on the USB bus. In testing, four sticks opening together on each of three hubs took up to 4.8 seconds instead of 1.2 seconds. They showed USB timeouts and hub port resets. Opening one at a time never showed those errors. Each machine therefore starts its SDRs 1.5 seconds apart. This covers service start, slave reconnect, and a stick being plugged back in. A machine with 8 SDRs takes about 12 seconds to have all SDRs running. Restarting one SDR waits only if another SDR on that machine started in the last 1.5 seconds.

A stick that was last closed uncleanly can show USB errors and then send nothing. This can happen when a tool was killed. When an SDR shows USB errors as it starts, SentrySDR restarts it once so it opens cleanly. The Sources page notes the time. If the error happens again within a minute, SentrySDR leaves it running with the note. Frequent errors point to the hub or cable.

If you unplug a stick, its source shows **SDR disconnected** within a few seconds. It starts again by itself within a few seconds after you plug it back in. This works for every target type, including decoders that hang instead of quitting when their stick disappears. Each running SDR checks every 3 seconds that its stick is still on the USB bus. It uses the kernel's device list, which opens nothing. Other SDRs keep running, and a call in progress is saved.

If an SDR still seems stuck, administrators have two buttons:

- **Restart** stops one SDR's tool and starts it again. Use it under **Admin > SDR sources**, or on the Sources page next to an SDR with a fault. Other SDRs are not affected.
- **Restart service** restarts a machine under **Admin > Nodes** for the master or a slave. Every SDR on it stops for about 10 seconds, and calls in progress are saved. systemd then starts the service again (`Restart=always` in the service file). Use this only under systemd; run by hand, the service just stops.

Both actions work on slaves. They need the slave online and running this version. SentrySDR records both actions in the audit log.

A stick that stays connected but stops working may not show a fault. It looks the same as a closed squelch. Try **Restart** first.

#### USB buffer memory

Raise the kernel USB buffer limit when four or more sticks run on one machine.

Every SDR on a machine shares one kernel limit on USB buffer memory, `usbfs_memory_mb`. The default is 16 MB, and each running stick uses about 4 MB. With four or more sticks, the last tool to start cannot get its buffers. It stops at once even though the stick and USB connection are fine. The kernel log shows nothing. SentrySDR recognizes this and reports **couldn't get USB buffer memory** on the source. Older versions showed `RTLSDR: lost device` from AIS-catcher, or a bare "exited" from other tools. Moving the target to another stick does not help because the limit applies to the whole machine.

`scripts/install.sh` raises the limit to 256 MB now and at every boot with [`deploy/sentrysdr-usbfs.conf`](deploy/sentrysdr-usbfs.conf). On a machine installed before that, or a slave you set up by hand:

```bash
cat /sys/module/usbcore/parameters/usbfs_memory_mb          # 16 is the default
sudo install -m 0644 deploy/sentrysdr-usbfs.conf /etc/tmpfiles.d/
sudo systemd-tmpfiles --create /etc/tmpfiles.d/sentrysdr-usbfs.conf
```

Then press **Restart** on the SDR that was failing. The file sets the limit to exactly 256 MB. If you set it higher, or set 0 for no limit, edit the file first.

All sticks on one USB 2.0 bus also share its 480 Mbit/s. A USB 3.0 port does not help. USB 2.0 devices run on the computer's USB 2.0 bus wherever they are plugged in. `lsusb -t` shows which bus each stick uses. Around eight sticks at ADS-B and AIS sample rates is close to the practical limit of one bus. Add a second USB controller past that point.

When a tool stops for any other reason, the fault shows its last few lines of output, newest last. The journal has the same lines in its "restarting" entry.

### Listening

Use the Sources, Recordings, and Scanner pages to listen live and play new calls.

- **Live:** Select **Listen** on the Sources page to play an SDR as it hears it.
- **Autoplay:** Tick **Autoplay new calls** on the Recordings page, or in an SDR's **Calls** list on the Sources page. Each new call plays once it finishes, one after another. On the Recordings page, autoplay follows the current search. Untick it or leave the page to stop.
- **Scanner:** The Scanner page plays new calls from the channels you tick, like a scanner. **Hold** stays on the channel that is playing. **Skip** moves to the next call. **Just played** lists the last ten. Your browser remembers your channels.
- **Tone chips:** A call on a target with tone squelch or tone-outs shows what it carried as a chip. The chip shows its CTCSS tone, DCS code, or matched tone-out name. Select a chip to filter the list to calls carrying that tone.

SentrySDR plays only calls that finish after you start, never a backlog. Browsers play sound only after a click on the page. Autoplay starts from the tick or **Start scanning**. If a browser still blocks sound, select **Play** once.

### Map

The Maps page merges aircraft from every ADS-B receiver and ships from every AIS receiver.

- **Receiver:** The info box for an aircraft or ship names the SDR that supplied its data.
- **1090 and 978:** Aircraft heard over 978 MHz UAT are green. Aircraft heard over 1090 MHz ADS-B are blue. A legend above the map shows which is which.
- **Trails:** A line behind each aircraft shows its last 10 minutes.
- **Receivers:** Give an SDR a location under **Admin > SDR sources**. Set latitude, longitude, and optionally antenna height. The SDR shows as a square. Anyone who can see maps sees where it is.
- **Coverage:** For each located ADS-B receiver, an outline follows the farthest aircraft heard in each 10° direction. SentrySDR ignores positions over 450 km away as bad decodes. Coverage is saved across restarts and starts again if the receiver moves.
- **Links:** An aircraft's info box links to its ACARS messages. Alerts and ACARS messages link back to the map with a tracked aircraft or ship selected.

You can turn trails and coverage off above the map.

### Aircraft and ship emergencies

SentrySDR watches ADS-B and AIS data from every receiver, including slaves, for emergencies.

SentrySDR draws an aircraft or ship in an emergency larger and in red on the map. Its label always shows; other targets stay blue, or green for 978 MHz UAT. The emergency also appears in a banner above the map.

| Kind | What SentrySDR watches for |
|---|---|
| Aircraft | Squawk 7700 (general emergency), 7600 (radio failure), and 7500 (unlawful interference). Also the separate emergency status newer transponders send: general, medical (lifeguard), minimum fuel, no radio, unlawful interference, and downed |
| Ships | AIS search-and-rescue transmitters (AIS-SART, MMSI 970...), man-overboard beacons (972...), EPIRBs (974...), and the aground and not-under-command navigation statuses |

- **No false alarms from one bad decode:** An aircraft MUST show a squawk or status for 10 seconds. It MUST appear in at least 3 updates before it counts. AIS messages carry a checksum, and these values are set on purpose, so AIS values count at once.
- **One event per emergency:** SentrySDR keeps one event however many receivers hear it, until it has not been seen for 5 minutes. If it starts again after that, it becomes a new event. A restart carries on the same event instead of alerting again.
- **The record:** **Alerts > Emergencies** lists every recorded event. It shows the flight or ship name, registration or callsign, and ICAO address or MMSI. It also shows start and end times, last position and altitude, and distance from the SDR that heard it first. Events are kept as long as ACARS messages. Anyone with the Maps permission can see them.
- **Trigger codes and map links:** Alert cards show the raw trigger code, such as `adsb_downed` or `squawk_7700`. A name or ICAO/MMSI links to the map only while that target is still tracked with a position.
- **Your alerts:** Under **Alerts > Keywords and email**, choose which kinds appear under **New alerts**. Choose a distance of 25, 50, 100, or 200 km from the SDR that heard it, or anywhere. Distance needs that SDR's location. An SDR without a location always counts. By default, everything is chosen except aground and not under command, which ships often leave set by mistake.
- **Email:** Tick **Email me about these straight away** with email alerts turned on. See [Email alerts](#email-alerts). SentrySDR emails an emergency at once, even inside your gap between emails, with anything else waiting. The subject starts with EMERGENCY. It still counts toward the daily limit.

A 7500 squawk is very rarely a real hijacking. It is usually a mis-set transponder, corrected within a minute or two. AIS navigation statuses need slaves upgraded to this version. AIS beacons and all aircraft emergencies work with slaves as they are.

### Keyword alerts

Each user keeps private words and phrases under **Alerts > Keywords and email** to watch call transcripts, ACARS messages, or both.

Matching ignores case and takes whole words. "fire" matches "Fire!" but not "firefighter". A phrase matches across a line break. Only you see your keywords.

- **Alerts:** The menu shows how many new calls and messages matched since you last looked. This includes a call whose transcript arrived later. The **Alerts** page lists them. **Mark all seen** clears the count.
- **Important:** Matching calls and messages are outlined in red with the words they matched. **Important only** on the Recordings and Messages pages shows just those. Anyone with the Protect permission can also **Mark important** by hand. Everyone then sees the call as important, and automatic deletion is blocked.
- **Email:** See [Email alerts](#email-alerts).

### Email alerts

Each user sets up email alerts under **Alerts > Keywords and email**. SentrySDR sends alerts only to that user's own account address. Nobody else sees what you watch for.

These sources can send an email:

- **Keywords** ticked **Email**. A call matches once its ClearCut transcript arrives, so the email comes then, not when the call ends.
- **Channels:** Every call on a target you pick, with or without a transcript.
- **Aircraft:** Every ACARS message from a registration or flight, typed as the Messages page shows it (N123UA, UA0123).
- **Marked important**, if you tick it: A call or message someone marks important by hand.
- **Aircraft and ship emergencies**, if you tick it: See [Aircraft and ship emergencies](#aircraft-and-ship-emergencies). These go at once.

You receive only what your permissions let you see. Calls need **Play recordings**, and ACARS needs **Maps**. Losing a permission stops those emails. SentrySDR does not send anything from before you turned emails on.

**Confirming your address.** Turning emails on sends a confirmation link to your address for 24 hours. SentrySDR sends nothing else until you open it. Changing your email address under **My account** needs a new confirmation, and old links stop working. Each user gets at most 3 confirmation emails an hour.

**How often.** SentrySDR emails the first alert at once. After that, you get at most one email every 5, 15, or 60 minutes, as you choose. Each email contains everything since the last one, up to 25 items, and a link to the Alerts page for the rest. The server also caps alert emails per person per day (50 by default). The last email says when the cap is reached.

**What's in an email.** Each call or message includes the channel or flight, the time in the master's time zone, and why it matched. It also includes the transcript or message text and a link straight to it in SentrySDR. Opening the call still needs sign-in. The audio stays on your server.

**Turning them off.** Untick **Email me alerts**, or use the link at the bottom of any email. That link opens a page with a button instead of turning emails off at once, because mail scanners open every link in an email. Mail apps that offer one-click unsubscribe (Gmail, Outlook, Apple Mail) turn them off directly. Your keywords and watches stay either way.

**Watches follow the target.** A channel watch is on the target, not the SDR. Renaming the target, changing its frequency, moving it to another SDR, or removing the SDR keeps the watch. Deleting the target removes the watch with it.

#### Setting up email (admins)

Give SentrySDR an SMTP server under **Admin > Email**. SentrySDR does not run its own mail server.

| Setting | Notes |
|---|---|
| Send alert emails | The switch for everyone. Off by default |
| Most emails per person per day | 1 to 1000. Confirmation emails do not count |
| Server, Encryption, Port | STARTTLS on 587 or TLS on 465. Certificates are checked. **None** is allowed only for a mail server on the same machine (localhost), so a password never crosses the network unencrypted |
| Username, Password | The password is stored encrypted with `secret.key` and never shown again. For Gmail or Outlook, make an app password |
| From | An address the server may send as, like `SentrySDR <alerts@example.com>`. Mail from an address the server does not own is often refused or marked as spam |

**Send me a test email** sends to your own address with the saved settings. If the mail server starts refusing alerts, admins and operators see a warning. SentrySDR waits 5 minutes before trying again; nothing is lost. Waiting alerts go once the server works.

### Schedules

A schedule on the Schedule page puts an SDR on a target for a while. Schedules repeat every week on chosen days and times, or run once between two dates and times. A one-off example is 9:00 to 11:00 on 22 November.

One-off schedules can last up to 31 days and stay listed as finished afterwards. Times use the master's time zone (`server.timezone`), not the browser's time zone.

When a schedule ends, it does one of two things:

- **Goes back:** The SDR returns to its normal assignment, or to nothing if it had none. This is the default.
- **Keeps this target:** The schedule's target becomes the SDR's normal assignment, even if it had none before.

Keeping happens only when the time runs out, not when someone turns the schedule off early. It still happens if the service was down at the end time, once the service returns. If an administrator has locked the SDR's assignment since, SentrySDR leaves it alone and writes to the audit log.

If two schedules overlap on one SDR, the one created first wins. On a [multi-channel SDR](#multi-channel-sdrs), a schedule can instead add its target as one more channel for its window.

### Antennas

Describe each antenna under **Admin > Antennas** with its name, type, length, and frequency ranges.

Use **+ Add** for each band. A dual-band antenna gets two ranges. Then choose the antenna on each SDR under **Admin > SDR sources**. One antenna can feed several SDRs, for example through a splitter.

Rate each range **Ideal**, **Usable**, or **Deaf**. Ranges can overlap, and the best rating covering a frequency counts. With 100 to 200 MHz Ideal and 80 to 220 MHz Usable, 110 MHz is Ideal and 205 MHz is Usable. A Deaf range matters only where no Ideal or Usable range covers the frequency. Ranges saved before ratings existed count as Ideal.

A target's frequency rates on an SDR's antenna as follows:

- **Ideal:** SentrySDR says nothing.
- **Usable:** The target pickers mark it **(antenna usable)**. Assigning or scheduling it adds a note.
- **Deaf, or outside every range:** The pickers mark it **(may not suit)**. Choosing it explains why. Assigning or scheduling it shows a warning.

You can still assign any target because an antenna often hears more than its rated bands. SentrySDR does not check an antenna with no ranges. Removing an antenna leaves its SDRs with none set.

On first start, SentrySDR turns an older database's antenna type and frequency range on each source into antennas. Sources with the same type and range share one antenna.

### Stick capabilities

Under **Admin > SDR sources**, each SDR records what it can do: its tuner, frequency range, gain steps, and uses.

**Detect from the stick** reads the tuner and gain steps from the stick itself, on the master or a slave. It fills in that tuner's usual range. It pauses the stick for a few seconds and saves nothing until you select **Save**. You can edit every field by hand.

- A target outside the stick's range, or of a kind the stick is not ticked for, shows **(may not suit)** in the target pickers. Assigning or scheduling it shows a warning, but the target still runs. SentrySDR checks analog voice, digital voice, ADS-B, AIS, and ACARS. Broadcast FM also counts for WFM targets.
- The sticks support only their own gain steps. SentrySDR rounds any value in between to the nearest step. Once a stick's steps are known, its gain boxes list those steps plus AGC, and other values are refused. A gain saved before the steps were known stays until changed. The UI shows the step it really gets. Detect moves the gain to the nearest step.
- Without steps, such as before Detect or when another program holds the stick, the gain box takes any number.
- SentrySDR does not check anything left blank. The description shows on the Sources page under the SDR's name.

### ACARS

ACARS is the short text messages aircraft send on VHF. An ACARS target lists the channels to decode.

**North America** and **Europe** fill in the usual channels. **+ Add** adds others. One stick decodes all of a target's channels at once with `acarsdec`, so they MUST fit within 2 MHz. North America's fifth channel, 129.125 MHz, does not fit with the other four. Give it its own target and stick. Gain matters: `acarsdec`'s AGC usually sits at maximum, so set a fixed gain on the stick.

Messages appear on the **Messages** page, newest first, and update by themselves. Search by flight, registration, label, or text. Choose **Oldest first**, or narrow the list to a date range. **Clear** returns to the full list, newest first, including from a link to one aircraft's messages. Recordings has the same order and Clear behavior. Both pages, like Emergencies, have Newer and Older above the list and below it. New messages and calls appear by themselves only on the first page, newest first.

Messages with no text, mostly link checks, are hidden unless you tick **Show messages with no text**. On the ADS-B map, an aircraft links to its ACARS messages by registration. The link shows a count for messages in the last hour. Messages from an actively tracked aircraft link back to the map with that aircraft selected. SentrySDR matches them by registration or flight number.

An aircraft registration opens the aircraft's record in a new tab. For a US N-number, the page links to the FAA registry with FlightAware beside it. For other countries, it links to FlightAware. Registrations come from `tar1090`'s aircraft database, so they show only when `tar1090` is installed. If two sticks hear the same message, SentrySDR keeps it once.

To feed [airframes.io](https://airframes.io), set a **Station ID** under **Admin > Uploads and feeds**. An example is `KE-KSEA-ACARS`: your initials, the nearest airport's ICAO code, then ACARS. Then tick **Feed messages to airframes.io** on the target. No account is needed. SentrySDR keeps messages for 30 days by default; set this under **Admin > Settings**. Messages from a slave are lost while its link to the master is down.

`acarsdec` needs cJSON to build. Install `libcjson-dev` on Debian and Raspberry Pi OS; `install.sh --with-decoders` installs it.

### Sharing ADS-B and AIS

Turn sharing on per target on the Targets page.

Sharing runs wherever the target runs, on the master or a slave. It stops when the SDR moves to another target. A slave whose link to the master drops keeps sharing for its last assignment.

**ADS-B aggregators:** Tick ADS-B Exchange, airplanes.live, adsb.lol, or adsb.fi under **Aggregators** in the Sharing box of an ADS-B target. `readsb` connects out to each service using the addresses from that service's own setup script. No account or sign-up is needed.

Each SDR has its own random feeder ID, which the services use to tell feeders apart. Admins can see it by editing the SDR under **Admin > SDR sources** for feeder stats pages that ask for it. Keep it private: anyone with it could feed data as that receiver. The Sources page shows whether each service is connected and checks every 10 seconds. To confirm data is arriving, use the feeder check on each service's website. It finds your feed by your public IP address.

**FlightRadar24 and FlightAware** need their own programs, `fr24feed` and `piaware`, installed on the machine with the ADS-B stick. That machine can be the master or a slave. Tick **Offer data to fr24feed or piaware** on the ADS-B target and choose a port; 30005 is the usual one. SentrySDR then offers Beast data on `127.0.0.1` only. The Sources page shows how many programs are reading it.

- **FlightAware:** Install the `piaware` package with FlightAware's instructions. Run `sudo piaware-config receiver-type other`, `sudo piaware-config receiver-host 127.0.0.1`, and `sudo piaware-config receiver-port 30005`. Restart `piaware`. Claim the feeder on FlightAware's site.
- **FlightRadar24:** Install `fr24feed` with FlightRadar24's instructions. In its sign-up, choose a Beast receiver over TCP (network), host `127.0.0.1`, port `30005`.
- **Do not let either program install its own decoder:** `dump1090-fa`, or a dump1090 that `fr24feed` sets up, would open an RTL-SDR itself. It would take a stick from SentrySDR. Stop and disable it if it is installed.
- **MLAT:** SentrySDR does not set up MLAT. Both programs do their own MLAT if you give them your antenna's location.
- **Program lifetime:** The programs keep running when the SDR moves to another target and reconnect when it returns. SentrySDR does not start or stop them.
- **Ports:** Each ADS-B target on one machine needs its own port. If two running targets share one port, the second cannot open it and shows a fault on the Sources page.

**AIS:** Configure sharing on an AIS target as follows:

- **aiscatcher.org:** Tick **Share with the aiscatcher.org community feed**. SentrySDR sends it without a station key, so it is not linked to an aiscatcher.org account.
- **MarineTraffic, AISHub, and VesselFinder:** Register a station with the service first. Each service gives you a UDP host and port. Tick **Send to** for that service and enter both values. You can set up to six destinations per target.
- **Delivery checks:** UDP cannot confirm delivery, so the Sources page only lists where data is being sent. Check the service's station page to confirm it is arriving.

### Web tuner

Tune an SDR from the browser like GQRX. The tuner provides a spectrum, waterfall, any center frequency the stick can reach, and your own channel with its own mode. It works the same for an SDR on a slave, through the master.

1. Under **Targets**, add a target of type **Tuner**. Its frequency is only where the SDR starts.
2. Assign it to an SDR on the **Sources** page. SentrySDR records nothing while an SDR is a tuner.
3. Open it from **Tuner** in the menu, or select **Open tuner** next to that SDR on Sources. Each tuner opens in its own tab. You can also open a [multi-channel SDR](#multi-channel-sdrs) while it records; that view is read-only.

A tuner opens in its own window, laid out like GQRX for a desktop screen. Your channel's frequency is across the top, the spectrum and waterfall fill the left, and tabs sit on the right. The tuner is not made for a phone held upright.

- **Frequency readout:** Hover over a digit and use the mouse wheel or up and down keys to step it. You can also click a digit's top or bottom half. Typing a number over a digit replaces it. **Go to MHz** and **Go** take a frequency typed in full. For the owner, the readout is what they hear, and tuning past the edge of the span moves the SDR to follow. For anyone else, it is their own channel, which never moves the SDR.
- **Spectrum and waterfall:** Click to tune there in the step you choose. Drag the shaded channel to move it, or drag its edge to change the filter. The mouse wheel steps up and down. Hovering shows the frequency and level under the pointer.
- **Receiver:** Set mode (NFM, AM, WFM mono, WFM stereo, USB, LSB, CW), filter width, step, squelch, volume, and the signal meter. WFM stereo also shows the station's RDS name and text. Press **Start audio** first; browsers do not play sound until you press something.
- **Morse:** CW mode decodes what you hear. NFM and AM can decode a Morse ID sent as a tone, such as a repeater identifying itself or an airport VOR's ident. Tick **Decode** under Morse. The text, speed in WPM, and tone pitch show under the signal meter. The decoder learns speed as it goes, so the first letter or two may change once it has. Steady machine-sent Morse decodes well down to a weak signal. Hand-sent Morse with uneven timing, fading, or another signal within the filter brings mistakes, as with any decoder. In NFM and AM, the decoder waits for one steady tone, so speech is not decoded as Morse. Most CW is on HF below 30 MHz. The tuner can reach it only with a stick that tunes there itself, such as an RTL-SDR Blog V4, and an HF antenna.
- **SDR:** This tab is only for the tuner's owner and is marked as changing the SDR for everyone. It sets center frequency, sample rate (the width of the span, 0.25 to 2.4 MHz), gain, and tuner handover. Type any frequency the stick can tune; there are no bands to set up first. Moving the center moves your channel with it, as in GQRX.
- **FFT:** Set the waterfall's range, how much of the height the spectrum takes, and how much the spectrum line is averaged. These change only what you see. Until you set the range, SentrySDR chooses it from the first second of signal.
- **Bookmarks:** Bookmarks are yours and stay with your account on the master, so they are the same on every SDR and machine. As in GQRX, a bookmark can be in several folders. Each folder has a color, and you tick the folders to show. Bookmarks in them also appear as labels across the top of the spectrum; clicking one tunes there. Right-click a bookmark or folder, or use its **…** button, to edit, rename, or remove it. **Add a bookmark** starts with your channel's frequency and mode. Choosing a bookmark outside the span moves the span there if you own the tuner. **Import and export** read and write SentrySDR's own JSON, GQRX's `bookmarks.csv` (including tags and colors), and SDR++'s frequency manager lists. GQRX and SDR++ keep less data, so a round trip through them can lose notes or turn a mode into its nearest equivalent.

**One owner at a time:** Up to 8 people can be on a tuner at once. One of them owns it: its center frequency, sample rate, and gain. Nobody owns a tuner until someone with the **Web tuner** permission presses **Take the tuner**. The owner keeps it until they press **Release** or close the window. They can also hand it over under **SDR** to someone else on it who has that permission. Ownership is not passed on by itself. An admin can **Take it over** from anyone. Everyone else sees no SDR controls: they pick their own frequency, mode, and filter inside the span, and hear only their own channel.

**Who can use it:** Listening on a tuner needs **Listen live**. Owning one needs **Web tuner**. Admins and operators have **Web tuner**, and an admin can give it to anyone under **Admin > Users**. SentrySDR records opening a tuner in the audit log. An open tuner checks every 15 seconds that its user is still signed in and allowed, and that the SDR is still a tuner.

**What it costs:** The SDR's own machine does the work and sends the browser only waterfall rows and compressed audio. That is about 0.1 Mbit/s of waterfall plus 0.1 to 0.5 Mbit/s of audio, depending on the mode. On a desktop computer, a tuner takes about 5% of one core. Each extra listener takes well under 1%, and WFM stereo takes about 5% more. A Raspberry Pi 4 is roughly 5 to 8 times slower per core. Allow a quarter to a third of a core per tuner, more with stereo. While nobody has a tuner open, it reads the stick and does nothing else.

**numpy:** The tuner needs `numpy`, which `install.sh` installs from a prebuilt package. There is no package for 32-bit Raspberry Pi OS. On that system, the install continues without `numpy`, and a tuner target shows a fault saying so. Everything else works. Use 64-bit Raspberry Pi OS for a slave that should run a tuner.

**How it's kept private:** The tuner runs `rtl_tcp` bound to `127.0.0.1` on a private port, with SentrySDR as its only client. Unlike an [rtl_tcp target](#rtl_tcp-using-an-sdr-from-gqrx-or-sdr), nothing on the network can connect to the stick. Browsers reach it only through the master, over a websocket signed in like the rest of the site. The websocket opens only for a page on this site's own address, so another site cannot open one using your sign-in.

### rtl_tcp: using an SDR from GQRX or SDR++

An **rtl_tcp** target hands an SDR to `rtl_tcp` so a program such as GQRX or SDR++ can use it over the network. Nothing is recorded while it does. Each SDR has its own port, so several can serve `rtl_tcp` at once on the master and on any slave.

> **Warning:** `rtl_tcp` has no password or encryption. Anyone who can reach its port can take over the stick and pull its raw samples. Expose it only on networks you trust.

1. **Choose the address** on each machine that will serve `rtl_tcp`. In `/etc/sentrysdr/sentrysdr.toml` under `[rtl_tcp]`, set `bind` to that machine's LAN or Tailscale address. Restart the service. The default, `127.0.0.1`, accepts connections only from the machine itself, for example through an SSH tunnel. Listening on every interface (`0.0.0.0`) or a public address is refused unless you also set `allow_public = true`. This setting is in the configuration file, not the web interface. Not even an administrator account can open a stick to the internet.
2. **Check the port** under **Admin > SDR sources**. Each SDR gets one automatically, starting at 1234 and unique per machine. If the machine has a firewall, allow that port from your network; see [nftables.example.conf](deploy/nftables.example.conf).
3. **Make a target** on the Targets page with type **rtl_tcp** and a starting frequency.
4. **Assign it** to the SDR on the Sources page, or schedule it. The SDR's status then shows the address to use, such as `192.168.1.20:1234`, and whether a program is connected.
5. **In GQRX**, choose device *Other* and paste the device string the SDR's status shows, such as `rtl_tcp=192.168.1.20:1234,buffers=16,psize=16384`. The buffer settings help over a network. In SDR++, choose the RTL-TCP source and enter the address and port.

- Only administrators can create, assign, or schedule `rtl_tcp` targets. Operators see them and can still move an SDR onto another target, which closes the port.
- `rtl_tcp` serves one program at a time. The program sets the frequency, gain, and sample rate itself.
- The stream is about 2 to 5 MB/s, depending on the sample rate. That is fine on a local network but slow or costly over a mobile or metered link.
- A slave's `rtl_tcp` is reached directly at the slave, not through the master. The device running GQRX needs a route to the slave, such as the same network or Tailscale.

### Multi-channel SDRs

An SDR picks up a slice of radio about 2 MHz wide. Normally it records one channel from it with `rtl_fm`. **Multi-channel** records several NFM, FM, and AM targets from the same slice at once, each as its own channel. Each channel has its own squelch, calls, uploads, and live audio.

On the Sources page, open **Change assignment** and choose **Multi-channel**. Then add channels. **Also fits** lists the targets that would fit alongside the ones already there, nearest first. SentrySDR refuses a target that does not fit and gives the reason. **Single channel** returns to `rtl_fm` and keeps the first channel. Single channel is the tested path, so use it when one channel is all an SDR needs.

- **Fitting:** Every channel MUST sit within about 2 MHz of the others. SentrySDR picks the centre and sample rate itself. It chooses the lowest rate that fits to save CPU, with no channel on the stick's centre spike or near the edges of the span. Tuned to shows what it chose.
- **One gain for the SDR:** All channels share the SDR's gain, set under **Admin > SDR sources**. A very strong channel can drown weak ones next to it; lower the gain or move one to another stick. Each channel keeps its own squelch from its target or a [squelch profile](#tuning-call-detection). A profile's gain applies only on a single-channel SDR.
- **Measuring:** **Measure noise** on a running channel reads it from the live stream for 10 seconds at the SDR's gain. It does not pause the other channels.
- **Uploads:** Uploads are per call. Each channel goes to its own target's Broadcastify Calls, ClearCut, and RDIO settings, as if it had its own SDR.
- **Changing the set:** Adding or removing a channel, or changing the gain, briefly restarts the SDR. A call in progress on another channel ends and is saved. Changing a channel's squelch or volume does not restart the SDR.
- **Schedules:** A schedule on a multi-channel SDR either **takes over the SDR**, as on any SDR, or **adds as a channel**. An add schedule joins its target to the channels for the window while they continue. An add schedule that does not fit at the time takes the SDR over instead. Saving it warns if that is how it stands. After a takeover, every channel comes back. A schedule set to keep its target adds it as one more channel when it ends, if it fits. If it does not fit, SentrySDR skips it and the audit log says why.
- **Locks:** Locks cover every channel.
- **The web tuner:** You can open a multi-channel SDR while it records with **View in tuner** on the Sources page. The tuner shows its waterfall with recorded channels labelled in red, and your own channel anywhere inside its span. The view is read-only: nobody can take it or move it, and recording continues. The waterfall costs CPU only while someone has it open.
- **Only NFM, FM, and AM:** Digital voice, ADS-B, AIS, ACARS, `rtl_tcp`, and the web tuner still take the whole stick.

**How many channels:** Each SDR can record up to 8 channels at once. An administrator can set a number under **Admin > SDR sources**, up to 16. **Check this machine** times the DSP on the machine the SDR is plugged into. It tests a typical span and the widest span, allowing about 3 times the DSP's own time for the rest of recording. It recommends how many channels keep it under half of real time. The check needs no stick, so nothing pauses.

The check is cursory. The Sources page shows each audio SDR's **processing load**: how long SentrySDR's processing takes compared with the audio or radio it covers. Single-channel sources measure their audio processing after `rtl_fm`; multi-channel sources measure their DSP. The SDR and encoder tools' own CPU is not included. It warns past 70%. Over 100%, the SDR would fall behind and drop audio. As a guide, 14 channels on one stick took about 14% on a desktop. A Raspberry Pi 4 is roughly 5 to 8 times slower per core.

Multi-channel uses the same DSP as the [web tuner](#web-tuner), so it needs `numpy` and is not available on 32-bit Raspberry Pi OS. Its recordings come from that DSP rather than `rtl_fm`. It has been tested on air with NFM on an R820T.

### Tuning call detection

Choose the correct FM mode and set a squelch that separates calls from noise.

**Narrowband or wideband FM:** Choose NFM for 12.5 kHz channels. All public safety and business radio from 150 to 174 and 421 to 512 MHz uses 12.5 kHz channels since 2013. Choose FM for 25 kHz channels with 5 kHz deviation: ham repeaters, low band (25 to 50 MHz), and some older systems. Low band was never narrowbanded. RadioReference lists these as FMN and FM. Wideband FM through NFM sounds loud and distorted on peaks. Narrowband through FM sounds quiet.

A call is whatever passes the target's **squelch**, in dB. If the squelch is below the noise, it never closes. You then get back-to-back `max_call_seconds` recordings of static. After 10 minutes open, the Sources page shows a warning. Leave the squelch empty to record continuously, split into `max_call_seconds` pieces.

The noise level changes with stick, frequency, mode, gain, and antenna. One number does not suit every target. On an R828D stick with AGC, for example, noise read about −39 dB at 444.85 MHz but about −20 dB at 154 MHz.

**Squelch uses the web tuner's scale:** A channel's power is in dB against the stick's full scale, the number on the tuner's signal meter. You can find a level in the [web tuner](#web-tuner) and type it into a target or profile. Two rules keep the numbers comparable:

- **Use the same stick and gain:** Gain moves the noise and signal together. A level found at 30 dB of gain does not suit 40 dB or AGC.
- **Allow a dB or two for noise:** The recorder hears a slightly wider channel than the tuner's filter. It uses about 16 kHz for narrowband FM, 24 kHz for wideband FM, and 16 kHz for AM. Against the tuner set to 12.5, 16, and 10 kHz, it reads noise about 1, 2, and 2 dB higher. A steady signal reads the same in both.

The recorder cannot use a squelch below about −75 dB for NFM and AM or −72 dB for wideband FM. The floors are −66 dB for digital voice and −55 dB for WFM. Anything lower acts like that floor. The floor is still far below any stick's noise.

SentrySDR converts squelch numbers from older versions to dB when you upgrade.

**Squelch profiles** hold this per stick and target. On the Sources page, open **Squelch profiles** on an SDR. Choose a target and gain, and select **Measure noise** while the channel is quiet. Measuring works for SDRs on slaves too and pauses that SDR for about 10 seconds. It suggests a squelch 6 dB above the quiet end of the noise. Save the suggestion, then raise it if noise still records or lower it if weak calls are missed.

- A profile replaces the target's squelch and the source's gain when that target runs on that SDR. Other SDRs and targets keep their own settings.
- Changing a target's frequency or mode removes its profiles because the readings no longer apply.
- Saving a profile applies straight away if that target is running.
- Measuring and saving need the `assign` permission. If the SDR's assignment is locked, only an administrator can do either.
- Master and slaves MUST run the same version for measuring to work on a slave.

A new source's gain box starts at 40.2 dB. Leave it empty for automatic gain (AGC). `0` is a real 0 dB, not automatic, and may miss most calls. Existing sources keep their setting.

Noise also changes with how a stick is connected and rises when other sticks run nearby. Measure each SDR in its final position with the others running. Measure again if it records noise by itself.

With nothing else running, this command takes the same reading from the terminal:

```bash
sentrysdr measure --serial <serial> --mhz 444.85 --mode nfm
```

### Uploads

Set server URLs and keys in **Admin > Uploads and feeds**. Then turn uploads on per target in the Uploads box on the Targets page. Uploads go from the master, including calls recorded on slaves. Failed uploads retry with increasing delays, up to 12 attempts. The result shows on each recording.

A target's **Volume** setting applies to its recordings, uploads, and live audio. It does not affect squelch. Any setting other than 0 dB also removes DC. This stops a tuning offset from clipping the start of a call.

An NFM or FM target's **Filter mode** removes its CTCSS (PL) tone from recordings, uploads, and live audio, as a radio does before its speaker. Without it, the tone (67 to 254 Hz) is heard as a hum under every call. ClearCut's tone decoder can also mistake it for a paging tone.

- **High (300 Hz, steep):** As sharp as a radio's filter. Every standard tone up to 254.1 Hz is at least 50 dB down, and voice from 300 Hz up is untouched.
- **Medium (300 Hz):** A gentler slope. It removes about 46 dB from a 179.9 Hz tone and 0.5 dB from the voice. It removes only about 23 dB from the highest tones (241.8 Hz and up). New targets start with this.
- **Low (250 Hz):** Gentler still, about 20 dB off a 179.9 Hz tone, and little off the highest tones.
- **Off:** Keeps everything, including DCS codes, which also sit below 300 Hz.

New NFM and FM targets start on Medium. Targets from before the setting existed also start on Medium, because de-emphasis would otherwise make their hum louder. The setting applies on single- and multi-channel SDRs, and changing it needs no restart. The web tuner does not use it.

NFM and FM audio is always **de-emphasised**, as on every two-way radio. Transmitters boost treble by 6 dB an octave across the voice band, and receivers cut it back. Without that cut, recordings sound thin and the hiss between words is louder. SentrySDR uses the usual narrowband value, 750 µs (a corner at 212 Hz). It scales this so 700 Hz is unchanged and calls stay about as loud as before. It applies on single- and multi-channel SDRs and in the web tuner. SentrySDR removes DC (a carrier's frequency error) first so it is not lifted too.

De-emphasis also lifts a CTCSS tone by about 9 to 11 dB against the voice. With **Filter mode** off, the hum is louder than it used to be. Leave the tone filter on unless you need what is below 300 Hz.

#### Upload systems

Broadcastify Calls, ClearCut, and RDIO Scanner use the same setup pattern.

1. In **Admin > Uploads and feeds > Upload servers**, enter each service's address once. All systems for that service share the address.
2. Under **Upload systems**, add each system. Enter the service, a name, the service's own ID for it, and its API key. Saved keys are never shown again.
3. On each target, turn on the upload. Choose the system and enter the talkgroup. For Broadcastify, enter the frequency slot.

One SentrySDR can feed several systems on the same service, each with its own key. SentrySDR refuses to remove a system while a target uploads to it.

Before this change, ClearCut and RDIO had one API key each in settings. Each target had the system ID typed in. Upgrading turns each system ID in use into an upload system with the old key. It points those targets at the new system and removes the old keys from settings. A target with a system ID but no saved key ends up with a system marked **no API key**. Its calls are not sent until you add a key.

#### Broadcastify Calls

Broadcastify Calls replaces trunk-recorder's `broadcastify_uploader` for conventional channels. Broadcastify MUST already approve your node: apply at broadcastify.com/apply/calls. Each frequency needs a matching RadioReference entry. See Broadcastify's [upload API](https://support.broadcastify.com/hc/en-us/articles/360049971311-Broadcastify-Calls-Ingest-Upload-API) and [production status page](https://www.broadcastify.com/calls/status/).

- **Keep the clock right:** Broadcastify requires accurate time and rejects or wrongly deduplicates calls with bad timestamps. Each call's time comes from the machine that recorded it. Check the master and every slave with `timedatectl`; it should say `System clock synchronized: yes`. A Raspberry Pi usually has no battery-backed clock, so it needs network time.
- **Credentials are separate per environment:** Production credentials work only on `https://api.broadcastify.com/call-upload`. Development credentials are issued separately and work only on `https://api.broadcastify.com/call-upload-dev`. Do not use one on the other.

1. In **Admin > Uploads and feeds > Upload systems**, add each node as a Broadcastify Calls system with its system ID and API key. Select **Check credentials**. This sends no call.
2. On each target, turn on **Upload calls to Broadcastify Calls**. Choose the system and the frequency's slot. Slots are on Broadcastify's Manage Calls Systems page under Node Frequencies.

All uploads go from the master, including calls recorded on slaves. A call Broadcastify skips counts as finished. A call it rejects, or refuses for a bad API key, is not retried. The reason shows on the recording, and other calls keep uploading. Broadcastify refuses a call that arrives more than about a minute after it started (`REJECTED-CALL-SKEW-TOO-LONG`). SentrySDR handles that limit as follows:

- Each destination has its own upload queue. A slow or unreachable ClearCut or RDIO server cannot hold up Broadcastify. That is what made every Broadcastify call late when ClearCut stopped answering.
- Broadcastify's queue looks for new calls every second. It sends the newest first, up to three at a time, and gives up on a reply after 15 seconds.
- Other failures retry every 10 seconds. SentrySDR does not send a call already more than 58 seconds past its start. It marks the call **Too late for Broadcastify** instead. Calls held during an outage or by an offline slave therefore do not use up attempts. They stay in SentrySDR.

`No-Freq-Table-Entry-For-Upload` means Broadcastify cannot match the call to a frequency on that node. Check the system, the target's slot, and its frequency against **Node Frequencies** on the Manage Calls Systems page. Stop any other uploader on the same slot before you switch.

#### RDIO Scanner

1. In your RDIO Scanner admin, create an API key. Note the system and talkgroup IDs the channel should appear under.
2. In **Admin > Uploads and feeds**, enter the RDIO server's address, such as `https://rdio.example.com`. SentrySDR posts calls to its `/api/call-upload`.
3. Under **Upload systems**, add an RDIO Scanner system with its system ID and API key.
4. On each target, turn on **Upload calls to RDIO Scanner**. Choose the system and enter the talkgroup.

#### Duplicate channels

SentrySDR prevents most duplicate uploads and warns about overlapping channels.

- A Broadcastify slot can belong to only one target. SentrySDR refuses to save a second target on the slot.
- Saving a target with the same frequency and mode as another target shows a warning. Giving an SDR a channel that another SDR can also record also shows a warning.
- If two SDRs do record the same target at once, SentrySDR keeps both recordings. It uploads only the first copy of each call. The other shows as skipped.

#### ClearCut transcripts

ClearCut makes the transcript after a call is uploaded, either automatically or on request. It adds the transcript to its copy of the call.

- **Setup:** Set the server address in settings. Add a ClearCut upload system with its system ID (such as `us-ny-monroe`) and API key. Then select that system and talkgroup on each target.
- **Automatic:** Once a minute, SentrySDR reads ClearCut's call list for talkgroups with calls still waiting. It copies any finished transcripts and keeps looking for 24 hours after each call.
- **On request:** **Get transcript** under a recording asks ClearCut to transcribe that call. Admins and operators can do this by default. Each user is limited to 30 requests per hour because each request uses transcription time on the ClearCut server.
- **Matching:** SentrySDR matches a recording to its ClearCut call by system, talkgroup, and start time. ClearCut lists only recent calls. On a very busy talkgroup, a call can scroll off the list before SentrySDR matches it.

ClearCut has no published API docs. The upload format comes from [trunk-recorder-clearcut-uploader](https://github.com/galenguyer/trunk-recorder-clearcut-uploader). The read and transcribe calls come from [ClearCut_Mobile](https://github.com/aidan-lemay/ClearCut_Mobile).

### Health warnings

Admins and operators see a banner at the top of every page when something needs attention. SentrySDR checks health every 30 seconds.

- a slave offline for more than 5 minutes, or running a different version from the master
- an SDR in use that shows a fault, such as **SDR disconnected**
- uploads that failed in the last day
- a machine whose clock is not synced, or is more than 5 seconds off the master's (Broadcastify rejects calls with wrong times)
- a recordings disk with less than 2 GB or 5% free
- protected recordings that alone exceed the recordings size limit

Each warning links to the page to inspect. Health warnings appear only in SentrySDR; SentrySDR does not email them.

**Acknowledging:** Failed uploads have already happened and usually cannot be fixed from SentrySDR. That warning has an **Acknowledge** button in the banner and under **Admin > Warnings**. It clears the warning for everyone, admins and operators, until another upload fails after that. The new warning counts only failures since. Each warning says which services failed, and SentrySDR records acknowledging in the audit log. Use this instead of a mute, which would hide new failures too.

**Muting:** **Admin > Warnings** lists every current warning, including hidden ones, and says why each is hidden. An admin can mute any warning for 1 hour to 1 week, or until they unmute it. A mute belongs to that admin; other admins and operators still see the warning. A mute follows what the warning is about, such as that slave being offline, that SDR's fault, or failed uploads. It still applies if the warning clears and comes back, until it runs out. Mutes for warnings that have cleared are listed there too, so they can be removed. The banner's **Mute** link opens that section.

**Don't warn if offline:** For a slave that is offline on purpose at times, tick **Don't warn if offline** under **Admin > Nodes**. For an SDR, tick **Don't warn if its stick is unplugged** under **Admin > SDR sources**. This hides the warning for everyone, admins and operators alike. On an SDR, it covers only an unplugged or missing stick; other faults still warn. Hidden warnings still show under **Admin > Warnings**.

A recordings **size limit** under **Admin > Settings** (0 means none) deletes the oldest unprotected recordings once all recordings together pass it. This works alongside the limit in days.

### Backups

Select **Download backup** under **Admin > Settings** for the quickest backup.

The button asks for your password again. It gives one file holding a consistent copy of the database and `secret.key`, taken while the service runs. Recordings are not in it. SentrySDR records the backup in the audit log. The file holds every account and API key, so keep it private.

To back up by hand, everything the master knows is in `data_dir` (`/var/lib/sentrysdr` by default):

- `sentrysdr.db`: Users, settings, SDRs, targets, schedules, recording details, and ACARS messages. Back it up while the service is stopped, or with `sqlite3 sentrysdr.db ".backup /path/to/copy.db"` while it runs.
- `secret.key`: Decrypts the upload API keys and two-factor secrets in the database. Without it, those values have to be entered again. Keep it as private as the database.
- `recordings/`: Include it unless you moved `recordings_dir`.

Keep `/etc/sentrysdr/sentrysdr.toml` too. A slave holds only calls waiting to upload and its key in `data_dir`. You can revoke a lost slave and enroll it again.

### Logs and troubleshooting

Use the service log first for failures, then check the specific symptom below.

- **Service log:** Run `journalctl -u sentrysdr -f`. A file copy is in `log_dir` (`/var/log/sentrysdr`). `audit.log` holds sign-ins and changes.
- **Won't start:** `journalctl -u sentrysdr -n 50` usually names the problem. A configuration error says which setting. `Permission denied` or `Read-only file system` means a moved folder; see [Storing recordings on another drive](#storing-recordings-on-another-drive).
- **An SDR shows "SDR not connected" or "SDR disconnected":** Check that the stick is plugged in. Run `list-sdrs`. Verify its serial is in `sdr.serials` on the right node. Check that no other stick has the same serial. Check that nothing else (GQRX, SDR++, `dump1090-fa`) has it open. It starts again by itself once it can.
- **An SDR seems stuck:** Select **Restart** on it, or **Restart service** under **Admin > Nodes**. See [USB connections](#usb-connections).
- **"couldn't get USB buffer memory", or a tool that exits as soon as it starts:** This often affects whichever SDR started last. Raise the machine's limit; see [USB buffer memory](#usb-buffer-memory).
- **A tuner shows "the web tuner needs numpy":** Install it with `sudo /opt/sentrysdr/.venv/bin/pip install --only-binary=:all: -r /opt/sentrysdr/requirements-tuner.lock`, then restart the service. On 32-bit Raspberry Pi OS there is no package for it; see [Web tuner](#web-tuner).
- **"tool not installed":** That target needs a decoder. Re-run the install with `--with-decoders`.
- **Records nothing, or only static:** See [Tuning call detection](#tuning-call-detection) and [USB connections](#usb-connections).
- **Upload failures:** Each recording shows the failure and the service's reply.
- **Slave offline:** On the slave, `journalctl -u sentrysdr` shows why it cannot reach the master. Check `master.url` and the clock (`timedatectl`).
- **Forgotten admin password:** Run `create-admin` again with the same email.

### Development

Use fake radio tools for development; tests need `ffmpeg` but no SDR.

```bash
python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'
.venv/bin/python -m pytest
npm --prefix web ci && npm --prefix web run build
./scripts/build-decoders.sh     # optional; builds into the git-ignored .vendor/
```

Create an admin with `sentrysdr -c <config> create-admin`. Run the application with `sentrysdr -c <config> run`.

Run tests on Python 3.11 and on your own version. Raspberry Pi OS ships 3.11, and some asyncio behavior differs. In app code, use `aio.wait_for`, never `asyncio.wait_for`. The latter can lose a cancellation on 3.11, and a test enforces this rule.

To update a Python dependency, upgrade it in the dev venv. Run the tests and `pip-audit`. Regenerate `requirements.lock` with only the runtime packages. Check the web interface with `npm audit --omit=dev`.

## Reference

Use these reference sections for exact settings, permissions, limits, and ports.

### Users and permissions

Anyone can request an account at the sign-in page unless **Let people request accounts** is off under **Admin > Settings**. A request does nothing until an administrator approves it under **Admin > Users**.

From **Admin > Users**, an administrator can change a user's role and see sessions and history. They can also reset the password or two-factor login, disable the user, and ban the email or address. Disabling a user or resetting the password signs them out. **Admin > Bans** also takes addresses and ranges. Everyone can turn on two-factor login and change their password under **My account**.

| Permission | Listener | Operator | Admin |
|---|---|---|---|
| Listen live, play and download recordings, see maps and messages | Yes | Yes | Yes |
| Assign SDRs, make schedules, measure noise, save squelch profiles | | Yes | Yes |
| Add and edit targets | | Yes | Yes |
| Protect recordings, request ClearCut transcripts | | Yes | Yes |
| Lock assignments, delete recordings, manage SDRs, antennas, nodes, users and settings | | | Yes |
| Create, assign and schedule rtl_tcp targets | | | Yes |

An admin can allow or deny each permission except the admin-only ones per user under **Admin > Users > Manage**. SentrySDR never deletes a protected recording automatically. An admin MUST unprotect it before deleting it. **Admin > Audit log** records sign-ins, changes, and refusals with the user and address.

### Admin settings

Use **Admin** sections to manage access, hardware, retention, and external services.

| Section | Holds |
|---|---|
| Users, Bans, Audit log | Accounts and access, as above |
| SDR sources | Each SDR's name, description, antenna, gain, frequency correction, and capabilities |
| Antennas | Antennas and their frequency ranges |
| Nodes | Slaves: create a one-time enrollment token, or revoke a slave |
| Settings | Retention for recordings, ACARS messages, emergencies, and audit logs (0 keeps them forever); a recordings size limit; sign-ups; the map tile server; a backup download |
| Tone-outs | The fire and EMS pages SentrySDR names: each one's A and B tones, with CSV import. See [Tone-outs](#tone-outs) |
| Uploads and feeds | The Broadcastify, ClearCut, and RDIO server addresses; upload systems, each with its own ID and API key; the airframes.io station ID and address |
| Email | The mail server for alert emails and the daily limit. See [Email alerts](#email-alerts) |
| Warnings | Every current health warning, including muted and hidden ones |

SentrySDR never shows upload API keys or the mail server password again after saving. Leave a key's box blank to keep the current value.

### Decoder status

The following table lists tested decoder coverage.

| Tool | Status |
|---|---|
| `rtl_fm` (NFM, FM, AM, WFM) | Run on a real RTL-SDR, including recording and live audio |
| `readsb`, `tar1090` | Run on a real RTL-SDR with real aircraft |
| `AIS-catcher` | Run on a real RTL-SDR, and its output checked with a known message; no live ship received yet |
| `acarsdec` | Not yet run on a real stick: tested against a stand-in that follows `acarsdec`'s documented options and JSON output |
| `rtl_tcp` | Run through SentrySDR on a real RTL-SDR: streams samples at the default rate, the connected-program status follows a client, and it stops cleanly. Not yet tried with GQRX itself |
| `dsd-fme` | DMR tested on air: a real simplex transmission recorded and played back clearly, with correct speed and call splitting, and live audio in step. P25, NXDN, D-STAR, and YSF use the same pipeline but have not been tested on air |

Squelch, calls, and noise measurement have been tested on air with NFM on three tuners: R820T (NESDR Mini), R828D, and FC0012. Wideband FM has not been tested on air yet. Noise readings and squelch numbers differ between tuners, so measure each stick.

### Tone squelch

An NFM or FM target's **Tone squelch** works like a radio's tone squelch. SentrySDR keeps only calls carrying the channel's CTCSS tone or DCS code. Other users of a shared channel, distant stations, and intermod are not recorded or uploaded.

- **Off:** SentrySDR keeps every call and measures nothing. No CPU is used.
- **Detect only:** SentrySDR keeps every call and tags the tone or code it carried, such as `179.9 Hz` or `DCS 664N`. Use this to find a channel's tone.
- **CTCSS tone** or **DCS code:** SentrySDR keeps only calls with that tone or code. It tags them too.

The detector works like a scanner:

- While a call is on air, SentrySDR keeps the band under 300 Hz at a low rate, before the tone filter removes the tone.
- With a tone or code set, SentrySDR checks every quarter second when the call ends. It uses a one-second window around each point. For a tone, it checks that the tone holds a real share of the band. It also checks that the tone sits well above the tones either side of it in the table. For a code, it checks for at least two whole codewords.
- SentrySDR keeps only the stretches with the tone or code. It cuts off a repeater's tail after the tone stops and cuts off anyone else who keys up within the hang time. A gap in the tone of under 0.75 seconds does not split the call. It drops a call with none of it. The recording's start time moves to where the tone begins.
- **Detect only** names the tone from a call's first 3 seconds. Three seconds separates the closest tones, 2.4 Hz apart.
- It costs about 10 ms of CPU per call on a laptop. A target with tone squelch off costs nothing.
- **Live audio is not gated:** It opens on any signal, as monitoring with tone squelch off does. The SDR shows on air for calls that are then dropped.
- **DCS polarity:** An inverted code reads as its partner; 023 inverted is 047. A DCS rule without a polarity accepts both. Tags say which was heard.
- On air, against a county's published tones, every call carrying its channel's tone was kept whole. Calls with another agency's tone on a shared channel were dropped, and repeater tails were cut.

SentrySDR shows the tag on each recording.

### Call levels

A target's **Even out each call's level** brings every recorded call to the same level. A hot mic next to a weak portable no longer makes listeners reach for the volume on Broadcastify or ClearCut.

- Each call gets one gain, worked out when it ends from its speech, not the gaps between words. Nothing pumps the way a compressor would.
- Speech goes to −20 dBFS, plus the target's **Volume**, which still trims it.
- Gain is at most 12 dB up or 12 dB down. It never pushes a peak over −1 dBFS.
- The ffmpeg command that encodes the MP3 applies the gain, so it costs almost nothing: one look over the call's samples.
- It applies to recordings and uploads only. Live audio is heard as it comes in, before a call has ended, so live audio keeps the fixed Volume.
- New audio targets start with it on. Targets from before it start off.

### Tone-outs

A target set to **Decode tone-outs** finds fire and EMS pages in its calls. It finds two-tone sequential pages such as Motorola Quick Call II. In these pages, an A tone lasts about a second, then a B tone lasts about three seconds. It also finds single long tones.

A call can carry several pages before the reset tone. SentrySDR keeps and tags every page. A page followed by its reset tone, a 1000 Hz clear that many systems send, is kept with the page and shown on its chip. SentrySDR never mistakes the reset for the start of another page or for the A tone of a later page. It names each page from the target's tone table, tags the recording, and emails anyone who follows it.

- **Admin > Tone-outs:** Tone-outs live in named tables. Each table holds the agencies and tone pairs for one place or set of channels. A target that decodes tone-outs picks its table on the Targets page, and SentrySDR names its heard pages from that table. Existing setups start with everything in a **Default** table, which cannot be renamed or deleted. Each entry has a name, A tone, and B tone (none for a long tone). Paste a CSV to add many entries: name, A, B, notes. A heard tone matches a listed one within 1.5%, as most decoders do. SentrySDR still tags an unmatched page as an unknown tone-out with its tones, so you can add it.
- **Alert settings > Tone-outs to email about:** Follow particular tone-outs, or any. These emails go as soon as SentrySDR saves the call, without waiting for your gap between emails, as emergencies do.
- **When:** SentrySDR finds the page while the call is on air. The email can go once the call ends and is saved. A long dispatch after the tones delays it by that long.
- **CPU:** A pitch check every 50 ms plus a purity check costs about 6 ms per second of audio on a laptop. It runs only while a call is on air and only on targets with it on. Off costs nothing.
- In testing, it found pages down to about 6 dB signal to noise and found nothing in voice.

### P25 data packets

A digital target logs decoded control and status messages in **Recordings**. These include network and RFSS site identity, synchronization broadcasts with the system clock, system information, and similar messages.

SentrySDR tags each entry with the target, source, frequency, and time like a call. The entry has no audio, download, or transcript and is never uploaded. It shows **Data only - no voice** where a call's uploads would be. SentrySDR suppresses identical repeats from the same channel for 30 seconds. The entries follow the normal recording retention.

### P25 unit IDs

SentrySDR reads the P25 Phase 1 source/unit ID from voice frames and attaches each distinct ID to the call. It shows every ID as **Unit** followed by the ID in **Recordings** and includes all of them in recording search.

- **Sources:** SentrySDR reads standard group and unit-to-unit voice channel user messages from `dsd-fme`. It ignores zero and invalid IDs.
- **Scope:** Unit IDs apply to single-channel P25 voice calls. Multi-channel SDRs support only analog NFM, FM, and AM channels, so they do not carry P25 unit IDs. Data-only packet entries do not carry them either.
- **Uploads:** Broadcastify Calls receives the primary ID in `src`, RDIO Scanner in `source`, and ClearCut receives every distinct ID in `source_list`. Calls without a unit ID send `0` or `[]`, as before. Broadcastify and RDIO have only one source field; ClearCut carries the full list.

### MDC1200 and GE-Star unit IDs

SentrySDR decodes MDC1200 and GE-Star analog unit ID bursts when you enable them on a target. It uses the same `unit_ids`, Recordings display, search, and upload fields as P25 unit IDs.

- **Per-target toggles:** On the Targets page, tick **MDC1200**, **GE-Star**, or both under **Unit IDs**. Both options start off.
- **GE-Star format:** Choose format A through P when GE-Star is on. Format B is the industry standard.
- **Scope:** These formats apply to NFM and FM audio targets, including multi-channel SDRs. They do not run on AM, digital voice, or non-audio targets.
- **Where to look:** SentrySDR keeps each distinct ID in first-heard order in `unit_ids` and sets `unit_id` to the primary (first) ID. It scans the whole call in overlapping blocks when the call ends, so bursts hidden by a squelch tail or repeated later in the call are not dropped.
- **Cost:** Disabled formats cost nothing. Enabled formats spool the call's audio and run only on calls for targets that selected them.

### Ports and firewall

Open only the ports required by the deployment method and enabled features.

| What | Port | Who needs to reach it |
|---|---|---|
| Master web interface | 8642, on 127.0.0.1 by default | Only the tunnel or proxy on the same machine. With `local_access`, devices on your own network |
| Slave | None, unless it serves `rtl_tcp` | Nothing: slaves only connect out to the master |
| Local data port for `fr24feed` or `piaware` | The port you choose, on 127.0.0.1 only | Only programs on the same machine |
| `rtl_tcp`, while an SDR is on an `rtl_tcp` target | That SDR's port (1234 and up), on `rtl_tcp.bind` | The devices running GQRX or SDR++. Loopback by default |

Outbound, the master connects to the upload and feed services you turn on. It also connects to your mail server (usually port 587 or 465) if email alerts are on. Slaves connect to the master and, if you turn them on, the ADS-B and AIS services. [nftables.example.conf](deploy/nftables.example.conf) is a default-deny firewall for the master.

## Explanation

Use these sections to understand architecture, security design, and signal behavior.

### How it fits together

SentrySDR uses one application with two roles. `node.role` in the configuration file selects `master` or `slave`.

- **Master:** The master holds users, recordings, and ACARS messages. It serves the web UI, runs schedules, and uploads calls to Broadcastify Calls, RDIO Scanner, and ClearCut. By default it listens on loopback only, so publish it through a tunnel or reverse proxy. Direct access by local IP is opt-in.
- **Slave:** A slave opens no listening ports. It dials out to the master, takes its configuration from the master's UI, and sends everything back. If the link drops, it keeps recording its last assignment and uploads the calls when the link returns.
- **One target per SDR at a time:** Each SDR runs one target unless it is a [multi-channel SDR](#multi-channel-sdrs). Multi-channel SDRs share one SDR among several voice targets inside its span. A schedule takes over its source for its window; see [Schedules](#schedules).
- **Locks:** An administrator can tick **Lock this assignment** on the Sources page. Other users then cannot change that SDR's assignment or schedules, its target, or its squelch profiles. They also cannot measure it. Locks have no password. Locks set with a password in an older version stay locked, and their passwords are deleted on upgrade.
- **Recordings stand alone:** Each recording keeps its own copy of the source and target names. It stays searchable after that setup is deleted.

### Security model

SentrySDR limits access, validates network input, and isolates radio tools by design.

- **Access:** Signing up only requests an account. Every data route MUST require a signed-in, approved user. A test fails if a new route forgets this.
- **Passwords:** SentrySDR uses Argon2id and requires at least 12 characters. Sign-in attempts are limited per account (8 in 15 minutes) and per address (30). Password checks when changing email or two-factor settings have the same limits. A stolen session therefore cannot be used to guess the password. A wrong password costs the same time whether or not the account exists. Pending or banned status is revealed only to someone who knew the password. After 8 failures, even the right password is refused for up to 15 minutes. Someone guessing can therefore lock an account out for that long.
- **Two-factor sign-in:** TOTP is optional per user. Each code works once. Turning it off needs the password and a current code.
- **Sessions:** Random tokens are stored only as hashes. Sessions expire after 14 days without use. Changing a password signs out your other sessions. An admin disabling an account or resetting its password signs it out everywhere. Expired sessions are deleted hourly.
- **Least privilege:** [Users and permissions](#users-and-permissions) lists what each role can do. Users who cannot manage targets do not receive upload IDs or feed addresses. Only users who can assign SDRs see who assigned them.
- **Secrets at rest:** SentrySDR encrypts TOTP seeds, upload API keys, and the mail server password with `secret.key` in the data folder. Back up that file with the database and keep both private.
- **Browser protections:** SentrySDR uses a strict CSP and `HttpOnly`, `Secure`, and `SameSite=Strict` cookies. Cookies are not `Secure` over a plain-HTTP local address. It checks Host and Origin and requires a custom header on every change, so other sites cannot make requests as you. `tar1090` is the one exception: it needs inline scripts, so it gets a looser CSP on its own path. Aircraft data it shows is cleaned to plain characters first because it can come from a slave.
- **Radio tools:** SentrySDR runs tools as argv lists, never through a shell, and validates all values first, including values from the network. Decoders open no ports, with one opt-in exception: the local data port below.
- **Slaves:** Each slave enrolls with a one-time token that expires in 24 hours. It then uses its own key, stored only as a hash on the master and revocable from **Admin > Nodes**. A slave can report only on its own SDRs. SentrySDR checks what it sends: call details and times, and aircraft and ship lists limited to 3,000 each. It also limits ACARS messages to 600 a minute per SDR. A compromised slave therefore cannot fill the master's memory or database. Recordings MUST be MP3 and are limited to 256 MB.
- **Email:** Alerts go only to an address its owner confirmed with a link sent to it. Nobody can sign up with someone else's address and have mail sent there. Confirmation and turn-off links carry a random or keyed token, checked in constant time, and are rate limited per address. Names in a subject cannot add mail headers. Each user is limited to 3 confirmations an hour and the daily cap of alerts.
- **Outbound connections:** SentrySDR connects only to the uploads, feeds, and mail server you turn on. Aggregator addresses are fixed in the code, so a master can switch a slave's feeds on or off but cannot point them anywhere else. The airframes.io feed sends only `acarsdec`'s own message fields and your station ID.
- **Local data port:** The optional port for `fr24feed` and `piaware` binds to `127.0.0.1` on the node with the SDR. `readsb` opens no other ports.
- **rtl_tcp:** `rtl_tcp` has no password. Its address is set only in each machine's own configuration file and defaults to loopback. Every interface or a public address needs `allow_public`. Only administrators can put an SDR on it. A slave never takes the address from the master.
- **SDRs:** SentrySDR MUST open only serials in `sdr.serials`. Other dongles stay free for other software. Duplicate serials are refused; fix them with `rtl_eeprom -s`.
- **Service:** The service runs as the unprivileged `sentrysdr` user under a strict systemd sandbox. It has no capabilities, the system is read-only, only its data and log folders are writable, and USB is the only device. The application folder is owned by root, so the service cannot change its own code. The configuration file is readable only by root and the service. The database and keys are readable only by the service. If you move `recordings_dir` or `log_dir`, see [Storing recordings on another drive](#storing-recordings-on-another-drive).
- **Dependencies:** SentrySDR installs Python packages at the exact versions in `requirements.lock`. It installs the web interface's packages from `web/package-lock.json`. An install therefore never picks up an untested release. SentrySDR builds decoders from their projects' current source.
- **Encryption on the air:** SentrySDR does not decode encrypted digital traffic. Check the rules on recording and sharing radio traffic where you operate.
