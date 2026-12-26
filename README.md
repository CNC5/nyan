# НЯН

[![Tests Status](https://github.com/NyanNyanovich/nyan/actions/workflows/python.yml/badge.svg)](https://github.com/NyanNyanovich/nyan/actions/workflows/python.yml)
[![https://t.me/nyannews](https://img.shields.io/badge/Telegram-nyannews-blue.svg?logo=telegram)](https://t.me/nyannews)
[![License](https://img.shields.io/github/license/NyanNyanovich/nyan)](https://github.com/NyanNyanovich/nyan/blob/master/LICENSE)

<img width="1189" alt="изображение" src="https://user-images.githubusercontent.com/104140467/193427932-f5b3ecdd-835f-493f-9901-553c03bdff9b.png">

НЯН (Nyan) is a news aggregator that scrapes news from different Telegram channels, clusters similar posts, and forms a united feed. All sources are split into several groups, so anyone can understand whether they can trust them.

Channel itself: [NyanNews](https://t.me/nyannews)

Extensive description (in Russian): [Whitepaper](https://telegra.ph/NYAN-Whitepaper-04-03)

Detailed instruction (in Russian): [Как поднять свой НЯН](https://github.com/NyanNyanovich/nyan/wiki/%D0%9A%D0%B0%D0%BA-%D0%BF%D0%BE%D0%B4%D0%BD%D1%8F%D1%82%D1%8C-%D1%81%D0%B2%D0%BE%D0%B9-%D0%9D%D0%AF%D0%9D)


## Docker compose setup

1. Install Docker and Docker Compose.
> Docker instructions: https://docs.docker.com/engine/install \
> Docker Compose instructions: https://docs.docker.com/compose/install

2. Clone the repository.
```
git clone https://github.com/NyanNyanovich/nyan
```

3. Go to the repository directory.
```
cd nyan
```

4. List the issues in
> [configs/client_config.json](https://github.com/NyanNyanovich/nyan/blob/main/configs/client_config.json)
> and set the Telegram bot token and channel ids in `.env` (see `.env.example`)

6. Run everything.
> [!NOTE]
> `core` Dockerfile fetches all models during build with `python3 -m nyan.preloader`, so containers start without downloading anything. \
> Model revisions are pinned in `configs/annotator_config.json`, and the image runs with `HF_HUB_OFFLINE=1`. \
> To skip build-time fetching, remove the `RUN python3 -m nyan.preloader ...` and `ENV HF_HUB_OFFLINE=1` instructions. \
> Outside Docker, run `python3 -m nyan.preloader` once to fetch the models.
```
docker compose up -d
```

## Load limits

Every `nyan` process (daemon, dry run, discovery, preloader) applies load limits on startup, before numpy/torch load:
- `NYAN_THREADS` caps the OpenMP/BLAS/tokenizer threads used by embedding, classification and clustering. The default is half the available CPUs (CPU affinity and cgroup quota, e.g. a kubernetes CPU limit); `0` disables the cap.
- `NYAN_PRIORITY` sets CPU and IO priority: `idle` (default: `SCHED_IDLE`, nice 19 and the idle IO class, so it only uses CPU and disk nothing else wants), `low` (nice 19, lowest best-effort IO) or `normal`.

Set them in `.env` (see `.env.example`). On a busy host, `idle` can delay the daemon's posts; use `low` if that matters.

## Dry run

To check config changes (e.g. filter rules in `configs/annotator_config.json`) against the current Mongo state without posting anything or writing to Mongo:
```
docker compose run --rm -v "$PWD/out:/out" core python3 -m nyan.dry_run --mongo-config-path configs/mongo_config.json --output-path /out/dry_run.html
```
Or use `make dry-run`, which runs the same check and copies the report to `out/dry_run.html` (override with `DRY_RUN_OUT=...`; pass `REANNOTATE=full` or extra flags via `DRY_RUN_ARGS="--issue main"`).
It prints a summary and writes an HTML report with the messages that would be posted (labelled NEW or UPDATE), and a filter report: docs newly skipped, text diffs against cached annotations, and the number of docs each `rm_substrings`/`skip_substrings` rule matched.
By default cached docs only get their text steps re-run; pass `--reannotate full` to recompute embeddings and categories too.

To keep memory down next to a running `core`, the dry run loads the embedder and CLIP only when some doc needs full annotation (with the default `REANNOTATE=text` and an up-to-date daemon, never), and frees them before clustering, so model and clustering memory do not add up.
`make dry-run` runs in the `tools` compose service, capped at `DRY_RUN_MEMORY` (default `3g`, e.g. `make dry-run DRY_RUN_MEMORY=4g`), so running out of memory kills only the dry run and not other workloads on the host. The summary prints the peak memory used, to help pick the cap.

To see what candidate channels from `make discover-channels` would change, pass its JSON:
```
make dry-run DISCOVERY=out/discover_channels.json
```
It lists the candidates and asks which to add (`1 3 5`, `2-4`, names, `all`, or Enter for none); `ADD="1 3"` or `ADD=all` skips the prompt.
Picked channels are crawled with the crawler's spider and throttling settings into the separate `candidate_documents` / `candidate_crawler_state` collections, which the daemon never reads, and are added to the replay as if they were in `channels.json`.
Messages that include candidate docs are labelled `+candidates: ...`, and the summary shows per candidate how many docs were fetched, survived filtering and made it into messages.
Groups come from each candidate's `entry` in the JSON; edit them there first, otherwise the `TODO` placeholder falls back to `default_groups`.
The core image needs a rebuild (`docker compose build core`) to include the crawler code.

### Dry run on another machine

When the core host has no memory to spare, snapshot the slice of Mongo a dry run reads and replay it elsewhere. On the core host (only light disk reads, at the lowest CPU and IO priority, no models):
```
make snapshot                     # writes out/snapshot/: documents and annotations of the last documents_offset, clusters of the last clusters_offset
rsync -a out/snapshot/ other-host:nyan/out/snapshot/
```
On the other machine (a clone of the repo, Docker, `docker compose build core`, and a `.env` copied from `.env.example`; no tokens needed):
```
make restore-snapshot SNAPSHOT=out/snapshot
make dry-run SNAPSHOT=out/snapshot          # also works with DISCOVERY=... for candidates
```
The snapshot is restored into a separate `snapshot` database (`configs/mongo_snapshot_config.json`), so the live `main` database is never touched, even if this runs on the core host by mistake, and candidate crawls land in that machine's Mongo.
With `SNAPSHOT` set, the dry run replays as of the moment the snapshot was taken (`--current-ts`), so the time windows match what the daemon saw. Restore again, or take a new snapshot, to refresh.

## Channel discovery

To find public channels that tracked channels forward from, reply to or link to, but that are not in `channels.json` yet:
```
make discover-channels
```
It reads raw documents from Mongo (read-only), ranks candidates by the number of distinct tracked channels referencing them, checks that each has a web preview at `t.me/s/<name>` (required by the crawler), and writes `out/discover_channels.html` with a ready-to-paste `channels.json` snippet, plus `out/discover_channels.json` for trying candidates in `make dry-run` (see above).
The local `channels.json` is mounted into the container, so channels you just added drop out of the list without a rebuild.
Defaults are the last 168 hours and at least 2 sources; override via `DISCOVER_ARGS="--hours 24 --min-sources 1 --limit 50 --no-check-preview"` (report location via `DISCOVER_OUT=...`).

## Kubernetes setup

Assuming you already have a running kubernetes cluster.

1. Clone the repository.
```
git clone https://github.com/NyanNyanovich/nyan
```

2. Go to the kubernetes directory.
```
cd nyan/kubernetes
```

4. Provide Telegram API credentials to
> [../configs/client_config.json](https://github.com/NyanNyanovich/nyan/blob/main/configs/client_config.json)

3. Prepare configmaps and secret (entire [configs/client_config.json](https://github.com/NyanNyanovich/nyan/blob/main/configs/client_config.json) is stored as a secret).
```
bash generate-configs.sh
```

4. Apply kubernetes configuration.
> [!WARNING]
> Default setup assumes you have a ceph filesystem named `ceph-filesystem`. \
> If that is not the case modify [mongo/mongo-pvc.yaml](https://github.com/NyanNyanovich/nyan/blob/main/kubernetes/mongo/mongo-pvc.yaml) to suit your needs.
```
kubectl apply -f ns.yaml
kubectl apply -f mongo/
kubectl apply -f configs/
kubectl apply -f nyan/
```
---
> [!IMPORTANT]
> Secrets are never stored in `configs/`. Copy `.env.example` to `.env` and fill it in: it is loaded automatically for local runs, passed to the `core` container by docker compose (`env_file`) and turned into the `nyan-env` Secret by kustomize.
> The sender requires `TELEGRAM_BOT_TOKEN` (`TELEGRAM_BOT_TOKEN_<ISSUE>` overrides it for a single issue) and `TELEGRAM_CHANNEL_ID_<ISSUE>` for every issue; `TELEGRAM_DISCUSSION_ID_<ISSUE>` is optional.

> [!TIP]
> You can provide `OPENAI_API_KEY` environment variable in the `core` container to use LLM-related features for both deployment scenarios.
> The key is optional for the crawler and sender: without it they run as usual and only skip the per-cluster "other details" diffs.
> Tools that cannot work without it (`nyan.topics`, `scripts/annotate_categories.py`) exit at startup if it is missing.
