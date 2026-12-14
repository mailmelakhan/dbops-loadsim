#!/usr/bin/env python3
"""DB Ops load simulator CDK app, run by the CDK CLI (see cdk.json).

Context: copy cdk.context.example.json to cdk.context.json and fill in real values (the CLI also caches the VPC
and prefix-list lookups there), or pass each value with `-c key=value`. Every key is parsed in
loadsim_infra/context.py.
"""

from loadsim_infra.main import main

if __name__ == "__main__":
    main()
