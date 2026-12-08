# Security Policy

## Reporting a Vulnerability

Please report security vulnerabilities privately through GitHub Security Advisories for this repository:

https://github.com/jn04dev/escuchito/security/advisories/new

Do not open public GitHub issues for suspected security bugs, signature bypasses, or privacy leaks. Include reproduction steps, affected version, and expected impact.

## Security and Privacy Architecture

Escuchito is designed as a local-first desktop application:

- **On-device audio and transcripts:** Audio recordings, transcripts, speaker clips, and optional local voiceprints stay under `~/Library/Application Support/escuchito` on your Mac. Escuchito does not send recordings, transcripts, or telemetry to any server.
- **Zero listening sockets:** Shipped processes communicate exclusively over line-delimited JSON-RPC 2.0 on stdio and Tauri IPC. Local audio playback uses Tauri's runtime asset protocol scoped to the active app home directory with symlink checks.
- **Outbound network scope:** Network requests occur only for user-initiated model downloads from pinned catalogue hosts and explicit or scheduled signed update checks.
- **Signed Ed25519 auto-updater:** In-app updates fetch a size-bounded manifest over strict HTTPS from pinned GitHub release hosts (with zero proxy inheritance and strict redirect host validation), verify an Ed25519 signature against public keys pinned in `core/escuchito_core/updater/manifest.py`, enforce strict semver anti-downgrade checks, verify the downloaded archive SHA-256 digest and byte size, and validate the extracted macOS bundle signature before staging replacement.
- **Private key custody:** Release signing private keys are never committed to the repository.
- **Real-home guard:** Runs from source and pre-release builds refuse to read or write the production home directory (`~/Library/Application Support/escuchito`) or default export directory (`~/Documents/Escuchito`).
