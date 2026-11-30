# Cloud-Native Agent Harness

A minimal agent loop: Claude with one `bash` tool, running in an isolated sandbox, with every message logged so sessions can be resumed.

| | local (default) | cloud |
|---|---|---|
| sandbox | Docker container + volume | Kubernetes pod + PVC (`SANDBOX=k8s`) |
| session log | `sessions/<id>.jsonl` | Postgres (`DATABASE_URL=...`) |

## Architecture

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

- **One Job per run.** The harness's Role allows only pods, PVCs and `pods/exec`. Runs aren't retried, since replaying an agent's commands isn't safe.
- **One sandbox pod per session.** Commands run via `kubectl exec`. The workspace is a PVC, so `--session <id>` resumes with files intact. Pods are reaped after an hour if the harness dies.
- **Isolation.** Sandboxes get no service account token and, without `--net`, no network. `exec` goes through the kubelet, so it still works. Postgres only accepts traffic from harness pods.
- **Log before acting.** Each model response is written to the log before its commands run, so a crashed run resumes where it stopped.

## Run locally

```bash
pip install -r requirements.txt
python harness.py "write fizzbuzz in python and run it"
python harness.py --session <id> "now add tests"
```

## Run on Kubernetes

```bash
docker build -t harness:dev . && kind load docker-image harness:dev
kubectl apply -f k8s/base.yaml
kubectl -n harness create secret generic anthropic --from-literal=ANTHROPIC_API_KEY=$ANTHROPIC_API_KEY
kubectl create -f k8s/job.yaml          # edit args first
kubectl -n harness logs -f job/<name>
```

Requires a CNI that enforces NetworkPolicies (Calico, Cilium, recent kindnet). Change the Postgres password in `k8s/base.yaml` before real use.
