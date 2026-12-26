DRY_RUN_CONTAINER ?= nyan-dry-run
DRY_RUN_OUT ?= out
REANNOTATE ?= text
# Hard memory cap for the dry run container (docker size, e.g. 3g, 2500m)
DRY_RUN_MEMORY ?= 3g
DRY_RUN_ARGS ?=
# Discovery JSON to try candidates from; ADD skips the picker (e.g. ADD="1 3", ADD=all)
DISCOVERY ?=
ADD ?=
DISCOVER_CONTAINER ?= nyan-discover-channels
DISCOVER_OUT ?= out
DISCOVER_ARGS ?=
MONGO_CONTAINER ?= mongo
SNAPSHOT_DIR ?= out/snapshot
# Snapshot directory (from make snapshot) to restore, and to replay in make dry-run
SNAPSHOT ?=

.PHONY: dry-run discover-channels snapshot restore-snapshot

# Read a string or number field from a config file: $(call config_field,file,key)
config_field = sed -n 's/.*"$(2)": *"\{0,1\}\([^",]*\)"\{0,1\}.*/\1/p' $(1)

# Replay configs against current Mongo state and copy the HTML report out of the container
dry-run:
	@docker rm -f $(DRY_RUN_CONTAINER) >/dev/null 2>&1 || true
	@mkdir -p $(DRY_RUN_OUT)
	@TOOLS_MEMORY=$(DRY_RUN_MEMORY) docker compose run --name $(DRY_RUN_CONTAINER) \
		$(if $(DISCOVERY),-v "$(abspath $(DISCOVERY)):/tmp/discovery.json:ro") \
		tools python3 -m nyan.dry_run \
		--mongo-config-path $(if $(SNAPSHOT),configs/mongo_snapshot_config.json --current-ts $$(cat $(SNAPSHOT)/snapshot_ts),configs/mongo_config.json) \
		--output-path /tmp/dry_run.html \
		--reannotate $(REANNOTATE) $(DRY_RUN_ARGS) \
		$(if $(DISCOVERY),--discovery-path /tmp/discovery.json $(if $(ADD),--add "$(ADD)")); \
	status=$$?; \
	if [ $$status -eq 0 ]; then \
		docker cp $(DRY_RUN_CONTAINER):/tmp/dry_run.html $(DRY_RUN_OUT)/dry_run.html \
			&& echo "Report copied to $(DRY_RUN_OUT)/dry_run.html" || status=$$?; \
	fi; \
	[ $$status -eq 137 ] && echo "Dry run was killed (exit 137), most likely by its $(DRY_RUN_MEMORY) memory cap; raise DRY_RUN_MEMORY if the host has room" >&2; \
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
	[ $$status -eq 137 ] && echo "Discovery was killed (exit 137), most likely out of memory" >&2; \
	docker rm $(DISCOVER_CONTAINER) >/dev/null; \
	exit $$status

# Dump the slice of Mongo a dry run reads (documents and annotations in the documents
# window, clusters in the clusters window) at the lowest priority, to replay elsewhere
snapshot:
	@mkdir -p $(SNAPSHOT_DIR)
	@set -e; now=$$(date +%s); \
	db=$$($(call config_field,configs/mongo_config.json,database_name)); \
	docs_from=$$((now - $$($(call config_field,configs/daemon_config.json,documents_offset)))); \
	clusters_from=$$((now - $$($(call config_field,configs/daemon_config.json,clusters_offset)))); \
	for spec in \
		"$$($(call config_field,configs/mongo_config.json,documents_collection_name)) pub_time $$docs_from" \
		"$$($(call config_field,configs/mongo_config.json,annotated_documents_collection_name)) pub_time $$docs_from" \
		"$$($(call config_field,configs/mongo_config.json,clusters_collection_name)) create_time $$clusters_from"; do \
		set -- $$spec; \
		docker exec $(MONGO_CONTAINER) ionice -c 3 nice -n 19 mongodump --db $$db --collection $$1 \
			--query "{\"$$2\": {\"\$$gte\": $$3}}" --archive --gzip > $(SNAPSHOT_DIR)/$$1.archive.gz; \
	done; \
	echo $$now > $(SNAPSHOT_DIR)/snapshot_ts; \
	du -ch $(SNAPSHOT_DIR)/*.archive.gz; \
	echo "Snapshot of $$db as of $$now in $(SNAPSHOT_DIR); copy it over, then make restore-snapshot SNAPSHOT=<dir>"

# Load a snapshot into the separate "snapshot" database (configs/mongo_snapshot_config.json);
# the live database is never touched, previous snapshot collections are replaced
restore-snapshot:
	@test -f "$(or $(SNAPSHOT),$(SNAPSHOT_DIR))/snapshot_ts" \
		|| { echo "No snapshot in $(or $(SNAPSHOT),$(SNAPSHOT_DIR)), set SNAPSHOT=<dir from make snapshot>" >&2; exit 1; }
	@docker compose up -d mongodb
	@set -e; for f in $(or $(SNAPSHOT),$(SNAPSHOT_DIR))/*.archive.gz; do \
		docker exec -i $(MONGO_CONTAINER) mongorestore --archive --gzip --drop \
			--nsFrom '$$db$$.$$coll$$' --nsTo 'snapshot.$$coll$$' < $$f; \
	done; \
	echo "Restored as of $$(cat $(or $(SNAPSHOT),$(SNAPSHOT_DIR))/snapshot_ts); run make dry-run SNAPSHOT=$(or $(SNAPSHOT),$(SNAPSHOT_DIR))"
