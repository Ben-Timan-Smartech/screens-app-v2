# Advertising

**Advertising** in the CMS is where brands are booked onto our screens, and where
the proof that they played comes from.

- A **placement** is a set of screens we sell time on, such as the Holt columns.
  It's a sync group, plus our own videos for the time nobody has booked.
- A **booking** is a brand, its videos, its share of the loop, and its first and
  last day. A draft does nothing. **Confirm** puts it on screen by itself on the
  first day, and takes it off after the last.

The Times Square billboard is listed here too. Its bookings stay in the Billboard
Scheduler; only its proof of play is kept here.

## Booking a brand

1. Add the brand's videos to the library (Drive, under Brand Content). They need
   their screen copies first, which are made within the hour.
2. **Advertising > New booking**: brand, dates, share and videos. The strip shows
   who plays when. If the day is over 100%, or a video isn't ready, it says so.
3. **Confirm**. The loop is made up to a week ahead of the day it's needed. Use
   **Watch the loop** to see it first.

Shares not booked go to our own videos (**Screens and our videos** on the card).

## What the screens do

- All the brands are stitched into one video, because screens in a sync group are
  only exactly in step on a single stored video. `stitched_loop.py` shares the time
  out: up to 4 minutes, under 80 MB.
- The day changes at midnight where the screens are. What was on before stays on
  until the new loop is ready, so a failed loop never blanks a screen.
- When the last booking ends, or the placement is paused, each screen goes back to
  the playlist it had before.
- If someone changes a screen's playlist by hand, it's left alone and the card says
  so. **Put the loop back** undoes that.
- An event (Events Mode) plays over the loop, and the loop comes back afterwards.

## Proof of play

**Proof of play** on a booking shows plays and time on screen, by day and by screen,
with a spreadsheet and a report to print or save as a PDF for the brand. Photos taken
in store can be added to it.

It's counted from what each screen says it's playing, every 20 seconds or so. Time a
screen is off or offline isn't counted. It's what the player reports, not a picture
of the glass, which is why the photos are there.

Each screen is counted on its own. The headline figures are **one screen's day**:
plays and time on screen a day, averaged over whole days (today is left out until
it's over). "All screens" adds the screens up, so 12 screens showing a brand for
3 hours is 36 hours, which is why it isn't the headline. Each day also shows when
the first screen came on and the last went off.

Set the store's **opening hours** on the placement (Store opens, Store closes, in the
store's own time). Then nothing played while the store is shut is counted, such as
a screen left on overnight. Days counted before the hours were set say so in the
report.

For the billboard it's the hours Creator was running our page, with a picture an hour
from the Mac that drives it.

## Who can use it

| | Owner | Super admin | Admin | Manager |
|---|---|---|---|---|
| See bookings and proof | Yes | Yes | Yes | Yes |
| Book, confirm, pause | Yes | Yes | Yes | |
| Billboard | Yes | | | |

## How it's built

| | |
|---|---|
| `advertising.py` | The rules: bookings, the day's mix, counting plays, the report |
| `serve.py` | `/api/ads`, and a thread that checks every 15 seconds |
| `stitched_loop.py` | Plans and stitches a loop |
| `jobs/screen_copies/loop_job.py` | Makes a loop in the screen-copies job, off the CMS server |
| `advertising.json` | Placements, bookings and loops, beside the other CMS state |
| `ad_proof/` | What played, one small file per placement per day, plus the photos |

A loop is saved in the media bucket as `v/<sha256>.mp4`, with `loops/<key>.json` to
say how it went. The key comes from the videos and their shares, so the same mix is
only ever made once, and a changed mix always has a new address (the Samsung
screens keep a video by its address).
