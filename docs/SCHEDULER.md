# Assurance weekly sweep: scheduler route runbook

The weekly sweep (re-check every card whose latest check is older than
max_age_days) runs through ONE route with two triggers:

- **Weekly job:** Cloud Scheduler fires Monday 03:00 UTC, POSTs
  `https://api.assurance.kubeai.info/internal/sweep` with an OIDC token from
  the project's compute service account. The API verifies the token, then
  proxies the sweep to the checker (`POST /sweep`) over private networking
  (direct VPC egress). The checker keeps `--ingress=internal`, unchanged.
- **Manual trigger:** GitHub Actions workflow `scheduler-sweep-manual` on
  this repo (Actions tab, "Run workflow", optional `max_age_days` and
  `max_cards` inputs). It authenticates with the existing WIF setup and
  calls the same API route with the deploy service account's ID token.

Auth: the route accepts ID tokens from the accounts listed in the
`SWEEP_TRIGGER_EMAILS` env var (set by the api-deploy workflow: the project's
compute SA and the WIF deploy SA). Token verification follows the same
pattern as the admin human-tests route.

Failure alerts (Hark's rule): the route emails `quotes@kubeai.info`
automatically when the checker is unreachable, the checker answers an error,
or any result reports `store_write_failed`. A clean run sends nothing.

Timeouts: both services' request timeout is 900s (a full batch of 40 cards
with worst-case fetch times must fit; the checker's sweep sleeps 0.5s
between cards and stays under Hark's rate rules).

## One-time infra pastes (Cloud Shell, after the PR merges)

Paste 1. Give the API direct VPC egress so its private traffic reaches the
internal checker:

    gcloud run services update assurance-api \
      --project tongues-516304 \
      --region europe-west1 \
      --network default \
      --subnet default \
      --vpc-egress private-ranges-only

(If the default network or subnet is missing, stop and tell Fo; we will
pick another route instead of guessing.)

Paste 2. Let the API's service account invoke the internal checker:

    gcloud run services add-iam-policy-binding assurance-checker \
      --project tongues-516304 \
      --region europe-west1 \
      --member=serviceAccount:$(gcloud projects describe tongues-516304 --format='value(projectNumber)')-compute@developer.gserviceaccount.com \
      --role=roles/run.invoker

Paste 3. Create the weekly scheduler job:

    gcloud scheduler jobs create http assurance-weekly-sweep \
      --location europe-west1 \
      --schedule "0 3 * * 1" \
      --uri https://api.assurance.kubeai.info/internal/sweep \
      --http-method POST \
      --headers Content-Type=application/json \
      --message-body '{"max_age_days": 7}' \
      --oidc-service-account-email=$(gcloud projects describe tongues-516304 --format='value(projectNumber)')-compute@developer.gserviceaccount.com \
      --oidc-audience https://api.assurance.kubeai.info

(If the Cloud Scheduler API is not enabled yet:
`gcloud services enable cloudscheduler.googleapis.com --project tongues-516304`,
then rerun paste 3.)

## Verify the route end to end

1. Run the manual trigger: this repo's Actions tab, workflow
   `scheduler-sweep-manual`, Run workflow, keep the defaults. The run log
   prints the sweep result (requested / checked / pass / fail / unreachable /
   store_write_failed and the attestation ids).
2. Confirm fresh signed rows: `store_write_failed` must be 0 and every id in
   the output should serve a non-null signature:

       curl -s https://api.assurance.kubeai.info/v1/coverage
       curl -s https://api.assurance.kubeai.info/v1/attestations/<id-from-the-run>

   (`fresh_checks_last_30d` in coverage should rise; the attestation's
   `signature` should not be null.)

Done-when: a manual trigger through the same route produces fresh signed
rows with zero store failures, and the scheduler job exists with its next
run time reported.
