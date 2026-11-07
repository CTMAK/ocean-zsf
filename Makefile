.PHONY: lint-yaml

lint-yaml:
	yamllint --strict .

.PHONY: hooks-install test

hooks-install:
	git config --local core.hooksPath .githooks

test:
	python3 -W error::ResourceWarning -m unittest discover -v
