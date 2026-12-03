# Meridian

Meridian is a full-stack attendance system for FRC robotics teams. It combines a FastAPI backend, React admin dashboard, member PWA, and a PyQt6 scanner kiosk for NFC/QR check-in and checkout, hour tracking, geofence workflows, approvals, reporting, and offline scanner recovery.

## Screenshots

| Admin dashboard | Geofence editor |
| --- | --- |
| ![Meridian admin dashboard](docs/screenshots/dashboard.png) | ![Meridian geofence editor](docs/screenshots/geofence.png) |

![Meridian scanner kiosk](docs/screenshots/scanner.png)

## Architecture

```mermaid
flowchart LR
    Admin["Admin SPA<br/>React + Vite"] --> API["FastAPI backend"]
    PWA["Member PWA / Capacitor<br/>React + TypeScript"] --> API
    Scanner["Scanner kiosk<br/>PyQt6 + NFC + QR"] --> API
    Scanner <--> Local["Encrypted local cache<br/>+ SQLite event queue"]

    API --> DB[("PostgreSQL<br/>attendance + audit data")]
    API --> Redis[("Redis<br/>TOTP replay protection<br/>scanner-auth cache")]
    API --> Wallet["Apple PassKit /<br/>Google Wallet services"]
```

| Component | Stack |
| --- | --- |
| Backend | Python 3.12, FastAPI, SQLAlchemy 2 async, Alembic, PostgreSQL |
| Admin dashboard | React 18, Vite, TypeScript, Tailwind CSS |
| Member app | React 18, Vite, TypeScript, Tailwind CSS, Capacitor |
| Scanner kiosk | Python, PyQt6, pyscard, OpenCV/pyzbar, PyInstaller |
| Ephemeral state | Redis for QR replay protection and scanner-auth caching |

## Implemented features

- **NFC and QR attendance** — HMAC-validated NFC payloads plus TOTP QR validation with replay protection. The member PWA renders the live rotating TOTP QR.
- **Scanner kiosk** — fullscreen PyQt6 interface with NFC/QR readers, webcam preview, scanner heartbeat, local status, and a simulator for development.
- **Offline scanner recovery** — AES-GCM encrypted member cache, SQLite-backed event queue, cached open-session state, and ordered queue replay after reconnect.
- **Attendance integrity** — the database now enforces at most one open session per member with a unique partial index.
- **Geofence workflows** — configurable zones, exit/return handling, grace-period checkout flows, and admin visibility.
- **Hours and approvals** — daily/weekly/season totals, cap-warning records, self-reported checkout, flagged-session approval/denial, and auto-timeout handling.
- **Reporting and operations** — CSV/PDF export, season management, member import, dashboard statistics, and an audit log.
- **Wallet services** — backend generation paths for Apple PassKit bundles and Google Wallet objects/save links.
- **PII protection** — names, emails, and phones are stored through PostgreSQL pgcrypto helpers.

### Current scope notes

The repository keeps claims aligned with what is wired end-to-end today. FCM/APNs helper code exists, but push delivery is not currently invoked by the core checkout/hour-cap flow. SlowAPI request limits use their default process-local storage rather than Redis-backed rate limiting. Wallet barcode payloads currently contain a placeholder code; the rotating QR experience is implemented in the PWA, not inside the Wallet pass.

## Project structure

```text
Meridian/
├── backend/                  # FastAPI API, models, services, Alembic migrations
│   ├── app/
│   ├── scripts/
│   └── tests/
├── admin/                    # React admin dashboard
├── pwa/                      # Member PWA + Capacitor shells
├── scanner/                  # PyQt6 kiosk and offline queue/cache
├── shared/                   # Shared React auth/toast code and design tokens
├── docs/screenshots/         # Portfolio/readme screenshots
└── .github/workflows/        # CI
```

## Scanner offline flow

1. While online, the scanner downloads an encrypted snapshot of active members and whether each member currently has an open session.
2. On startup, the kiosk loads that cache and restores its cache version/open-session state.
3. If a transport failure occurs during a scan, the kiosk uses cached session state to decide whether the event is a check-in or checkout.
4. Offline events are written to SQLite with durable event IDs and replayed in order through `/scanner/flush-queue/v2` after connectivity returns. Only explicitly acknowledged events are removed from the pending queue; a lost response can be retried safely.
5. Unknown members are rejected offline rather than being queued without a cached membership record. Conflicting or unresolved events remain pending, and later unresolved events for that member are deferred. An administrator must reconcile conflicts.

Deploy the backend and migration `007_offline_event_receipts` before updating kiosks. The versioned endpoint prevents new kiosks from sending batches to a backend that cannot acknowledge them. Older kiosks can still send ID-less batches to `/scanner/flush-queue`; unsuccessful legacy batches are rolled back as a unit. If rolling back the backend, retain the receipt table and do not replay unacknowledged events until a compatible backend is restored. Dropping the table discards retry history.

## Selected API routes

| Route | Auth | Purpose |
| --- | --- | --- |
| `POST /auth/login` | Public | Member/admin login |
| `POST /scanner/checkin` | Scanner | NFC/QR check-in |
| `POST /scanner/checkout` | Scanner | NFC/QR checkout |
| `GET /scanner/cache` | Scanner | Offline member/open-session snapshot |
| `POST /scanner/heartbeat` | Scanner | Connectivity + cache-version check |
| `POST /scanner/flush-queue` | Scanner | Replay offline events |
| `POST /scanner/flush-queue/v2` | Scanner | Replay offline events with durable per-event acknowledgements |
| `GET /admin/dashboard` | Admin/Mentor | Attendance overview |
| `GET /sessions` | Admin | Filterable session list |
| `PATCH /sessions/{id}/approve` | Admin | Approve a flagged session |
| `PATCH /sessions/{id}/deny` | Admin | Deny a flagged session |
| `GET /admin/export` | Admin/Mentor | CSV/PDF export |
| `GET /geofence/config` | Member | Scanner/site geofence configuration |

## Getting started

### Backend

```bash
cd backend
cp .env.example .env
# Fill in required secrets and connection strings.
pip install -e ".[dev]"
alembic upgrade head
uvicorn app.main:app --reload
```

### Admin dashboard

```bash
cd admin
npm install
echo "VITE_API_URL=http://localhost:8000" > .env
npm run dev
```

### Member PWA

```bash
cd pwa
npm install
echo "VITE_API_URL=http://localhost:8000" > .env
npm run dev
```

### Scanner

```bash
cd scanner
pip install -r requirements.txt
# Set api_key in config.json locally; no scanner key is committed.
python -m src.app
```

For development seed data, `backend/scripts/seed_dev.py` generates a random scanner API key unless `DEV_SCANNER_API_KEY` is supplied in the environment. Copy the generated value into your local scanner configuration.

## Tests and CI

Backend unit tests cover scan validation and checkout state transitions:

```bash
cd backend
pytest -q
```

GitHub Actions provisions disposable PostgreSQL and Redis services, applies Alembic
migrations, and runs the backend suite including scanner QR attendance integration
tests for pull requests and pushes to `main`. To run those integration tests locally,
use a dedicated loopback PostgreSQL database named `meridian_test` and disposable
Redis, set the backend environment variables to those services with synthetic secrets,
then run `alembic upgrade head` and `MERIDIAN_TEST_INTEGRATION=1 pytest -q` (Bash).
Without that opt-in, pytest reports the integration test as skipped.

## Security notes

- Sensitive scanner cache files, salts, queue databases, and environment files are gitignored.
- Scanner API keys are bcrypt-hashed in the database; the committed scanner config contains no key.
- TOTP replay prevention uses Redis with a short TTL.
- NFC payloads are HMAC-SHA256 validated.
- JWT access tokens are checked against persisted sessions and current member roles. Refresh tokens rotate once per use and extend the configured session lifetime. Signing out revokes the selected application's session, and role changes or deactivation revoke all of the member's sessions.
- A unique PostgreSQL partial index prevents concurrent creation of multiple open sessions for one member.
- Offline cache data is encrypted with AES-GCM using a PBKDF2-derived key.

### Authentication upgrade

Run `alembic upgrade head` as a single pre-deployment job from the backend working directory before starting application replicas. Both Railway configurations define this command for existing services using Config as Code. Railway services using dashboard settings or Infrastructure as Code must configure the equivalent pre-deploy command. For standalone Docker or multiple Procfile workers, run the migration once using the backend runtime and its intended database configuration before starting replicas. The API refuses startup if the authentication session schema is unavailable. Verify the migration and health check in the target release environment before routing traffic.

Apply migration `008_auth_sessions` before starting the new backend. Release the backend first, then immediately update the admin, member and scanner applications. Existing tokens issued before this migration are rejected and users must sign in again. Login, refresh and logout require `X-Meridian-Auth-Version: 2`, including for scanner login and updated API consumers. Cached pre-upgrade applications cannot obtain or clear current session credentials. The admin and member apps use separate versioned refresh cookies and local storage keys, including for mentors, and remove their obsolete local credentials on startup. A successful new login replaces the existing session for that application's browser cookie, without revoking sessions on other devices.

The refresh cookie uses `SameSite=Strict`. Before shipping the native member app, verify that both iOS and Android WebViews accept and send that cookie to the intended API origin during login, refresh and logout. Cross-site WebView requests may omit the cookie even when the single-WebView request queue works. Do not relax the cookie policy without a separately reviewed native authentication design.

Browser Web Locks coordinate refresh, login, logout and credential invalidation across tabs. Web clients require a secure context and Web Locks for credential-changing requests; unsupported browsers fail closed with an upgrade error. The packaged Capacitor member app uses an in-memory queue if its single WebView does not provide Web Locks. This fallback depends on the native app retaining its single-WebView architecture; it is never enabled in ordinary browsers. Native device compatibility, including the oldest declared iOS target, must be verified before release. A lost successful rotation response may require a fresh sign-in. Signing out requires connectivity to revoke the session on the server. A conflicting refresh or logout clears only the rejected local credentials and prompts reauthentication, leaving the replacement server session intact. Session-aware JWTs use an HKDF-SHA256 signing key derived from the configured JWT secret, independently of the existing email HMAC. They cannot authenticate against the previous stateless backend, even after rollback. A database downgrade removes session state and requires reauthentication after restoring the session-aware backend. For a rollback to the stateless backend, keep it offline until all pre-upgrade JWTs have expired (at least the maximum previously configured access/refresh lifetime after the old backend last issued a token). Otherwise legacy tokens could become valid again. Roll back clients together with the backend before restoring traffic and do not rotate the configured JWT secret casually: it also peppers stored email hashes.

### Pass transfer and re-enrollment

An administrator can authorize transfer with `POST /members/{id}/transfer-pass`. The transfer rotates existing pass serials and TOTP secrets, clears Wallet registration and device fingerprint data, revokes the member's authentication sessions, and invalidates scanner cache versions in one database transaction. Attendance records and previously committed offline event receipts remain intact. The member must sign in on the new device and download or provision a new pass. Student sign-ins require a nonempty device fingerprint, as supplied by the member app. Other API clients that sign in students must also supply a stable fingerprint. Existing fingerprints remain compatible.

The fingerprint is a client-supplied anti-cheat signal and does not provide hardware attestation. Immediately after transfer, the first successful student login with valid credentials binds the replacement fingerprint. If the old device may have the member's password, use an authorized credential recovery procedure before re-enrollment. Meridian does not currently provide a password-change or recovery interface. Previously issued passes are rejected by online scanner validation, and connected scanners receive a stale-cache indication on heartbeat. A disconnected scanner may still recognize the old serial until it downloads an updated cache. An unprocessed event with the retired serial stays pending; a previously acknowledged event can still be retried safely. There is currently no administrator interface for adjudicating pending events. Transfers do not remotely remove Wallet objects from devices, and physical Wallet enrollment and provider-side revocation require separate verification.

### Wallet registration scope and offline scan validation

Before applying migrations `009_apple_device_scope` and `010_qr_replay_history`, stop all old backend workers and scanner traffic, including queue flushes. Resume traffic only after migrations complete and every backend worker is running the new version. This coordinated cutover is required because old workers do not record durable QR replay history. Migration 010 establishes a 90-second cutover window during which historical QR events remain ineligible for automatic reconciliation and online requests honor existing legacy Redis reservations. New QR consumption is recorded only in the attendance transaction, so a rolled-back transition does not consume a valid code. Existing committed event receipts remain retryable.

Apple registration listings are scoped to the registered device and configured pass type. Existing registrations without a recorded device scope become visible after authenticated re-registration with the original push token. If the token has changed, an administrator must verify the member's identity and authorize pass transfer before the member enrolls again, downloads a replacement pass, and registers with the new token. This invalidates the old pass and sessions. Offline attendance validates NFC signatures or historical TOTP codes and rejects reused QR counters; new offline check-ins require a unique season covering their UTC scan date. Unresolved events remain pending and can defer later events for the same serial. Before a production cutover, establish an audited operator reconciliation workflow for pending pre-cutover, retired-credential, and conflicting events. Meridian currently has no supported interface to adjudicate these queued records; preserve the queue and its evidence. The scanner-reported timestamp and static NFC proof rely on trusted kiosk operation; they do not attest physical presence or the actual time of a scan. Historical QR replay records are retained to prevent later reuse.

Rolling back to an older backend disables these protections. Keep scanner and Wallet traffic stopped during rollback and preserve the newer schema where possible. Downgrading 009 removes Apple device scopes, and downgrading 010 discards durable QR history. Re-upgrading 010 establishes a new cutover window, leaving older unacknowledged QR events pending. Do not replay pending events through an older backend.

Apple pass downloads include a content-derived ETag for conditional requests. Date-only requests always receive the latest pass because timestamps can collide or arrive out of order. Device update listings return all registered serials for the requested device and pass type, even with an update tag, to avoid missing late-committing updates. This may increase pass-generation work and download traffic. Verify the conditional-request behavior with physical Apple Wallet during release testing.

The scanner records a durable local marker before sending a live scan. Definite pre-dispatch connection failures can enter the offline queue, while uncertain outcomes require manual review. An administrator can review an uncertain scan in scanner settings, verify the attendance record and audit log in the admin application, and reauthenticate to acknowledge the review after refreshing attendance. The acknowledgement is recorded locally and does not modify server attendance. If an unresolved scan has no known member identity, the scanner conservatively blocks other potentially conflicting scans until reconciliation. Preserve the local database and review records under the organization's data-retention policy.

### Geofence grace periods

For migration `011_geofence_grace_deadline`, stop old backend workers (including timeout jobs), pause attendance traffic, and apply the migration with the same `GEOFENCE_GRACE_PERIOD_SECONDS` value used by the retiring workers. Existing open exits are backfilled from their recorded exit time. Resume traffic only with updated workers and refresh the member application. Older member clients do not consistently send coordinates on return or identify the session, so update cached clients before relying on return reports.

Grace deadlines are stored on attendance sessions and survive Redis outages and backend restarts. Repeated exits do not extend a deadline. A confirmed return before expiry cancels it. An expired deadline takes precedence over a subsequent checkout; the existing twelve-hour timeout can still close a session while its grace period is pending. Bulk administrative checkout or season rollover encountering a locked attendance row returns a conflict and must be retried. The timeout worker retries locked sessions on later runs.

Updated member clients identify the attendance session and include both an estimated location acquisition timestamp and the exact last observation revision returned by the server. The client uses monotonic time for local ordering and retry age, and anchors its timestamp estimate to the server's latest response. Under the attendance row lock, a coordinated report must match the current revision and be within the preceding 30 seconds through 5 seconds in the future. Every accepted report advances the revision, including an unchanged location state. Concurrent reports with the same previous revision cannot both mutate the session, regardless of unequal timestamp estimates. A conflicting revision, rejected clock estimate, boundary classification mismatch or expired retry triggers configuration reload and a fresh location acquisition, discarding superseded observations instead of re-dating them. A discontinuity between the device wall clock and monotonic clock invalidates the prior watcher generation. The client requires a new uncached position acquired within the fresh request's clock epoch before resuming observation. Configuration reads have finite timeouts and retry on failure. The deadline itself uses server time. This protocol serializes accepted observations and reconciles conflicting clients with fresh fixes; it cannot establish exact acquisition order across independent devices or confirm a return without a delivered fresh position. Boundary edits are detected when a location report conflicts with server geometry; a stationary device may have no new watcher reading. Differing clocks, network delays, suspended browsers and unavailable location fixes can still prevent confirmation. Location data and timestamps remain client-reported signals, and the client depends on the location provider honoring its uncached acquisition request. Verify native background permissions, fresh-position recovery and location delivery on physical devices before release. Legacy timestamp-only requests retain bounded timestamp ordering, and requests without timestamps are ordered by server receipt; update all cached member clients before relying on coordinated reports.

Downgrading 011 removes the persisted deadlines and observation ordering information. Stop all workers and attendance traffic before rollback, preserve the database and reconcile every active grace period before restoring an older worker that relies on Redis grace keys. Do not resume mixed-version workers.

## License

MIT — see [LICENSE](LICENSE).
