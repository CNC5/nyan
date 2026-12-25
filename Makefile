DRY_RUN_CONTAINER ?= nyan-dry-run
DRY_RUN_OUT ?= out
REANNOTATE ?= text
DRY_RUN_ARGS ?=

.PHONY: dry-run

# Replay configs against current Mongo state and copy the HTML report out of the container
dry-run:
	@docker rm -f $(DRY_RUN_CONTAINER) >/dev/null 2>&1 || true
	@mkdir -p $(DRY_RUN_OUT)
	@docker compose run --name $(DRY_RUN_CONTAINER) core python3 -m nyan.dry_run \
		--mongo-config-path configs/mongo_config.json \
		--output-path /tmp/dry_run.html \
		--reannotate $(REANNOTATE) $(DRY_RUN_ARGS); \
	status=$$?; \
	if [ $$status -eq 0 ]; then \
		docker cp $(DRY_RUN_CONTAINER):/tmp/dry_run.html $(DRY_RUN_OUT)/dry_run.html \
			&& echo "Report copied to $(DRY_RUN_OUT)/dry_run.html" || status=$$?; \
	fi; \
	docker rm $(DRY_RUN_CONTAINER) >/dev/null; \
	exit $$status
