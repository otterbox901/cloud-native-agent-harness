# Cloud-Native Agent Harness

Claude + one `bash` tool, executed in a sandbox, with every message logged before it is acted on.

Two env vars:

| | local (default) | cloud |
|---|---|---|
| sandbox | Docker container + volume | Kubernetes pod + PVC (`SANDBOX=k8s`) |
| session log | `sessions/<id>.jsonl` | Postgres `messages` table (`DATABASE_URL=...`) |

## Cloud architecture

```
namespace: harness
┌──────────────────────────────────────────────────────────────┐
│  Job harness-xxxx  (SA: harness)                              │
│    harness.py ──kubectl apply/exec──► Pod agent-<id>          │
│        │                              PVC agent-ws-<id> /work │
│        │                              no SA token, 1 CPU/1Gi  │
│        │                              no network unless --net │
│        └──SQL──► StatefulSet postgres (5Gi PVC)               │
│                  reachable only from app=harness pods         │
└──────────────────────────────────────────────────────────────┘
```

- One **Job** per agent run. The harness talks to the API server via `kubectl` using a namespaced Role that allows only pods, PVCs and `pods/exec`.
- One **sandbox pod** per session, `sleep infinity`, commands run through `kubectl exec`. The workspace lives on a PVC, so `--session <id>` resumes with files intact. `activeDeadlineSeconds: 3600` cleans up pods that outlive a crashed harness.
- **NetworkPolicies**: sandboxes labelled `sandbox-net=off` get no ingress or egress. Postgres only accepts traffic from harness pods.
- **Postgres** holds an append-only `messages(id, session_id, message jsonb, created_at)` table. The harness creates it on first connect.

## Run on Kubernetes

```bash
docker build -t harness:dev .
kind load docker-image harness:dev          # or push to your registry and edit k8s/job.yaml

kubectl apply -f k8s/base.yaml
kubectl -n harness create secret generic anthropic --from-literal=ANTHROPIC_API_KEY=$ANTHROPIC_API_KEY

kubectl create -f k8s/job.yaml              # edit args first
kubectl -n harness logs -f job/<name>
```

Inspect logs:

```bash
kubectl -n harness exec -it postgres-0 -- psql -U harness -c \
  "select session_id, message->>'role' as role, created_at from messages order by id desc limit 20"
```

Notes: NetworkPolicies need a CNI that enforces them (Calico, Cilium, or kindnet in recent kind). Change the Postgres password in `k8s/base.yaml` before real use.

## Run locally

```bash
pip install -r requirements.txt
python harness.py "write fizzbuzz in python and run it"          # Docker sandbox, jsonl log
DATABASE_URL=postgresql://... python harness.py "..."            # Docker sandbox, Postgres log
SANDBOX=k8s python harness.py "..."                              # pods in your current kube context
```
