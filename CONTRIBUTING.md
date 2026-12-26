# How to contribute

We're happy about bug reports, ideas, and feedback! PRs are limited to collaborators; You're welcome to link to a branch on your fork in an issue.

## Development setup

- Run ruff and mypy with `./scripts/check`
- Run the tests with `./scripts/test`

> [!TIP]
> During development, it's often useful to have a local MQTT broker running. You can spin up a local mosquitto broker via Docker with `./scripts/mosquitto`. Connect to this broker with `aiomqtt.Client(hostname="localhost")`. Run `AIOMQTT_TEST_HOSTNAME=localhost ./scripts/test` to run the tests against the local broker instead of the public `test.mosquitto.org` broker.

## Documentation

The documentation lives in the `docs` folder. Examples should be self-contained and runnable as-is.

## Making changes

- Please check if your changes call for updates to the documentation.
- Don't forget to add your name and contribution to the `CHANGELOG.md`!

## Release

1. Adjust the version in `pyproject.toml`
1. Update the `CHANGELOG.md`
1. Create a new release on GitHub
