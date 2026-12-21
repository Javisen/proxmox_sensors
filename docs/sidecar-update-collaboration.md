# Sidecar update collaboration draft (#122 / PR #124)

This branch shares the current, unpublished Sidecar updater work for consolidation with PetziAt's PR #124. It is a collaboration snapshot, not an installable release.

## Architecture and implemented behavior

- The existing HTTP monitor and SMART settings stay separate from an unprivileged HTTPS control service. The control service has a configurable port, a persistent per-Sidecar UUID, locally generated credentials and certificates, one-use enrollment, authenticated fixed operations, replay protection, and certificate renewal.
- A privileged local updater handles the actual installation. It accepts no commands, paths, URLs, or versions from Home Assistant. It downloads only the fixed project release source, verifies an independently signed Ed25519 manifest and SHA-256 digests, serializes requests, backs up the package, checks the restarted monitor, and rolls back on failure. Automatic updates are optional and disabled by default.
- The unified installer is designed to detect an existing monitor, preserve its configuration, and install the monitor, control service, and updater as a signed bundle. Home Assistant requires no SSH access.
- Pairing starts in Options of an existing PVE or CLUSTER entry. A CLUSTER user explicitly selects the PVE node entry. The PVE entry stores the control UUID, trust material, and secret; its existing node device owns the native `update` entity. The update unique ID is derived from the physical Sidecar UUID. An earlier standalone Sidecar Update entry can be migrated through PVE Options with a Registry preflight that preserves the entity ID, unique ID, and other node entities.
- The included tests cover release verification, installer and rollback logic, control protocol, Options pairing, duplicate identity rejection, and Registry ownership. Private laboratory artifacts and credentials are intentionally absent.

## Decisions and known limits

- The monitor remains usable without pairing or enabling remote updates. The control service cannot execute arbitrary commands. The installer and updater must fail closed if signature, digest, source, identity, or health checks fail.
- A production Ed25519 key, public trust anchor, schema-2 signed manifest, and official signed bundle have **not** been provisioned. The public-key marker in the installer and the schema-1 manifest in this branch are development placeholders. Do not run this branch's installer as an official one-command installation.
- A clean-host installation and an official signed release remain unvalidated. Laboratory-only signed upgrade and rollback trials succeeded, but their keys, fixtures, and host configuration are excluded from this branch.
- A PDM-only installation currently has no PVE entry to own the native update entity. The PDM module is frozen in this snapshot. Native update failure feedback in the Home Assistant dialog also needs a production review; the entity exposes the rollback result as `update_status`.

The intent is to compare this implementation with PR #124 and choose one maintained path before production signing or release.
