# Centrail on DigitalOcean

The API and worker use one image. The dev stack targets the existing centrail-test project. Prod uses a separate project input, bucket, credentials and state key.

## Bootstrap and plan

Install Terraform 1.10 or newer. Keep the scoped DigitalOcean token and Spaces credentials outside Git in ~/.config/beyondsaving/do.env (mode 600). The wrapper sources this shell file. DIGITALOCEAN_TOKEN manages project membership and scoped Spaces keys. AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY authenticate the S3 backend. For provisioning buckets, set SPACES_ACCESS_KEY_ID and SPACES_SECRET_ACCESS_KEY to a Spaces administrator key if the state credentials only have access to the state bucket.

Set TF_VAR_region, TF_VAR_state_bucket and TF_VAR_bucket to the selected Spaces region, globally unique state bucket and environment storage bucket. STATE_REGION can override the state region. For prod also set TF_VAR_project. Optional TF_VAR_origins is a JSON list of permitted browser origins for direct uploads.

1. Run ./infra/tf bootstrap plan and review the single private, versioned state bucket. For a new bucket run ./infra/tf bootstrap apply. For an existing bucket import it into the bootstrap state before applying. Keep the bootstrap directory's local state in an encrypted backup.
2. Run ./infra/tf dev plan. Review the statement bucket, project attachment and bucket-scoped application key. Run ./infra/tf dev apply after review. The wrapper initializes separate remote state for each environment.
3. Read the sensitive outputs with ./infra/tf dev output -raw storage_access_key and storage_secret_key in a private terminal. Install these in the runtime environment. To rotate, run ./infra/tf dev apply -replace=module.storage.digitalocean_spaces_key.app and immediately update both services with the replacement key. Rotation interrupts storage access until the services reload their environment.
4. In the DigitalOcean control panel create a separate Serverless Inference model access key per environment, limited to the models used by that environment. Store it as DO_INFERENCE_KEY. To change scope, create a replacement, update and restart the services, verify inference, then retire the old key. See [model access keys](https://docs.digitalocean.com/products/gradient-ai-platform/how-to/use-serverless-inference/).

## Test Droplet

The dev stack provisions an Ubuntu 24.04 Droplet in the same region as test storage, attaches it to the test project, and restricts SSH to your chosen network while allowing public HTTP and HTTPS. The default size is one vCPU and 2 GB RAM. Cloud-init installs Docker and Compose, grants the deploy user Docker access and creates its private configuration directory. The production stack omits these test resources.

Before running the dev plan, export TF_VAR_test_ssh_public_key from your chosen public key file and set TF_VAR_test_ssh_source_cidrs to a JSON list containing your trusted public network (a single IPv4 address uses /32). If the key already exists in your DigitalOcean team, set TF_VAR_test_ssh_key_id to its ID or fingerprint. The provisioning token needs Droplet, SSH key, firewall and project permissions. Review the plan before applying. After first boot, use the SSH target from `./infra/tf dev output -raw test_ssh_target`. Set up the runtime environment file with mode 600 before deploying.

## Manual test deployment

From the API repository, run `./infra/test/deploy` after committing the API changes you want to deploy. The script reads the SSH destination from Terraform. You can also supply an explicit SSH destination. The script transfers the committed API build inputs over SSH, builds the image on the Droplet, starts the API and worker, and checks database, Redis and Spaces connectivity. It uses the Compose file from your local checkout. A failed health check exits with an error and leaves the release available for inspection.

The SSH user needs Docker access and Docker Compose with raw env-file support. Prepare the host configuration described below and apply database migrations before deployment. The host needs outbound network access for the base image and Python packages.

## Editing the test application environment

Keep a private working copy at `~/.config/beyondsaving/test.env`. Open it with `nano ~/.config/beyondsaving/test.env` and use one literal `NAME=value` per line. The API and worker both read the copy on the test Droplet. Keep Terraform credentials in the separate `do.env` file.

Set DATABASE_URL to the test PostgreSQL connection string, REDIS_URL to the test Redis connection string, FRONTEND_URL to the test site's browser URL, and CORS_ORIGINS to the allowed frontend origin(s), separated by commas. Fill in the Google, mail, SMS, and inference fields for the integrations you enable. Keep the existing suggestion key stable across releases.

Once cloud-init has finished and created /etc/centrail, run the following from the API repo. This installs the edited file privately and atomically. Running the deploy script afterwards recreates the services using the new configuration.

```bash
export TF_VAR_state_bucket=centrail-terraform-state TF_VAR_region=fra1
target=$(./infra/tf dev output -raw test_ssh_target)
./infra/test/sync-env "$target"
./infra/test/deploy "$target"
```

## Optional registry and test runtime

If you enable registry-based CI later, create or select a DigitalOcean Container Registry. In the GitHub environment named test, set the variable DO_REGISTRY to its name and the secret DO_REGISTRY_TOKEN to a dedicated registry push token. The image workflow builds from main and pushes registry.digitalocean.com/REGISTRY/centrail-api:GIT_SHA. Pull the same tag for both services, with a separate read-only registry credential on the host.

Use infra/test/runtime.env.example as the field list. Install the populated file on the test VPS as /etc/centrail/test.env owned by the deployment account with mode 600. Use test-specific connection strings for Postgres and Redis, the bucket-specific credentials above, separate random JWT_SECRET and SUGGESTION_KEY_SECRET, the actual HTTPS frontend origin, and the test OAuth client and redirect URI. Keep the suggestion secret stable across releases. Configure Postmark and Africa's Talking with test credentials when exercising delivery. Store a recoverable copy in the team's secret store. Only the registry push credential belongs in the image build environment.

Set CENTRAIL_IMAGE to the full registry image tag. Run docker compose -f infra/test/compose.yml config -q before starting the services. After the test host, database, migrations, Redis and reverse proxy are ready, run docker compose -f infra/test/compose.yml up -d. Recreate both containers after rotating runtime credentials. The API binds to the host loopback interface for the proxy.

## Test web and queue services

The public hostname is test.centrail.online. The dev firewall accepts IPv4 HTTP and HTTPS for Caddy, which persists its certificates in Docker volumes. The frontend and API communicate on the private Docker network centrail-test_default. From this repo run `./infra/test/deploy-web deploy@YOUR_TEST_DROPLET` to rebuild and start the frontend and Caddy. The script uses the committed source from ../beyondSavingUI. Set CENTRAIL_UI_REPO to use another checkout.

The test database uses postgres:16-alpine on the same Droplet. Its Docker network alias is postgres and its persistent volume is centrail-test-postgres. Apply the migrations from the database repository before starting the API and worker on a new host.

The test queue uses redis:7-alpine on the Droplet with the network alias redis, append-only persistence in the centrail-test-redis volume and a password in /etc/centrail/redis.conf. Its client URL is in test.env. Only the reverse proxy publishes public ports. To verify the deployment, open /login and check /api/backend/health over HTTPS. The db, redis and storage fields should each report ok.

## External uptime monitoring

The dev Terraform stack supports independent public HTTPS checks for the login page and API readiness. Set `test_uptime_targets` to the approved subset of `["login", "api"]` in the dev stack's tfvars. Review the Terraform plan before applying. Deploy the readiness endpoint first. DigitalOcean probes from outside the Droplet and alerts kkibui@centrail.online after five minutes down.

Use `curl -fsS https://test.centrail.online/api/backend/ready` to check the same database, Redis and Spaces signals locally. The endpoint returns HTTP 503 when any dependency is unreachable. Inspect the JSON response and the API logs to identify the failing dependency. For a login-only failure check the frontend and Caddy. Use the DigitalOcean Uptime dashboard to verify external observations.
