DRY_RUN_CONTAINER ?= nyan-dry-run
DRY_RUN_OUT ?= out
REANNOTATE ?= text
DRY_RUN_ARGS ?=
# Discovery JSON to try candidates from; ADD skips the picker (e.g. ADD="1 3", ADD=all)
DISCOVERY ?=
ADD ?=
DISCOVER_CONTAINER ?= nyan-discover-channels
DISCOVER_OUT ?= out
DISCOVER_ARGS ?=

.PHONY: dry-run discover-channels

# Replay configs against current Mongo state and copy the HTML report out of the container
dry-run:
	@docker rm -f $(DRY_RUN_CONTAINER) >/dev/null 2>&1 || true
	@mkdir -p $(DRY_RUN_OUT)
	@docker compose run --name $(DRY_RUN_CONTAINER) \
		$(if $(DISCOVERY),-v "$(abspath $(DISCOVERY)):/tmp/discovery.json:ro") \
		core python3 -m nyan.dry_run \
		--mongo-config-path configs/mongo_config.json \
		--output-path /tmp/dry_run.html \
		--reannotate $(REANNOTATE) $(DRY_RUN_ARGS) \
		$(if $(DISCOVERY),--discovery-path /tmp/discovery.json $(if $(ADD),--add "$(ADD)")); \
	status=$$?; \
	if [ $$status -eq 0 ]; then \
		docker cp $(DRY_RUN_CONTAINER):/tmp/dry_run.html $(DRY_RUN_OUT)/dry_run.html \
			&& echo "Report copied to $(DRY_RUN_OUT)/dry_run.html" || status=$$?; \
	fi; \
	docker rm $(DRY_RUN_CONTAINER) >/dev/null; \
	exit $$status

# Suggest untracked channels referenced by crawled posts; local channels.json is mounted so no rebuild is needed
discover-channels:
	@docker rm -f $(DISCOVER_CONTAINER) >/dev/null 2>&1 || true
	@mkdir -p $(DISCOVER_OUT)
	@docker compose run --name $(DISCOVER_CONTAINER) \
		-v "$(CURDIR)/channels.json:/app/channels.json:ro" \
		core python3 -m nyan.discover_channels \
		--mongo-config-path configs/mongo_config.json \
		--output-path /tmp/discover_channels.html $(DISCOVER_ARGS); \
	status=$$?; \
	if [ $$status -eq 0 ]; then \
		docker cp $(DISCOVER_CONTAINER):/tmp/discover_channels.html $(DISCOVER_OUT)/discover_channels.html \
			&& docker cp $(DISCOVER_CONTAINER):/tmp/discover_channels.json $(DISCOVER_OUT)/discover_channels.json \
			&& echo "Report copied to $(DISCOVER_OUT)/discover_channels.html and .json" || status=$$?; \
	fi; \
	docker rm $(DISCOVER_CONTAINER) >/dev/null; \
	exit $$status
