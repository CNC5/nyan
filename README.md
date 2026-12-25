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

## Dry run

To check config changes (e.g. filter rules in `configs/annotator_config.json`) against the current Mongo state without posting anything or writing to Mongo:
```
docker compose run --rm -v "$PWD/out:/out" core python3 -m nyan.dry_run --mongo-config-path configs/mongo_config.json --output-path /out/dry_run.html
```
Or use `make dry-run`, which runs the same check and copies the report to `out/dry_run.html` (override with `DRY_RUN_OUT=...`; pass `REANNOTATE=full` or extra flags via `DRY_RUN_ARGS="--issue main"`).
It prints a summary and writes an HTML report with the messages that would be posted (labelled NEW or UPDATE), and a filter report: docs newly skipped, text diffs against cached annotations, and the number of docs each `rm_substrings`/`skip_substrings` rule matched.
By default cached docs only get their text steps re-run; pass `--reannotate full` to recompute embeddings and categories too.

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
