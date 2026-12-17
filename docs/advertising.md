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
with a spreadsheet and a report to print or save as a PDF for the brand. Photos and
videos taken in store can be added to it.

It's counted from what each screen says it's playing, every 20 seconds or so. Time a
screen is off or offline isn't counted. It's what the player reports, not a picture
of the glass, which is why the photos and videos are there.

For the billboard it's the hours Creator was running our page, with a picture an hour
from the Mac that drives it.

### Photos and videos from the store

On the booking's proof page, under **Photos and videos**:

1. Type a caption first if you want one: when and where it was taken, such as
   "Mon 15 Dec, 2 pm, by the entrance". It goes on everything you add next.
2. **Add photos** or **Add video**, and pick the files the phone made. A video goes
   up in pieces; keep the page open until it says it's done.

A caption can be changed afterwards with the pencil. A video with no caption shows when
it was filmed, if the phone recorded that.

Phones film in a format (HEVC) that many browsers can't play, so each video is
converted to an ordinary MP4 after it arrives. That takes a few minutes. Until then
the CMS says so, and the phone's own file can still be downloaded. If converting fails,
the card says why and has **Try again**.

The brand's report shows each video as a picture with a link to watch it. The link
plays without signing in to the CMS, so the brand can open it. It's a long random
address that can't be guessed, and it stops working when the video is removed. The
globe button copies it.

#### One-time setup for videos

Videos are kept in the media bucket, not with the CMS's own files. The CMS's service
account can only read the bucket until it's given this (variables as in
`jobs/screen_copies/README.md`):

```powershell
gcloud storage buckets add-iam-policy-binding gs://$B --member="serviceAccount:$PN-compute@developer.gserviceaccount.com" --role=roles/storage.objectUser --condition='expression=resource.name.startsWith("projects/_/buckets/screens-app-v2-media/objects/ad_proof/"),title=proof-of-play-videos'
```

That lets it add and remove files under `ad_proof/` only. Without it, **Add video**
says the server isn't allowed to store videos yet. Converting uses the screen-copies
job, which the CMS can already start; point the job at the new image once this is
merged (see that README).

## Who can use it

| | Owner | Super admin | Admin | Manager |
|---|---|---|---|---|
| See bookings and proof | Yes | Yes | Yes | Yes |
| Book, confirm, pause | Yes | Yes | Yes | |
| Add photos and videos | Yes | Yes | Yes | |
| Billboard | Yes | | | |

## How it's built

| | |
|---|---|
| `advertising.py` | The rules: bookings, the day's mix, counting plays, the report |
| `serve.py` | `/api/ads`, and a thread that checks every 15 seconds |
| `stitched_loop.py` | Plans and stitches a loop |
| `jobs/screen_copies/loop_job.py` | Makes a loop in the screen-copies job, off the CMS server |
| `jobs/screen_copies/proof_video_job.py` | Converts a video from the store, in the same job |
| `advertising.json` | Placements, bookings, loops, and the list of photos and videos |
| `ad_proof/` | What played, one small file per placement per day, plus the photos |

A loop is saved in the media bucket as `v/<sha256>.mp4`, with `loops/<key>.json` to
say how it went. The key comes from the videos and their shares, so the same mix is
only ever made once, and a changed mix always has a new address (the Samsung
screens keep a video by its address).

A video from the store is saved in the media bucket under `ad_proof/<key>/`, where the
key is 32 random hex characters:

| | |
|---|---|
| `original.<ext>` | The phone's own file, as it was sent |
| `video.mp4` | H.264, at most 1920 on the long side and 30 frames a second, HDR toned down, location and other details removed |
| `poster.jpg` | A still from a second in, for the CMS and the report |
| `result.json` | How converting went, which the CMS checks every 15 seconds |

The page sends a video in 8 MB pieces (one request to Cloud Run can't be over 32 MB).
The server passes each piece straight on to the bucket as a resumable upload, so a
video is never held whole on the server or on `/data`. Once it's all there, the CMS
starts the screen-copies job with `AD_PROOF_VIDEO_SPEC`, and the 1-CPU server does
none of the converting. `/proof/<key>.mp4` and `/proof/<key>.jpg` are the brand's
links; the key is masked in the server's logs.

**Trying it locally:** with no `SCREENS_MEDIA_BUCKET`, videos go to
`ad_proof/bucket/` in the state folder instead, laid out the same way. Nothing converts
them by itself: the server prints the command that does, which runs
`proof_video_job.py --local` (it needs `ffmpeg` and `ffprobe`).
