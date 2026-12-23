# Airflow 3.4.1 into this project's .venv, for the DAG tests. `uv run` leaves it in place.
airflow:
	uv sync --inexact
	uv pip install --python .venv -r requirements-airflow.txt

test:
	uv run python -m unittest discover -s tests -t . -v
	node --test

# Runs ONE converted flow on http://127.0.0.1:1880 (PORT=1881 for another port). One, because a deployed
# flow calls real addresses and its schedule fires. Edits stay in .nodered/<name>.json: delete it to reload.
FLOW ?=
CONVERTED ?= converted/nodered
RED_DIR ?= .nodered
nodered:
	@set -- "$(CONVERTED)"/*"$(FLOW)"*.json; \
	if [ -f "$(CONVERTED)/$(FLOW).json" ]; then set -- "$(CONVERTED)/$(FLOW).json"; fi; \
	if [ -z "$(FLOW)" ] || [ $$# -ne 1 ] || [ ! -f "$$1" ]; then \
		echo 'Load one flow: make nodered FLOW=<name, or a part that only one has>. Converted flows that match:'; \
		ls "$(CONVERTED)" 2>/dev/null | grep -F -- "$(FLOW)" | sed -n 's/\.json$$//p'; exit 1; \
	fi; \
	name=$$(basename "$$1"); mkdir -p "$(RED_DIR)"; \
	[ -f "$(RED_DIR)/$$name" ] || cp "$$1" "$(RED_DIR)/$$name"; \
	exec node node_modules/node-red/red.js --userDir "$(RED_DIR)" --settings runtime/settings.js "$$name"

.PHONY: test nodered airflow
