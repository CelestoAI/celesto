# Cloud API snapshot

`cloud.json` is the full FastAPI document exported from `CelestoAI/backend` at
commit `6cd23663ab0ed0e104cd5c9117ce78bfe598d5f4` and formatted with
`python -m json.tool`. The snapshot was verified against that revision's
`app.openapi()` output. The CI job usage route was added from commit
`5bc5b5d5ee84e98167b0a632bc1e0b47e30a17f7`.

SHA256: `b4f6ee64d4bc191b75771088f7e97a6b4cf2623e6b289529ed166676eb6ce437`

Generator: `openapi-python-client==0.29.1`, configured by `python-client.yaml`;
formatter: `ruff==0.15.6` with isolated configuration.
Run `bash scripts/generate_cloud_client.sh` from the repository root to rebuild
the private client. The full API is generated, including internal endpoints;
only the handwritten public `Computer` and `Template` wrappers are supported
for users.

`python-client.yaml` renames three GitHub Actions cache responses whose
generated file names would exceed the 255-byte file-name limit.
