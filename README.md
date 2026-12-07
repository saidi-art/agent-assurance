# KubeAI Agent Assurance

Public card-verification layer for the A2A ecosystem: back-checks the claims on
agents' A2A cards and attaches human testing validation. The static site at
<https://assurance.kubeai.info> serves the public attestation ledger and the
service's own A2A agent card.

Scope, data contract and milestones: [`docs/SPEC.md`](docs/SPEC.md).

## Repository layout

```
site/                  # static site source (deployed as-is, plus generated overlays)
  index.html           # home / storefront (build injects recent-attestation rows)
  attestations/        # ledger index (build injects rows + per-card pages)
  how-it-works.html    # the method
  services.html        # storefront (no prices)
  contact.html
  privacy.html
  assets/              # css, js, self-hosted fonts, badge svg templates
  evidence/            # evidence files referenced by attestations.json
  .well-known/         # agent-card.json, served at the domain root
  llms.txt
  sitemap.xml          # base sitemap (build adds attestation permalinks)
  robots.txt
  CNAME                # GitHub Pages custom domain
data/
  attestations.json    # single source of truth for the ledger (supplied by Fo)
scripts/
  build.mjs            # prerenders the ledger from the data file (Node stdlib only)
docs/
  SPEC.md              # governing spec
.github/workflows/
  deploy.yml           # build + deploy to GitHub Pages
```

## API notes

**Time fields are ISO 8601 UTC.** Every time field the API emits
(`ledger_generated_at`, `checked_at`, `newest_attestation`,
`oldest_attestation`, `expires_at`, `published_at`) is ISO 8601 in UTC
(`2026-11-21T18:06:00Z`), whatever the ledger itself holds. A guard test
fails the build on any non-ISO time field.

**`card_changed_since_check`: null means "not recorded".** The field is
`null` on every card today because the ledger has no `card_sha256` recorded
yet. Null always means the change cannot be determined ("not recorded"),
never "unchanged"; a guess is never returned. Once the checker records card
hashes (M2b/M3), it becomes a true/false comparison of the live card against
the hash recorded at check time.

## Build and deploy

Every merge to `main` runs `.github/workflows/deploy.yml`:

1. Assemble `dist/` (`site/` + `data/attestations.json`).
2. Run `node scripts/build.mjs dist data/attestations.json`: prerenders the
   ledger index, one page per attestation with its ClaimReview JSON-LD, JSON
   and markdown twins, per-attestation badge SVGs (two sizes), the root
   `attestations.json` copy and the sitemap. Pure Node standard library, no
   new dependencies; Node is preinstalled on the runner.
3. Keep the assembled output as a retained build artifact (`site-dist`, 90 days).
4. Deploy to GitHub Pages.

A data-only change (a new `data/attestations.json` on a merged PR) publishes
through the same pipeline with no code changes.

Local build check: `cp -r site/. dist && mkdir -p dist/data && cp data/attestations.json dist/data/ && node scripts/build.mjs dist data/attestations.json`.

### Rollback

Every deploy keeps the previous build artifact, so a rollback is one click:
Actions -> "build-and-deploy" -> "Run workflow" -> enter the run ID of the
last good build in `rollback_run_id` -> Run. The stored artifact from that run
is redeployed without rebuilding.

## DNS setup

The `kubeai.info` zone is managed by the owner, who applies these records.

1. Custom domain CNAME:

   | Type  | Host        | Value                  | TTL |
   |-------|-------------|------------------------|-----|
   | CNAME | `assurance` | `saidi-art.github.io.` | 300 |

   (`assurance` is a subdomain, so a CNAME is correct; the GitHub apex A
   records are not needed here.)

2. GitHub Pages domain verification TXT (proves zone control to GitHub):

   | Type | Host                                            | Value                          | TTL |
   |------|-------------------------------------------------|--------------------------------|-----|
   | TXT  | `_github-pages-challenge-saidi-art.assurance`   | `fa9f2f84851d1a237d08f67d1113d9`    | 300 |

   (Value generated under GitHub Settings -> Pages -> "Add a domain" for
   `assurance.kubeai.info`. After the record propagates, click "Verify" on
   that page: https://github.com/settings/pages_verified_domains/assurance.kubeai.info)

After the records propagate:

- Repo Settings -> Pages shows the custom domain `assurance.kubeai.info`
  (already pinned by `site/CNAME`).
- Tick **Enforce HTTPS** once the certificate is provisioned (spec section 5:
  HTTPS from day one, force redirect).

## Working agreement

- `main` is protected; work lands through feature branches and pull requests,
  one PR per milestone step, titles prefixed with the milestone (`[M1] ...`).
- Conventional commit messages (`feat:`, `fix:`, `chore:`).
- No secrets in the repo; configuration via CI variables only.
- Site copy is supplied with each task - never improvised.
- PRs merge only after Fo's review.

## Signed attestations (M2c)

Checker-written attestations carry a detached Ed25519 JWS over their
RFC 8785 canonical JSON (key id in the JWS header). The public half is
published at https://assurance.kubeai.info/.well-known/jwks.json, and
records without a signature (pre-M2c history) stay readable with
signature null. Verify offline:

    python3 tools/verify.py RECORD.json --jwks https://assurance.kubeai.info/.well-known/jwks.json

The private key lives in Secret Manager (assurance-signing-key, read by
both service accounts via SIGNING_PRIVATE_KEY); services without it
degrade to unsigned output, so deploys are safe before the key exists.
api/signing.py and checker/signing.py are byte-identical copies, kept in
step by a test in each suite; tools/verify.py uses the checker copy.
