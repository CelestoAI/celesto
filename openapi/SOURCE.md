# Cloud API snapshot

`cloud.json` is the full FastAPI document exported from `CelestoAI/backend` at
commit `6cd23663ab0ed0e104cd5c9117ce78bfe598d5f4` and formatted with
`python -m json.tool`. The snapshot was verified against that revision's
`app.openapi()` output.

One path is added on top of that export:
`/v1/integrations/github/actions/commit-status`, copied verbatim from the
`app.openapi()` output of CelestoAI/backend#1835 (branch
`feat/exact-sha-ci-status`), the route behind `celesto ci status`. The rest of the document is unchanged.
Before the CLI release, re-export from the deployed backend and confirm the
generated client has no diff for that path.

SHA256: `df910b8f8a7617c7da875da17864493e7f8f8ab8edce52b260df7fd7c71c0fad`

Generator: `openapi-python-client==0.29.1`, configured by `python-client.yaml`;
formatter: `ruff==0.15.6` with isolated configuration.
Run `bash scripts/generate_cloud_client.sh` from the repository root to rebuild
the private client. The full API is generated, including internal endpoints;
only the handwritten public `Computer` and `Template` wrappers are supported
for users.

`python-client.yaml` renames three GitHub Actions cache responses whose
generated file names would exceed the 255-byte file-name limit.
