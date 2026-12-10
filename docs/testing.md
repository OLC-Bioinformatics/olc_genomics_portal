# Running the portal tests

The portal test database is a dedicated PostgreSQL 16 container. It is not
connected to the production database, and its port is not published to the
host or other Compose projects.

From `olc_genomics_portal`, start the isolated test database:

```sh
docker compose -p foodport-test -f docker-compose-test.yml up -d postgres
```

Run the default test suite with coverage:

```sh
docker compose -p foodport-test -f docker-compose-test.yml run --build --rm test-runner
```

The runner uses `config.settings.test`, creates its own `test_foodport_test`
database, and reports coverage when the tests pass. Use `--build` on a clean
checkout if the test image has not been built. Browser-driven Selenium tests
are skipped in this default suite and run in the separate browser overlay.

Run the Primer Finder browser tests with the opt-in Selenium Firefox service:

```sh
docker compose -p foodport-browser-test \
  -f docker-compose-test.yml \
  -f docker-compose-browser-test.yml \
  up --build --abort-on-container-exit --exit-code-from test-runner test-runner
```

The first run downloads the pinned Selenium Firefox image. The browser tests
exercise the homepage at phone, tablet, and desktop widths; check accessible
form controls and table headers; verify keyboard operation of the navigation
dropdown; and run axe-core scans on the homepage, Primer Finder form, dashboard
and results, FileZone container view, and COWSNPhR tree controls. They also
cover dynamic target creation, result-detail toggling, and confirmation or
cancellation of project deletion. Use `up` to run the browser overlay with the
same service setup as CI. These tests use an isolated test database and leave
the regular test command unchanged. Stop the browser and database containers
afterward with:

```sh
docker compose -p foodport-browser-test \
  -f docker-compose-test.yml \
  -f docker-compose-browser-test.yml \
  down
```

The test database volume is preserved.

`docker compose -p foodport-test -f docker-compose-test.yml down` stops the
container but preserves the isolated test database volume.

## Continuous integration

The **Foodport-CI** Azure Pipeline (ID `1064`) runs on pushes and pull requests
for `main`, `dev`, and `foodport`. It checks dependency locks, Django system
checks, critical Flake8 errors, translations, and the Django suite; then runs
Selenium and Nginx static-asset tests. It builds all deployment images,
smoke-tests Batch startup and its health endpoint, verifies non-root portal
image access, and runs the RAG tests. These tests use isolated test services
and mocks; they do not call production Azure resources.

GitHub rulesets require this check for PRs targeting `dev` and `main`. The CI
status badge in the repository README tracks the latest `dev` run.

The CI job does not run `makemigrations --check`: the current legacy model
state produces existing migration proposals. Resolve that baseline drift
before adding the command as a blocking check.

CI also runs `utility.test_documentation`, which checks local Markdown links in
the root README and `docs/` tree and verifies the deployment variable
documentation against the pipeline mappings. The containerized CI test run
also executes `utility.test_pipeline_syntax` to parse Azure pipeline YAML and
check embedded Bash scripts.

## Live Azure Batch integration tests

The live COWBAT and Primer Validator integration scenarios are opt-in and are
not part of the default test suite or CI. They submit real jobs to the
configured Azure Batch account and use the configured storage and application
database. Run them only when authorized for that environment, from a VM with
working web, Celery, Batch, and Storage services. The guides describe each
scenario, safeguards, production confirmation flags, and cleanup behavior:

- [COWBAT integration](cowbat-integration-tests.md)
- [Primer Validator and gene-target integration](primer-validator-integration-tests.md)

The available live scenarios are COWBAT `000000-aaa`, Primer Validator
`pk473`, and Primer Validator with gene-target coverage `pk473_gene`. Run
scenarios sequentially, not concurrently, because they share the application
database and Batch/storage services. Successful runs clean up by default;
use `--keep` only when retaining outputs for diagnosis is intentional.
