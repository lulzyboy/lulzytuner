# lulzytuner

got a SAT>IP box or an HDHomeRun on your network? lulzytuner tunes whole multiplexes on
it, splits the channels out and hands each one over as its own stream: a playlist and a
TV guide for VLC, Kodi, TiviMate, Jellyfin and so on, and/or into MediaMTX.

it can also copy a whole operator's lineup (Sky UK's for your region, or Freeview's),
with their channel numbers, their order and their 7-day guide, like having the box. it
keeps up with their changes by itself.

## tl;dr

- one tuner picks up a whole multiplex anyway (a satellite transponder, or one DVB-T/C
  frequency), usually 5 to 20 channels. lulzytuner gives you all of them off one tuner,
  you just tick the ones you want
- **only when watched**: tuners can tune only while somebody's watching and let go a
  minute after, so a 4-tuner box can cover a whole lineup
- the **TV guide** comes off the air: standard DVB (Freeview, most satellite, cable),
  Sky UK's 7-day guide and Freesat's
- **BISS**: feeds scrambled with a BISS key you've been given come out unscrambled
- older **HDHomeRuns** (HDHR3 and so on) work too
- **DAB radio** off satellite: the DAB multiplexes broadcasters send to their transmitters
  (BBC National DAB, Digital One, Sound Digital... on 28.2°E) become radio channels
- all set up in a web page. no config files to edit

it was part of [Lulzycast](https://github.com/lulzyboy/lulzycast) up to 1.1. it got big
enough to be its own thing, and it's useful without Lulzycast. it still works great
with it (see [with Lulzycast](#with-lulzycast)).

### what you need

- Debian 13 or Ubuntu 24/25, amd64
- a **SAT>IP box** (satellite, or the DVB-T/C ones), or an **HDHomeRun** (DVB-T/T2/C)
- the server on the same network as the box. it pulls whole multiplexes, so that's 30 to
  60 Mb/s per tuner in use. fine on a home network, not over the internet
- channels that aren't **scrambled**, or BISS ones you've got the key for. there's no
  decoder card support, so pay TV won't play. the scan tells you which are scrambled

### install

```sh
git clone https://github.com/lulzyboy/lulzytuner.git
cd lulzytuner
sudo ./install.sh
sudo lulzytuner password
```

then open `http://<your server>:8090/` from your home network and log in.

it installs TSDuck and ffmpeg if they're missing, and downloads the tables for
squashed guide text from tvheadend (see [licence](#licence)).

**coming from Lulzycast 1.1?** install.sh takes your tuners from
`/etc/lulzycast/tuners.json` the first time and switches off Lulzycast's old tuner
service, so the two don't fight over the box. your Lulzycast channels that read the
tuners from MediaMTX carry on as before: nothing to change.

### updating

```sh
cd lulzytuner && git pull && sudo ./install.sh
```

only the parts that changed restart.

## setting up a tuner

1. **Add a tuner**: give it a name like `astra_11494h` or `bbc_mux`. one tuner = one multiplex
2. pick the **Type** and fill in the box's address and the multiplex's details:
   - **SAT>IP, satellite**: frequency in MHz (e.g. 11494), polarisation, symbol rate (e.g. 22000),
     DVB-S or DVB-S2. "Satellite" is which of the box's inputs (dishes) to use, usually
     input 1; name them in the box's settings (below) and the list shows the names.
     look the transponder up on a site like lyngsat or kingofsat
   - **SAT>IP, DVB-T/C**: frequency in MHz (e.g. 474), bandwidth (DVB-T, usually 8) or symbol
     rate and modulation (DVB-C: ask your cable company or look in your TV's channel list)
   - **HDHomeRun**: the frequency in Hz (e.g. 474000000 for 474 MHz)
   - **HDHomeRun (older)**: for boxes that can't stream over the web (if
     `http://<box>/discover.json` gives you "404 not found", it's one of these). the box's
     address or device id (`hdhomerun_config discover` tells you), the frequency in Hz,
     and which tuner (leave it on "any free one"). install.sh puts `hdhomerun_config` on
     for you
   - **Other (URL)**: any address that gives you the whole multiplex as raw MPEG-TS
3. hit **Scan**. after about 10 seconds you get the channels on that multiplex, with
   their video and audio
4. tick the channels you want. each gets a **stream name** (made from the channel name,
   change it if you like). it has to be unique
5. **Save**. within a few seconds the tuner tunes and the channels start

you can tick and untick channels whenever. only the ones you changed start or stop, the
rest carry on. untick every channel on a tuner and it lets go of the tuner on the box.

### the box's tuners

once you've set up a tuner on a SAT>IP box, the box gets its own card at the top of the
page. lulzytuner asks the box how many tuners it has, and boxes running minisatip also say
what each one's doing right now, other things on your network included. the card shows it
live, and lets you set:

- **lulzytuner may use**: e.g. 3 of the box's 4, to keep one for something else
- **Satellites**: a name for each input, e.g. input 1 28.2°E, input 2 19.2°E, input 3
  13°E, input 4 9°E. the tuners' **Satellite** list then shows them
- **Which dish each tuner can see**: if a tuner's only wired to one dish (say tuner 2 only
  gets 19.2°E), say so, and lulzytuner only uses it for that satellite

lulzytuner then never asks the box for more than it can do. viewers come first: the TV
guide is read whenever a tuner's free, and stops if a viewer needs that tuner. a channel
that can't get a tuner says **waiting for a free tuner on the box** and starts as soon
as one's free (someone stops watching, or the guide finishes). channels on the same
transponder share a tuner, and so does the guide if someone's watching a channel on its
transponder.

## watching

the **Watching** box at the top of the page has the two links you need:

- `http://<your server>:8091/playlist.m3u`: every channel (lineups first, in their
  numbering)
- `http://<your server>:8091/guide.xml`: the TV guide for all of them

put those in VLC, Kodi (IPTV Simple), TiviMate, Jellyfin, Plex and so on. each channel's
own link is `http://<your server>:8091/tv/<stream name>.ts`, and the page shows it next
to the channel.

by default only your local network can watch. **HTTP streams** at the bottom of the page
changes that (port, who can watch, and the address to put in the playlist if players
reach the server some other way, like a domain name or a reverse proxy). only open it up
for channels you've got the rights to pass on.

### only when watched

tick **Only when watched** on a tuner and it only tunes while one of its channels is
actually being watched, then lets the tuner go a few seconds after the last viewer leaves, so flicking through
channels doesn't run the box out of tuners.
handy when you've got more channels than tuners. the first viewer waits a few seconds
while it tunes.

### MediaMTX

by default every channel also goes to MediaMTX on the same server, as
`srt://127.0.0.1:8890?streamid=publish:<stream name>`. the page shows the address to
read it back from next to each channel. if your MediaMTX is somewhere else, or has a
password on publishing, change the address in the **MediaMTX** box, e.g.

```
srt://192.168.1.10:8890?streamid=publish:{name}:myuser:mypass
```

`{name}` turns into each channel's stream name. no MediaMTX? untick it, and the channels
are just on the HTTP links.

channels of an **Only when watched** tuner only go to MediaMTX if you tick **also send to
MediaMTX all the time** next to them (that keeps the tuner on, of course).

## BISS (scrambled feeds you've got a key for)

lots of feeds on satellite (news, sport, events) are scrambled with BISS, and whoever's
feed it is gives the key to the people allowed to take it. if you've got one:

1. **Scan** the tuner. the channel shows **scrambled**, with a box for the key under it
2. type the key in: 12 hex digits (e.g. `A1B2C3D4E5F6`), or the 16-digit version.
   spaces are fine
3. tick the channel and **Save**

if the picture's still garbage, the key's wrong (or it's changed: feeds often get a new
key per event). this is BISS-1 (one fixed key). BISS-E and pay TV cards aren't supported.
the keys are kept in tuners.json (only root can read it) and never put on a command line.

## DAB radio (off satellite)

broadcasters send their whole DAB multiplexes to the transmitters over satellite. on 28.2°E
they're on **11426H** (DVB-S, 27500, 2/3, the same transponder as Freesat's guide): BBC
National DAB, Digital One (D1 DAB), Sound Digital (SDL National) and D1 Scotland.
lulzytuner can take those apart into their stations:

1. add a tuner on **11426H** and **Scan**. the DAB multiplexes show up as **DAB feed**
   (BBC NDRA, D1 DAB, SDL nATL, D1 Scotland), each with a **DAB radio** box under the list
2. **List stations** in the box: after about 10 seconds you get its stations, with
   DAB or DAB+ and the bitrate
3. tick the ones you want, **Save**

each station becomes a radio channel like any other: in `/playlist.m3u` (as radio), its
own HTTP link, MediaMTX if you use it, **Only when watched** works too. the audio is
passed through untouched (MP2 for DAB, HE-AAC for DAB+), so it's exactly what the
transmitters get, and it costs next to no CPU. all the stations on that transponder
share the one tuner.

(**talkSPORT Dist** on the same transponder isn't a DAB multiplex, it's plain AAC audio:
tick it like a normal channel.)

it uses [dablin](https://github.com/Opendigitalradio/dablin) and two small tools from
[eti-tools](https://github.com/piratfm/eti-tools), which install.sh sets up. dablin comes
from Debian and pulls in some desktop libraries for its player window; nothing runs a
desktop.

## the TV guide

the channels on a multiplex come with their own TV guide, read while the tuner's on (every
15 minutes) and put in `/guide.xml`, with each channel's stream name as its id. pick which
guide in the tuner's **TV guide** setting:

- **standard**: the normal DVB guide. Freeview (8 days), most satellite channels and
  cable. some only send now/next, some a week or more
- **Sky UK 7-day (28.2°E)**: Sky's own guide, the full 7 days with descriptions, plus
  the standard now/next on top. only on some Sky transponders (11778V has it), so most of
  the time you want it from a guide tuner, see below
- **Freesat 7-day (28.2°E)**: Freesat's guide, 7 days for the free channels on 28.2°E.
  only on Freesat's own transponders (11426H has it), so same again
- **off**

the first read is about 15 seconds after the tuner starts, and takes 2 to 4 minutes.

### a guide tuner (Sky and Freesat)

on 28.2°E most transponders only send now/next for their own channels. the week-long
guides are on one transponder each. so:

1. **Add a tuner** on the guide transponder, e.g. `astra_guide` on 11778V (DVB-S, 27500,
   2/3) with **TV guide** set to **Sky UK 7-day**. for Freesat: 11426H, **Freesat 7-day**.
   don't tick any channels on it
2. on your other tuners set **Guide from another tuner** to `astra_guide`
3. **Save**

the guide tuner doesn't keep a tuner for itself (so don't tick a channel on it: that
would hold a tuner all the time). about once an hour it borrows a free tuner on the box
for under a minute, reads the guide and lets it go. if every tuner's busy it waits until
one's free, and if a viewer needs the tuner while it's reading, the viewer gets it and the
guide tries again a minute later. if someone's watching a channel on the guide's
transponder it just listens in. your channels get the week
from the guide tuner, with their own transponder's now/next on top (always the freshest).

## duplicate operator guide (a whole Sky or Freeview lineup)

instead of ticking channels one by one, copy an operator's whole list: their channels,
numbers, order and TV guide. it follows the operator's changes by itself (re-read with
the guide, about every hour).

1. set up a guide tuner first (above). for Sky that's the 11778V one, **TV guide: Sky UK
   7-day**. for Freeview, any of your Freeview muxes with the guide on **standard**
2. save and give it a few minutes for its first read
3. under **Duplicate operator guide**, type a name (e.g. `sky`) and **Add a lineup**
4. pick the **Guide tuner**. for Sky also the **Bouquet** (HD England / Scotland / Wales /
   Other is what a Sky HD box uses) and the **Region** (named after its local BBC One)
5. **Save**. the list fills in

every lineup channel tunes only while it's watched, using the guide tuner's box, so you
only need enough tuners for what's watched at once (channels on the same transponder share
one). they're first in `/playlist.m3u` in channel order, named `<prefix>_<number>` (e.g.
`sky_101`), with their guide in `/guide.xml`.

**Channels**: by default only ones that'll play are listed (free-to-air, plus scrambled
ones you've given a BISS key). set it to **everything** and scrambled ones are listed too:
give one a BISS key, or **another source** (a link you've got for that channel, e.g. the
broadcaster's own stream or a service you subscribe to) and it plays from there instead,
same number, same guide. only use sources you've got the rights to. **Hide** takes a
channel out of the list.

checked against a real 28.2°E broadcast: Sky. Freeview is written but not yet checked
against a real one.

## with Lulzycast

two ways to use a channel in [Lulzycast](https://github.com/lulzyboy/lulzycast):

- **Source**: the channel's HTTP link, `http://<lulzytuner server>:8091/tv/<stream name>.ts`
  (works with Only when watched: the tuner tunes when Lulzycast starts the channel), or
  its MediaMTX address
- **EPG URL**: `http://<lulzytuner server>:8091/guide.xml`, **EPG channel id**: the
  stream name

TV channels usually have **MP2 or AC-3** audio (the page shows which). set the Lulzycast
channel's **Source audio** to match, so it makes the AAC track instead of copying it.

## if it doesn't work

- **the scan says nothing received**: check the address, and that the box isn't using
  all its tuners already (each tuner here takes one). on a SAT>IP box, try
  **Connection: TCP**, some networks block the UDP it normally uses
- **the scan finds nothing / not what you expected**: wrong frequency, polarisation or symbol
  rate. try the same settings on a TV or in VLC first
- **HDHomeRun gives just one channel**: some models only send one channel, not the whole
  multiplex. use **Other (URL)** with `http://<box>:5004/auto/ch474000000`, and if that
  doesn't do it, your model can't
- **a channel stutters**: the signal's too weak or your network's too busy. check the signal
  strength on the box's own web page
- **a player can't reach `:8091`**: is it on your local network? if not, see **HTTP
  streams** (who can watch)
- `sudo lulzytuner status` shows what's running, `sudo lulzytuner logs` follows the logs

## the nerdy bit

three services, all restarted by systemd if they fall over:

| service | what |
|---|---|
| `lulzytuner` | `bin/tuners.py run`: the tuners, channels and guides |
| `lulzytuner-http` | `bin/serve.py`: `/tv/<name>.ts`, `/playlist.m3u`, `/guide.xml` (port 8091) |
| `lulzytuner-web` | `bin/web.py`: the settings page (port 8090) |

`bin/boxes.py` keeps track of each SAT>IP box: its tuner count from `desc.xml`
(`X_SATIPCAP`, e.g. `DVBS2-4`), and on minisatip what every tuner is doing from
`state.json` (every 2 s). before starting a tuner the engine checks the box can take it:
already-running tuners first, then always-on ones, then viewers, with a matching of
transponders to tuners that can see their satellite (the "dish per tuner" wiring) and the
"may use" cap; a borrowed guide read is stopped to make room. settings: `"boxes": {"<host>":
{"max", "tuners", "http_port", "inputs", "wiring"}}`.

`bin/dab.py ensemble` decodes each DAB feed once: the tuner's multicast → `tsp` (just the
feed's PID) → `ts2na -s 12` (ETI-NA out of the packets) → `na2ni` (ETI-NI), frames sent to
`239.30.<tuner>.<n>`; it restarts na2ni at once if it loses sync. `dab.py play` runs each
station off that: `dablin -u -s <station>` (its audio untouched) → `ffmpeg -c copy` into an
MPEG-TS radio service. `tuners.py
dab-list <tuner> --pid <pid>` lists a feed's stations (it tries offsets 12 and 0). a scan
spots a feed as a ~2 Mb/s "audio" stream with no PES in it.

| where | what |
|---|---|
| `/etc/lulzytuner/tuners.json` | everything you set in the page (mode 600) |
| `/etc/lulzytuner/web.conf` | the page's password hash (`sudo lulzytuner password`) |
| `/var/lib/lulzytuner/` | guide data (`tuner_epg/`), each tuner's XMLTV (`guides/`), `guide.xml`, `channels.json`, `lineup_state.json` |
| `/run/lulzytuner/` | `tuners_status.json`, BISS key files (`biss/`, 0600) |
| `/opt/lulzytuner/share/epg/` | the guide decoding tables (from tvheadend) |
| `/opt/lulzytuner/libexec/` | `ts2na`, `na2ni` (from eti-tools, built by install.sh) |

how it fits together:

- each tuner reads its multiplex once: SAT>IP through ffmpeg (`satip://`, the RTP payload
  passed through untouched), HDHomeRun and URLs over HTTP, older HDHomeRuns through
  `hdhomerun_config save` (`bin/hdhr_legacy.py` picks a free tuner, waits for a lock and
  releases it after). it goes onto a local multicast group, `239.27.8.N:5000`, only on
  this machine (TTL 1, loopback)
- each ticked channel is cut out of that with TSDuck (`tsp -P zap <service id> --eit`):
  its video, all its audio, subtitles, teletext and its own EPG, with a rewritten PAT/SDT.
  BISS ones go through `-P descrambler` (DVB-CSA2, key from a 0600 file). then it's
  pushed to MediaMTX over SRT, and/or to its own group `239.28.<tuner>.<n>:5000`
- `serve.py` hands a channel to an HTTP viewer by joining its group. the tuner service
  watches which groups are joined (`/proc/net/igmp`): that's how Only when watched knows
  somebody's watching. a lineup channel from another source is ffmpeg into
  `239.29.<lineup>.<n>:5000`, the same way
- a lineup is made from the guide tuner's NIT, SDT and BAT (Sky: bouquet/region channel
  map, descriptor 0xB1; Freeview: LCNs, descriptor 0x83): one hidden on-demand tuner per
  transponder or mux on the guide tuner's box. it's re-made whenever the operator's list
  changes
- the guide: standard DVB EIT (every DVB character table, Huffman text as on Freeview HD
  and Freesat, genre, age rating), Sky's OpenTV (titles PIDs 0x30-0x37, summaries
  0x40-0x47) and Freesat's EIT on PIDs 3002/3003
- if anything falls over it restarts, waiting 2, 4, 8 up to 30 seconds between tries

from the command line:

```sh
sudo lulzytuner scan astra_11494h          # list the channels on a tuner
sudo lulzytuner check                      # check tuners.json
sudo lulzytuner capture-guide bbc_mux      # save 5 minutes of its guide data to a file
python3 /opt/lulzytuner/bin/dvb_epg.py guide-bbc_mux-*.ts   # what's in it (--provider sky_uk / freesat)
```

example `tuners.json` (the page writes this, you don't have to):

```json
{
  "output": "srt://127.0.0.1:8890?streamid=publish:{name}",
  "http": {"port": 8091, "allow": ["192.168.0.0/16"], "public_base_url": ""},
  "tuners": {
    "astra_11494h": {
      "type": "satip", "host": "192.168.1.50",
      "tuning": {"src": 1, "freq": 11494, "pol": "h", "msys": "dvbs2", "sr": 22000},
      "services": {"17501": {"name": "news_hd"}, "17502": {"name": "feed_1", "biss": "A1B2C3D4E5F6"}}
    },
    "dvbt_474": {
      "type": "hdhomerun", "host": "192.168.1.60", "channel": "474000000", "on_demand": true,
      "services": {"4164": {"name": "local_one"}}
    },
    "astra_guide": {
      "type": "satip", "host": "192.168.1.50", "epg": "sky_uk",
      "tuning": {"src": 1, "freq": 11778, "pol": "v", "msys": "dvbs", "sr": 27500, "fec": 23}
    }
  },
  "lineups": {
    "sky": {"provider": "sky_uk", "from": "astra_guide", "bouquet": 4101, "region": 1,
            "include": "playable", "channels": {"1402": {"hidden": true}}}
  }
}
```

- `"output": ""` sends nothing to MediaMTX (HTTP only)
- the SAT>IP `tuning` bits are the standard SAT>IP URL ones (`src`, `freq`, `pol`,
  `msys`, `sr`, `mtype`, `fec`, `ro`, `plts`, `bw`, `plp`...), so anything your box
  understands works. `"transport": "tcp"` switches SAT>IP to RTP over TCP, `"port"`
  changes the box's port (554 SAT>IP, 5004 HDHomeRun)
- `"enabled": false` on a tuner turns it off without deleting it
- `"web": {"port": 8090, "allow": [...]}` is the settings page's own port and allowed
  networks (takes effect when lulzytuner-web restarts)
- more OpenTV operators (Sky Italia, Sky NZ...) are an entry in `OPENTV` in `dvb_epg.py`
  plus their tables

## uninstall

```sh
sudo systemctl disable --now lulzytuner lulzytuner-http lulzytuner-web
sudo rm -rf /opt/lulzytuner /usr/local/bin/lulzytuner /etc/systemd/system/lulzytuner*.service \
            /etc/sysctl.d/90-lulzytuner-udp.conf /var/lib/lulzytuner
sudo systemctl daemon-reload
# /etc/lulzytuner is left in place (your settings)
```

## licence

MIT, see [LICENSE](LICENSE).

the tables for squashed guide text (Freeview HD, Freesat and Sky) are from
[tvheadend](https://github.com/tvheadend/tvheadend), GPL-3.0. they're data files that
install.sh downloads onto your server, not part of this repo. TSDuck (BSD-2-Clause) and
ffmpeg are installed from their own packages, dablin (GPL-3.0) from Debian, and `ts2na`/`na2ni`
are built by install.sh from [eti-tools](https://github.com/piratfm/eti-tools) (MPL-2.0,
pinned version), also not part of this repo.
