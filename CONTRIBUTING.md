# Contributing

Thanks for taking a look. Issues and pull requests are welcome, and everyone
taking part is expected to follow the [code of conduct](CODE_OF_CONDUCT.md).

Please report security problems privately, as described in
[SECURITY.md](SECURITY.md), not in an issue.

## Getting set up

You need Python 3.10 or newer.

```bash
git clone https://github.com/first-it-consulting/llm-gateway-proxy.git
cd llm-gateway-proxy
python3 -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
pytest
```

To run the proxy itself, copy `.env.example` to `.env`, fill it in and start it
with `docker compose up --build`. `.env` is ignored by git; keep it that way.

## Testing

`pytest` needs no network, no `.env` and no real upstream. CI runs it on Linux
with Python 3.10 and 3.12, and it has to pass before a pull request can merge. CI
also builds the Docker image, runs the tests on the Python version it ships and
checks that the container starts.

Tests use fake upstreams. Translation and streaming can look right in a test and
still not work with a real server, so for changes there also try a real upstream:

```bash
PROXY_TEST_MODEL=<a-model-id-from-/v1/models> python tests/smoke_test_check.py
```

## What to look out for

- **Credentials stay with their upstream.** The default upstream's certificate
  and headers, each upstream's key and a caller's own login must never reach
  another upstream, a log line or an error message. Changes there need a test
  that proves it.
- **Existing configurations keep working.** New behaviour is opt-in. If a
  breaking change is unavoidable, mark it in the changelog and the commit.
- **It runs everywhere.** Docker compose on Linux, macOS and Windows is the
  common ground, so avoid anything that works on only one of them.

## Commits

[Conventional Commits](https://www.conventionalcommits.org/en/v1.0.0/), for
example `fix: close the upstream when a client disconnects`:

- Types: `feat`, `fix`, `perf`, `refactor`, `docs`, `test`, `build`, `ci`,
  `chore`, `revert`, with `!` for breaking changes.
- Subject in the imperative, 72 characters or fewer.
- Say why in the body. The what is in the diff.

## Pull requests

`main` is protected, so changes arrive through a pull request. Keep it focused,
add tests for changed behaviour, and add user-visible changes to `CHANGELOG.md`
under `## [Unreleased]`.

Releases are described in the
[README](README.md#releasing-a-new-version).
