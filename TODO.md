# Roadmap / TODO

> Fork status (goku): items marked `[x]` are done in this fork; partially
> done items stay `[ ]` with a short note of what already exists.

This project is usable, but it is still under active development. The items
below are planned work rather than guarantees for a particular release.

## Stability and bug fixing

- [ ] Triage and fix the remaining reported gameplay, lobby, matchmaking,
      social, and reconnect bugs (including second-race and post-return-to-room
      connection failures).
- [ ] Add regression tests for every confirmed protocol bug.
- [ ] Improve recovery from dropped TCP and UDP sessions.
- [ ] Validate malformed, duplicated, delayed, and out-of-order packets.
- [ ] Reduce noisy logs and make warnings and failures actionable.
- [ ] Test long-running servers, concurrent races, and clean shutdown/restart.

## Original-binary compatibility

- [ ] Make the server interoperable with the unmodified/original Windows game
      binaries for Underground 2, Most Wanted, and Carbon.
- [ ] Reproduce each original-binary handshake and state transition from clean
      captures, then add a compatibility test before changing the emulator.
- [ ] Track differences between original binaries and client-plugin mode,
      including authentication, Messenger/social, lobby, race, and reconnect
      behavior.
- [ ] Document the exact original game build, required settings, and known
      limitations; never commit proprietary binaries or game assets.

## Protocol completeness

- [ ] Audit responses against the original clients for all three supported games.
- [ ] Identify and implement missing protocol commands and state transitions.
- [ ] Map protocol error codes to the correct client-visible behavior.
- [ ] Replace generic or placeholder errors with game-specific error codes.
- [ ] Document understood and unknown error codes, packet fields, and quirks.
- [ ] Add packet captures and compatibility cases to the test suite where legally
      distributable.

## Rankings and progression

- [ ] Fully implement race-result validation and ranking updates.
- [ ] Complete leaderboards for Underground 2, Most Wanted, and Carbon.
- [ ] Support ties, disconnects, invalid results, and abandoned races correctly.
- [ ] Finish persistent player statistics and progression data.
- [ ] Add ranking administration, repair, import, export, and reset tools.
      Done: `stats export` (JSON/CSV), `stats import`, `stats reset-all`,
      `db check`. Open: automatic repair of inconsistent ranking rows.
- [ ] Add tests for multiplayer ranking calculations and protocol responses.

## Configuration and options

- [ ] Expose remaining safe runtime options through `config/server.toml`.
- [x] Validate every option and report invalid combinations clearly.
      (`check` lists every error/warning: port collisions incl. relay range,
      loopback public host, exposed DLC page, open auth, NAT port mismatches,
      ports already used by other programs.)
- [ ] Add per-game feature flags and compatibility settings.
- [ ] Improve CLI commands for accounts, moderation, statistics, and maintenance.
- [ ] Support configuration migration between releases.
- [ ] Provide documented production-ready configuration examples.

## Structure and maintainability

- [ ] Reduce duplicated Classic and Carbon account, social, and admin logic.
- [ ] Clarify service boundaries and shared protocol abstractions.
- [ ] Split remaining large modules into focused components.
- [ ] Add type checking, linting, and formatting to CI.
      Done: ruff lint job (errors tree-wide, stricter rules for new code).
      Open: type checking, formatting.
- [ ] Improve database migrations, backups, and integrity checks.
      Done: `backup create|list|verify|restore|prune` (SQLite online backup,
      checksums, staged restore, safety copy), automatic backups in Docker,
      `db check` (integrity + foreign keys + JSON). Open: migrations.
- [ ] Keep client patches isolated, documented, and independently testable.

## Documentation

- [ ] Write a complete installation and Internet deployment guide.
- [ ] Document router, firewall, NAT, and port-forwarding requirements.
      Partly: port table and forwarding notes in `docker/README.md`.
- [ ] Add client installation and troubleshooting guides for each game.
- [ ] Document the server architecture, protocols, and database layout.
- [ ] Publish an administrator command and configuration reference.
- [ ] Add a compatibility matrix and a list of known limitations.

## Polish and release quality

- [ ] Improve first-run setup and diagnostics.
      Done: Docker image with volume seeding, port pre-flight check, player
      web portal (registration, client downloads, stats). Open: native setup.
- [ ] Standardize messages, help text, logs, and exit codes.
- [ ] Add release packaging and upgrade checks for server and client plugins.
      Done for Docker: `docker/update.sh` (pre-check, backup, health wait,
      automatic rollback); plug-ins delivered by the portal.
- [ ] Test clean installations on supported Linux and Termux environments.
- [ ] Add performance and resource-usage benchmarks.
- [ ] Triage community reports and keep this roadmap current.
