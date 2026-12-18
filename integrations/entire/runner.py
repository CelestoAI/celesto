"""Run a single Entire check in an ephemeral Celesto Cloud computer."""

import os
import shlex

from celesto import CloudComputer


def main() -> int:
    origin = os.environ["PLUGIN_ORIGIN"]
    header = "Authorization: Bearer " + os.environ["SOURCE_TOKEN"]
    with CloudComputer(api_key=os.environ["CELESTO_API_KEY"]) as computer:
        setup = computer.run(
            "mkdir /tmp/checkout && "
            f"curl -fsS -X POST -H {shlex.quote(header)} {shlex.quote(origin + '/source')} "
            "-o /tmp/source.tar.gz && "
            "tar -xzf /tmp/source.tar.gz --no-same-owner -C /tmp/checkout",
            timeout=120,
        )
        if setup.exit_code != 0:
            return 1
        result = computer.run("cd /tmp/checkout && bash .celesto/ci.sh", timeout=300)
        return 0 if result.exit_code == 0 else 2


if __name__ == "__main__":
    raise SystemExit(main())
