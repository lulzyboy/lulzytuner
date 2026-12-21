# Changelog

## 1.2.0

- **The box's tuners**: lulzytuner knows how many tuners each SAT>IP box has (it asks the
  box) and, on minisatip boxes, what every one is doing, other devices' use included. A
  card per box shows it live. Set how many lulzytuner may use, name the satellites on the
  inputs (28.2°E, 19.2°E...), and say which dish each tuner is wired to if it isn't every
  one. The tuners' "Satellite" is now picked from those names.
- Viewers come first: a channel that can't get a tuner waits for one ("waiting for a free
  tuner on the box") instead of failing, and a guide read using a borrowed tuner stops to
  make room. The guide is read whenever a tuner's free (retried every few seconds while
  none is), and listens in when someone's already watching its transponder.
- Only when watched: the tuner is let go about 5 seconds after the last viewer leaves
  (was a minute), so flicking through channels doesn't run the box out of tuners.

## 1.1.3

- The TV guide is read again from a tuner that's running only for DAB stations (it was
  skipped, so e.g. a lineup's guide tuner with stations ticked never read the guide).

## 1.1.2

- DAB radio: each multiplex is decoded once and shared by all its stations (it was
  once per station, each reading the whole tuner stream), and when the decoder loses
  sync it's back within a second; the stations just hear a short gap instead of
  stopping. Stations stop promptly when they're no longer wanted.

## 1.1.1

- DAB radio: stations no longer stutter. dablin's output is unbuffered (DAB+ stations
  were arriving in ~1 s clumps), every audio frame is sent straight away, and dablin
  catches up after a network hiccup instead of falling further behind.

## 1.1.0

- **DAB radio off satellite:** the DAB multiplexes sent to transmitters (ETI inside the
  DVB stream; on 28.2°E 11426H: BBC National DAB, Digital One, Sound Digital, D1
  Scotland) show up in a scan as "DAB feed". List its stations and tick them: each is a
  radio channel (playlist, HTTP link, MediaMTX, Only when watched), audio passed through
  untouched (MP2 / HE-AAC). Uses dablin and eti-tools' ts2na/na2ni, set up by install.sh.
- Settings page: live status (refreshes by itself), and the bouquet/region lists fill in
  as soon as the guide tuner has read them.
- A lineup's guide tuner reads the guide without needing a channel ticked.

## 1.0.0

First release on its own. It was Lulzycast's tuner part (Lulzycast 1.1); everything from
there carries on, plus what was being made for Lulzycast 1.2:

- **Its own HTTP streams**: `/tv/<name>.ts` per channel, `/playlist.m3u` and `/guide.xml`
  (XMLTV, channel ids = stream names), port 8091, local network only unless you open it
  up. No nginx needed.
- **Its own settings page** (port 8090), same login and security as Lulzycast's.
- MediaMTX is optional now ("output": "" = HTTP only).
- **Only when watched** per tuner: tunes while one of its channels is watched, frees the
  tuner a minute after. "also send to MediaMTX all the time" per channel.
- **Duplicate operator guide**: copies Sky UK's (bouquet and region off the satellite's
  own tables) or Freeview's whole channel list with their numbers, order and guide, and
  follows its changes. Every channel tunes on demand. Free-to-air and BISS by default;
  optionally everything, with another source per scrambled channel. Freeview untested.
- **TV guide off the air**: standard DVB EIT (incl. Freeview HD/Freesat compressed text,
  as UTF-8), Sky UK's OpenTV 7-day guide, Freesat's 7-day guide; guide tuners that borrow
  a free tuner for under a minute an hour. Checked against real 28.2°E broadcasts.
- **BISS-1** descrambling for feeds you've got a key for.
- **Older HDHomeRuns** (HDHR3 and so on) via `hdhomerun_config`.
- install.sh takes your tuners from Lulzycast 1.1 the first time and switches off its old
  tuner service.
