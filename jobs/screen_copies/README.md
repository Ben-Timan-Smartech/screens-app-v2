# screen-copies (storage plan steps 1–2)

Ben approved this on 04/12/2026: Google Drive keeps the originals, untouched; a screen-ready copy of every brand video goes into a Cloud Storage bucket; and screens play the copies. The plan is in the vault at `projects/Screens App/structure-plan.md`.

This job makes the copies. The Screens server (`serve.py`, using `media_copies.py`) serves them behind the same `/media/<driveId>` link every screen already uses, so no app update is needed.

## What the job does

For every video under `Smartech/Screens/Brand Content`, using the shared recipe (`video-recipe.json`, the same recipe the CMS uploads and the Brand Asset Manager use):

| Case | What happens |
|---|---|
| Already copied (same Drive md5, same recipe version) | Skipped |
| An `.mp4` that already passes the recipe | **as-is**: copied byte for byte |
| Right picture and sound, but not web-optimised or not `.mp4` | **repack**: lossless |
| Anything else | **encode** with the recipe |

Every result is checked against the recipe before it's stored.

- **Copies** are written as `v/<sha256>.mp4`. They're immutable and cached for a year.
- **Records** are written as `copies/<driveId>.json`. The facts are also in the object metadata, so one listing loads them all.
- **Failures** are written as `errors/<driveId>.json`, and the job carries on with the next file. A file that failed is tried again after a day, or straight away if the file or the recipe changes, so the hourly run doesn't re-encode a broken file every hour. A file asked for by ID (`SCREEN_COPIES_DRIVE_IDS`) is always tried.
- **Skipped:** names containing "LED" (LED-panel masters), and `old` / `archive` / `raw` folders, as in the library scan.
- **Big originals are never downloaded into `/tmp`**, which is memory on Cloud Run. ffmpeg reads Drive over HTTPS with Range requests.
- **Tasks:** files are shared between tasks by a hash of the Drive ID. Re-running is safe.

## One-time setup

Ben, or someone with owner rights, runs these. Use PowerShell with the bundled Python (see memory `gcs_write_rate_limit.md`). Every command passes `--project screens-app-v2`.

```powershell
$P = "screens-app-v2"
$R = "europe-west1"                      # where the Screens service and this job run
$B = "screens-app-v2-media"
$PN = (gcloud projects describe $P --format="value(projectNumber)")
```

### 1. The bucket

```powershell
gcloud storage buckets create gs://$B --project $P --location europe-west2 --uniform-bucket-level-access --default-storage-class STANDARD
```

- **Region:** europe-west2 (London), as in the plan. The service runs in europe-west1, so bytes the server streams (proxy mode) cross regions at about $0.02/GB. If you'd rather avoid that, use `--location europe-west1`; nothing else changes.
- **Object versioning** is not needed: copies never change, and records are rebuilt by the job.

### 2. Public, unguessable links (Ben 04/12: public until every screen runs the newer app)

Copies get a GET-only role for everyone. That is deliberately not `objectViewer`, which would also let anyone list the bucket and so find every copy's name.

```powershell
gcloud iam roles create publicObjectReader --project $P --title "Public object reader" --permissions storage.objects.get
gcloud storage buckets add-iam-policy-binding gs://$B --member=allUsers --role="projects/$P/roles/publicObjectReader"
```

If this is refused, an organisation policy is blocking public access (`storage.publicAccessPrevention`, or domain-restricted sharing `iam.allowedPolicyMemberDomains`). You can either:
- ask the Google Workspace / Cloud org admin to exempt this bucket or project; or
- skip public links. Set `SCREENS_MEDIA_LINKS=private` on the service (step 6). Screens then always get copies streamed through `/media`, which is still served from the bucket rather than Drive; only the store-by-store "redirect" switch is unavailable.

**Later, when all screens run the newer app:** remove the allUsers binding and set `SCREENS_MEDIA_LINKS=private`. Nothing else has to change.

### 3. Service accounts

```powershell
# The job's own identity: writes copies and records.
gcloud iam service-accounts create screen-copies --project $P --display-name "Screen copies job"
gcloud storage buckets add-iam-policy-binding gs://$B --member="serviceAccount:screen-copies@$P.iam.gserviceaccount.com" --role=roles/storage.objectAdmin
# It reads Drive with the same Drive key the server uses (Secret drive-credentials).
gcloud secrets add-iam-policy-binding drive-credentials --project $P --member="serviceAccount:screen-copies@$P.iam.gserviceaccount.com" --role=roles/secretmanager.secretAccessor

# The Screens service's runtime identity (the default compute SA) reads records + copies.
gcloud storage buckets add-iam-policy-binding gs://$B --member="serviceAccount:$PN-compute@developer.gserviceaccount.com" --role=roles/storage.objectViewer
```

The server and the job reach Cloud Storage with their runtime service account, through the metadata server. They deliberately don't use `GOOGLE_APPLICATION_CREDENTIALS`, which is the Drive key.

### 4. The image, built from main only

**Deploy only from origin/main** (memory `deploys_from_main_only.md`): the image is built by a trigger on `main`, never from a local tree.

```powershell
gcloud artifacts repositories create screens --project $P --location $R --repository-format docker
gcloud builds triggers create github --project $P --name screen-copies-image --repo-owner Ben-Timan-Smartech --repo-name screens-app-v2 --branch-pattern '^main$' --build-config jobs/screen_copies/cloudbuild.yaml --included-files 'jobs/screen_copies/**,media_copies.py,video_recipe.py,video-recipe.json,stitched_loop.py,drive_client.py,requirements.txt'
```

After the PR merges, the trigger builds `europe-west1-docker.pkg.dev/screens-app-v2/screens/screen-copies:<commit SHA>`. Check it with:

```powershell
gcloud builds list --project $P --limit 3 --format="value(substitutions.SHORT_SHA,status)"
```

If you must build by hand, do it from a clean worktree of `origin/main` at a known SHA. Never use the working tree.

### 5. The job

`<SHA>` is the commit the trigger built. Use the same Brand Content folder ID as the service's `SCREENS_DRIVE_BRANDS_ID`.

```powershell
gcloud run jobs create screen-copies --project $P --region $R `
  --image "europe-west1-docker.pkg.dev/$P/screens/screen-copies:<SHA>" `
  --tasks 10 --parallelism 10 --cpu 4 --memory 16Gi --task-timeout 24h --max-retries 1 `
  --service-account "screen-copies@$P.iam.gserviceaccount.com" `
  --set-secrets "/secrets/drive-credentials.json=drive-credentials:latest" `
  --set-env-vars "SCREENS_MEDIA_BUCKET=$B,SCREENS_DRIVE_BRANDS_ID=<Brand Content folder ID>,GOOGLE_APPLICATION_CREDENTIALS=/secrets/drive-credentials.json"
```

Run it in three stages: a dry run, then one brand, then everything.

```powershell
# 1. Dry run on one brand: decides and encodes, uploads nothing; read the log.
gcloud run jobs execute screen-copies --project $P --region $R --tasks 1 --update-env-vars "SCREEN_COPIES_DRY_RUN=1,SCREEN_COPIES_BRANDS=Moza"
# 2. One brand for real.
gcloud run jobs execute screen-copies --project $P --region $R --tasks 1 --update-env-vars "SCREEN_COPIES_BRANDS=Moza"
# 3. Everything (~1,778 videos).
gcloud run jobs execute screen-copies --project $P --region $R
```

Logs: `gcloud logging read 'resource.type="cloud_run_job" resource.labels.job_name="screen-copies"' --project $P --freshness 1h --limit 200`

**Copying single files:** set `SCREEN_COPIES_DRIVE_IDS=id1,id2` with `--tasks 1`.

### 6. Turn it on in the Screens service

Do this once the server code from this PR is deployed from main. It keeps the pinned single instance (memory `cloud_run_config.md`).

```powershell
gcloud run services update screens-app-v2 --project $P --region $R --min-instances=1 --max-instances=1 --update-env-vars "SCREENS_MEDIA_BUCKET=$B"
```

The server loads the copy records at start and every 5 minutes. `/media/<driveId>` then serves the copy, falling back to Drive when there's no copy or the Drive file has changed since. Settings → Drive shows "Screen copies: N of M ready".

### 7. New and changed files, every hour

```powershell
gcloud iam service-accounts create screen-copies-scheduler --project $P --display-name "Runs screen-copies"
gcloud run jobs add-iam-policy-binding screen-copies --project $P --region $R --member="serviceAccount:screen-copies-scheduler@$P.iam.gserviceaccount.com" --role=roles/run.invoker
gcloud run jobs add-iam-policy-binding screen-copies --project $P --region $R --member="serviceAccount:screen-copies-scheduler@$P.iam.gserviceaccount.com" --role=roles/run.jobsExecutorWithOverrides
gcloud scheduler jobs create http screen-copies-hourly --project $P --location $R --schedule "17 * * * *" --time-zone "Europe/London" `
  --uri "https://run.googleapis.com/v2/projects/$P/locations/$R/jobs/screen-copies:run" --http-method POST `
  --headers "Content-Type=application/json" --message-body '{"overrides":{"taskCount":2}}' `
  --oauth-service-account-email "screen-copies-scheduler@$P.iam.gserviceaccount.com"
```

The second role is needed because the schedule sets `taskCount`: `run.invoker` alone can start the job but not with overrides, and the scheduler gets a 403 (seen 04/12/2026).

Each hourly run lists Drive and the records, skips everything already copied, and copies only what's new or changed. Most hours that takes a minute.

## Delivery per store

- **proxy (default):** `/media` streams the copy from the bucket through the server.
- **redirect:** the server answers `/media` with a 302 to the copy in the bucket, so the bytes skip the server. The screen's playlist links gain `?via=bucket`.
  - Playlist links are not the bucket URL itself: the player sends its device token as an `Authorization` header on every request, which Cloud Storage would refuse.
  - OkHttp drops `Authorization` when it follows a redirect to another host, and keeps `Range`.

Set it per store or per screen with `POST /api/media-delivery {storeId|deviceId, mode}` (`settings.edit`), or from the store list in Settings → Drive.

Switch one store at a time. Test one screen first, because some store networks only allow our CMS address. A screen that can't reach `storage.googleapis.com` stays on proxy.

## Cost (estimates, Cloud Run jobs tier-1 pricing, europe-west1)

| Item | Estimate |
|---|---|
| First batch | About 448 real encodes (~7 hours of video) plus ~1,330 repacks/as-is copies (~100 GB read from Drive). A 4 vCPU / 16 GiB task costs about $0.37 an hour, so expect roughly 10–20 task-hours, about **$4–8 (£3–6)** |
| Storage | 60–80 GB of copies at about $0.023/GB-month, **under £2 a month** |
| Hourly runs | A minute or two of 2 tasks, **pennies a day** |
| Downloads | Move from the Cloud Run bill to the storage bill at a similar rate |

In proxy mode with a London bucket, add about $0.02/GB for crossing regions. Cloud CDN is not needed while tablets keep their own copies.

## Advertising loops

The CMS also runs this job to stitch one advertising loop, by setting `AD_LOOP_SPEC` (see `loop_job.py` and `docs/advertising.md`). It then makes that loop and stops, without looking at Drive. The CMS starts it with its own service account, which needs to be allowed to run the job with overrides.

In the same way, `AD_PROOF_VIDEO_SPEC` converts one video filmed in store for a brand's proof of play (`proof_video_job.py`): the phone's file in `ad_proof/<key>/` becomes `video.mp4` and `poster.jpg` beside it. It only ever reads and writes under `ad_proof/`.

After a change to this folder or `stitched_loop.py` is merged, point the job at the new image, or it carries on running the old one:

```powershell
gcloud run jobs update screen-copies --project $P --region $R --image "europe-west1-docker.pkg.dev/$P/screens/screen-copies:<SHA>"
```

## Local trial (no cloud)

```powershell
python jobs/screen_copies/main.py --local-in <folder of videos, one level of brand folders> --local-out <empty folder>
```

This writes the same `v/`, `copies/` and `errors/` layout into the output folder.
