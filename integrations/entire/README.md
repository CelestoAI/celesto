# Celesto CI for Entire

Install this private plugin on one Entire project to run a shell script on branch creation and updates. Each push uses a fresh Celesto Cloud computer billed to the configured API key. Anyone who can push to a selected repository can run code and spend credits. Select trusted repositories that already have a script.

## Add a check

Commit `.celesto/ci.sh` in each selected repository. Bash runs it from the root of a Git archive of the pushed SHA. For example, a Python project using the standard library can use

```bash
set -eu
python3 -m unittest discover
```

The script has five minutes. A missing script or nonzero exit fails the check. The archive excludes Git history, submodule contents and files marked export-ignore. The plugin sends status and a short result to Entire. Build output stays private. To reproduce a failure, run `bash .celesto/ci.sh` at that commit.

## Register and run

Use a Celesto key with `computers:read`, `computers:exec` and `computers:admin` for inspection, execution and deletion. If deletion fails, the runner attempts to stop the computer and fails the check. Inspect the Celesto dashboard and delete any remaining computer before retrying.

1. In the owning Entire project, open **Settings → Plugins → Create plugin**. Choose **Celesto CI**, a permanent slug such as `celesto-ci`, and a logo. Keep the plugin private. Add the public half of an Ed25519 signing key and grant only `contents:read` and `checks:write`. [Entire registration guide](https://docs.entire.com/guides/api/plugins/register)

1. Choose a dedicated HTTPS origin. Register its `/callback` as the post-install URL and `/webhook` as the webhook URL. Subscribe to ref events. Forward those paths, `/source` and `/install` to port 8080. Preserve Authorization headers and disable request header, body and query string logging. The sandbox must be able to reach this origin.

1. Set `PLUGIN_ORIGIN` to that origin without a trailing slash, `ENTIRE_PLUGIN_SLUG` to the registered slug, `ENTIRE_PROJECT_ID` to the allowed project ID, and `PLUGIN_DB` to a writable file on persistent storage outside the checkout. Inject `ENTIRE_PRIVATE_KEY` (PEM) and `CELESTO_API_KEY` through a secret manager.

1. Use Git, Go 1.24+, and Python 3.11+ with the Celesto package installed. Run one process from this directory with the Python environment on PATH. For development with the repository's synced virtual environment, run

   ```bash
   source ../../.venv/bin/activate
   go run .
   ```

1. Open `/install` on that origin and approve the selected repositories. Push a branch and inspect **Celesto CI** on the commit. The gate name is `ci / test`. Review the project's [gate settings](https://docs.entire.com/guides/ci/checks) before enabling it on active branches.

The worker handles one delivery at a time. It saves verified deliveries before acknowledgment and retries result uploads without rerunning the script. If the worker restarts during execution, it reports failure for the interrupted job. Push again to rerun. Back up the database with the process stopped. Use a separate database per plugin and project.

## Deploy on Railway

Create a dedicated service and mount a persistent volume at `/data`. The image stores its database in `/data/entire/ci.db`. Keep one replica and deploy between builds so the worker can finish deleting the current sandbox.

In the service settings, add an HTTP health check for `/health` with a 60-second timeout. The container listens on Railway's assigned `PORT`.

Generate a Railway domain, use its HTTPS origin for `PLUGIN_ORIGIN`, and set the slug, project ID and both secrets described above as service variables. Link the Railway CLI to that service. From the repository root, run `railway up integrations/entire --path-as-root` so Railway detects the plugin Dockerfile. Confirm the public health endpoint returns HTTP 200 before starting installation.

## Test locally

From this directory with the same environment active, run `go test -race ./...`, `go vet ./...` and `python3 -m unittest`. Tests use a local Git repository and mock the cloud computer.
