# CI

GitHub Actions: `.github/workflows/ci.yml`, Python 3.12, ubuntu-latest.
Reference: https://github.com/prog-time/workflows at
`8db7f377d9aa9147e12ed826f5cc1ed29a4ed394`.

Push to main/develop and pull requests targeting main/develop run CI.
PRs into main are included because this repository currently has no develop branch.
Each check has its own job. YAML lint and unit tests run independently;
build depends on unit-test and uploads wheel/sdist artifacts.
Python lint runs independently with the existing Ruff configuration.

Local checks, in an activated Python 3.12 virtual environment:

```bash
python -m pip install -r requirements-ci.txt
make lint-yaml
python -W error::ResourceWarning -m unittest discover -v
python -m build
```

Unit tests use local fixtures and fake services. They do not verify real
Docker, Podman, FUSE, ZFS, VM deployment, or cross-repository compatibility.
Existing VM runners remain manual; hosted CI has no access to lab hosts.

No deploy workflow is configured yet. `deploy/install.py` installs locally
on a prepared host as root; there is no environment-aware remote delivery
command. A follow-up with devops-agent must establish that command, target
hosts, transport, and credentials before adapting the canonical deploy template.
Delivery must use test after green CI on main, and production on a v* tag
or manual dispatch after release verification and environment approval.
Create GitHub environments test/production, enable Required reviewers on
production, and keep deployment secrets scoped to the environment.

Git-flow workflows are omitted because origin/develop does not exist.
Rules-sync is omitted because rules/sync.yml does not exist; rules-generator
can create the mapping. No workflows are triggered during local setup.

## Existing lint debt

Initial Ruff 0.11.13 check reports 87 existing violations: 81 E501 and
6 E402. The lint job fails until these are corrected. No ignore rules
were added, and existing source files were not reformatted during CI setup.
