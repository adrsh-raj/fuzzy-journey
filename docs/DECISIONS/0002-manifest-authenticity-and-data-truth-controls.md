# ADR 0002: Manifest Authenticity Threat Model and Data-Truth Controls

- **Status:** Accepted (PR #8 data-truth closure)
- **Date:** 2027-01-01
- **Scope:** Private single-user local research pipeline (`<data_dir>/manifests/`, raw artifacts, completeness reports, adjustment manifests).

## Context

Phase 2 / PR #8 writes deterministic JSON artifacts paired with detached `.sha256` sidecars (`write_manifest_artifact()`), and `load_phase1_manifest()` verifies the sidecar with `hmac.compare_digest` (failing closed on missing/malformed/mismatched sidecars unless `allow_unsigned_manifest=True`).

An independent audit raised a critical distinction: **a plain detached SHA-256 checksum is NOT a digital signature and does NOT establish cryptographic authenticity.**

## What Detached SHA-256 Sidecars Guarantee — and Do Not Guarantee

| Threat / Actor | Detected by Detached `.sha256`? | Notes |
|---|---|---|
| Accidental edit or truncation of `.json` only | **Yes** | Sidecar digest no longer matches. |
| Disk bit-rot in `.json` or `.json.sha256` | **Yes** | Malformed or mismatching hex fails closed. |
| Legacy manifest missing sidecar | **Yes** | Rejected unless `allow_unsigned_manifest=True`. |
| Same-OS-user / compromised process rewriting **both** `.json` and `.json.sha256` | **No** | Same write privilege lets the actor recompute the pair. |
| Rollback / replacement of entire `<data_dir>/manifests/` directory | **No** | Requires an external root of trust or pinned checksum log. |
| Third-party proof of origin / non-repudiation | **No** | Requires asymmetric signing + protected key custody. |

## Actors With Write Access Today

In the current single-user local Kali Linux deployment, any process running under the owner's UID (or root) can modify both `<data_dir>/manifests/*.json` and `<data_dir>/manifests/*.json.sha256`, as well as `<data_dir>/raw/` and SQLite files under `<data_dir>/canonical/`.

## Options Evaluated

| Option | Security Gain | Operational Cost / Risk | Decision |
|---|---|---|---|
| **Plain detached `.sha256` + out-of-band checksum backup** | Accidental/one-sided tamper detection; zero false sense of cryptographic authenticity. | Zero secret/key management; user can pin expected digests in an external read-only note or backup. | **Retain as baseline** |
| **HMAC-SHA256 with local env secret** | Defends only if secret is unreadable by the modifying actor — usually **false** under single-UID local execution. | Adds unmanaged local secret with risk of leakage or false security claim. | **Rejected for current deployment** |
| **Ed25519 detached signature (offline/hardware key)** | True asymmetric authenticity and third-party verifiability. | Requires new crypto dependency (`cryptography`/`pynacl`), key-generation ceremony, secure private-key storage, and rotation policy. | **Deferred until multi-actor / shared-storage phase** |
| **Append-only external attestation / transparency log** | Detects rollback and full-directory replacement. | Requires external service/account + network trust boundary. | **Deferred** |
| **Trusted CI attestation** | Useful for repo-committed configs/calendars (like `configs/calendars/*.json`). | Cannot attest private local market-data files (Upstox forbids committing/uploading raw data!). | **Applicable to public configs only, not private `data/`** |

## Decision

1. **Do NOT implement local HMAC or unmanaged signing keys** in this PR; doing so would create secret-management liability and a false sense of authenticity under a single-UID local threat model.
2. **Never describe SHA-256 sidecars as digital signatures** in code, manifests, or documentation. `load_phase1_manifest()` explicitly reports `integrity_status="TAMPER_EVIDENT_ONLY"` when the detached `.sha256` matches and `"UNSIGNED_LEGACY"` when `allow_unsigned_manifest=True` is passed for a sidecar-less legacy manifest — never `"AUTHENTICATED"`.
3. **Canonical semantic manifest digest + BOD cross-check (Phase 3.5 F12):** `load_phase1_manifest()` computes a deterministic `manifest_semantic_sha256` (`manifest_digest_version="1.0"`) over all semantic manifest fields (excluding self-hashes), enforces `from_date <= to_date`, `schema_version`, `provider`, `isin`, and `resolve_price_basis()`, and supports optional cross-checking of `(instrument_key, trading_symbol, ISIN)` against a paired BOD instrument master (plus `expected_bod_master_sha256`).
4. **Minimum proportionate control for private research:** keep fail-closed detached `.sha256` verification, publish immutable content-addressed artifacts, record `source_commit_sha`, and document that operators wanting stronger tamper evidence must pin or back up manifest digests outside the writable `<data_dir>` (e.g., offline read-only archive/versioned digest log).
5. **Upgrade trigger:** introduce Ed25519 detached signing with protected offline/KMS key custody and key rotation **only** when a future authorized phase introduces multiple writers, shared storage, or regulated audit requirements.
