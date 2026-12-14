# infra: AWS CDK app for the load simulator

One stack, `DbOpsLoadsim`, in the existing DB Ops VPC: a test RDS instance, a private EC2 host running the UI,
the baseline and the nightly prune, generated secrets, and a CloudFront link. See the main README's
"On AWS (CDK)" section for what it costs, first-time setup and teardown.

```bash
uv sync
uv run pytest                                   # synthesizes with fake lookups; no AWS calls
cp cdk.context.example.json cdk.context.json    # then fill in real values (every key: loadsim_infra/context.py)
npx aws-cdk@2 diff DbOpsLoadsim
npx aws-cdk@2 deploy DbOpsLoadsim
```
