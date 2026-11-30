import argparse, json, os, subprocess, sys, uuid
from dataclasses import dataclass
from pathlib import Path

import anthropic

env = os.environ.get
MODEL = env("MODEL", "claude-sonnet-5-5")
MAX_STEPS = 30
MAX_OUTPUT = 10_000  # chars of tool output sent back to the model
SESSIONS = Path("sessions")
# Backends: SANDBOX=docker|k8s, DATABASE_URL set -> logs go to Postgres instead of sessions/*.jsonl
SANDBOX, DATABASE_URL = env("SANDBOX", "docker"), env("DATABASE_URL")
NAMESPACE, SANDBOX_IMAGE = env("K8S_NAMESPACE", "harness"), env("SANDBOX_IMAGE", "python:3.12-slim")

SYSTEM = (
    "You are an agent working in a Linux sandbox. Your working directory is /work. "
    "Use the bash tool to run commands, write files, and check your work. "
    "When the task is done, reply with a short summary and no tool call."
)
TOOLS = [{
    "name": "bash",
    "description": "Run a bash command in the sandbox and return stdout+stderr.",
    "input_schema": {"type": "object", "properties": {"command": {"type": "string"}},
                     "required": ["command"]},
}]


def sh(cmd, check=False, input=None):
    return subprocess.run(cmd, capture_output=True, text=True, check=check, input=input).stdout


@dataclass
class Sandbox:
    exec_prefix: list  # argv that runs a command inside the sandbox
    stop_cmd: list
    workspace: str

    def run(self, command, timeout=120):
        try:
            p = subprocess.run(self.exec_prefix + ["bash", "-lc", command],
                               capture_output=True, text=True, timeout=timeout)
            out = f"{(p.stdout + p.stderr) or '(no output)'}\n[exit code {p.returncode}]"
        except subprocess.TimeoutExpired:
            out = f"[timed out after {timeout}s]"
        half = MAX_OUTPUT // 2
        return out if len(out) <= MAX_OUTPUT else out[:half] + "\n...[truncated]...\n" + out[-half:]

    def stop(self):
        sh(self.stop_cmd)


def docker_sandbox(sid, network):
    name, vol = f"agent-{sid}", f"agent-ws-{sid}"  # volume: workspace survives container restarts
    if not sh(["docker", "ps", "-q", "-f", f"name=^{name}$"]).strip():
        sh(["docker", "run", "-d", "--rm", "--name", name,
            "--network", "bridge" if network else "none", "--memory", "1g", "--cpus", "1",
            "-v", f"{vol}:/work", "-w", "/work", SANDBOX_IMAGE, "sleep", "infinity"], check=True)
    return Sandbox(["docker", "exec", name], ["docker", "rm", "-f", name], f"docker volume {vol}")


def k8s_sandbox(sid, network):
    name, pvc = f"agent-{sid}", f"agent-ws-{sid}"  # PVC: workspace survives pod restarts
    kc = ["kubectl", "-n", NAMESPACE]
    box = Sandbox(kc + ["exec", name, "--"], kc + ["delete", "pod", name, "--wait=false"],
                  f"pvc {NAMESPACE}/{pvc}")
    phase = sh(kc + ["get", "pod", name, "--ignore-not-found", "-o", "jsonpath={.status.phase}"],
               check=True).strip()
    if phase == "Running":
        return box
    if phase:  # finished / failed pod from an earlier run
        sh(kc + ["delete", "pod", name], check=True)
    meta = {"labels": {"app": "sandbox", "session": sid, "sandbox-net": "on" if network else "off"}}
    manifest = {"apiVersion": "v1", "kind": "List", "items": [
        {"apiVersion": "v1", "kind": "PersistentVolumeClaim", "metadata": {"name": pvc, **meta},
         "spec": {"accessModes": ["ReadWriteOnce"], "resources": {"requests": {"storage": "1Gi"}}}},
        {"apiVersion": "v1", "kind": "Pod", "metadata": {"name": name, **meta}, "spec": {
            "restartPolicy": "Never",
            "activeDeadlineSeconds": 3600,  # reaps pods if the harness dies
            "automountServiceAccountToken": False,  # no cluster API access
            "enableServiceLinks": False,
            "containers": [{
                "name": "sandbox", "image": SANDBOX_IMAGE,
                "command": ["sleep", "infinity"], "workingDir": "/work",
                "resources": {"limits": {"memory": "1Gi", "cpu": "1"}},
                "securityContext": {"allowPrivilegeEscalation": False},
                "volumeMounts": [{"name": "work", "mountPath": "/work"}]}],
            "volumes": [{"name": "work", "persistentVolumeClaim": {"claimName": pvc}}]}},
    ]}
    sh(kc + ["apply", "-f", "-"], check=True, input=json.dumps(manifest))
    sh(kc + ["wait", "--for=condition=Ready", f"pod/{name}", "--timeout=180s"], check=True)
    return box


class FileLog:
    def __init__(self, sid):
        self.path = SESSIONS / f"{sid}.jsonl"

    def load(self):
        if not self.path.exists():
            return []
        return [json.loads(l) for l in self.path.read_text().splitlines() if l]

    def append(self, message):
        SESSIONS.mkdir(exist_ok=True)
        with open(self.path, "a") as f:
            f.write(json.dumps(message) + "\n")

    def __str__(self):
        return str(self.path)


class PostgresLog:
    SCHEMA = """
        CREATE TABLE IF NOT EXISTS messages (
            id         bigserial   PRIMARY KEY,
            session_id text        NOT NULL,
            message    jsonb       NOT NULL,
            created_at timestamptz NOT NULL DEFAULT now()
        );
        CREATE INDEX IF NOT EXISTS messages_session_idx ON messages (session_id, id);
    """

    def __init__(self, sid, url):
        import psycopg  # only needed when DATABASE_URL is set
        from psycopg.types.json import Jsonb
        self.sid, self.Jsonb = sid, Jsonb
        self.conn = psycopg.connect(url, autocommit=True)
        self.conn.execute(self.SCHEMA)

    def load(self):
        q = "SELECT message FROM messages WHERE session_id = %s ORDER BY id"
        return [r[0] for r in self.conn.execute(q, (self.sid,)).fetchall()]

    def append(self, message):
        self.conn.execute("INSERT INTO messages (session_id, message) VALUES (%s, %s)",
                          (self.sid, self.Jsonb(message)))

    def __str__(self):
        return f"postgres messages where session_id='{self.sid}'"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("task", nargs="?", help="what the agent should do")
    ap.add_argument("--session", help="resume this session id")
    ap.add_argument("--net", action="store_true", help="give the sandbox network access")
    ap.add_argument("--keep", action="store_true", help="don't delete the sandbox at the end")
    args = ap.parse_args()

    session_id = args.session or uuid.uuid4().hex[:8]
    log = PostgresLog(session_id, DATABASE_URL) if DATABASE_URL else FileLog(session_id)
    messages = log.load()

    def add(msg):
        messages.append(msg)
        log.append(msg)

    if args.task:
        add({"role": "user", "content": args.task})
    if not messages:
        sys.exit("Give a task, or --session <id> to resume one.")

    print(f"session {session_id}", flush=True)
    client = anthropic.Anthropic()  # reads ANTHROPIC_API_KEY
    sandbox = {"docker": docker_sandbox, "k8s": k8s_sandbox}[SANDBOX](session_id, args.net)
    try:
        for _ in range(MAX_STEPS):
            if messages[-1]["role"] == "user":  # else: resuming with tool calls still to run
                resp = client.messages.create(model=MODEL, max_tokens=4096, system=SYSTEM,
                                              tools=TOOLS, messages=messages)
                add({"role": "assistant",  # log BEFORE acting
                     "content": [b.model_dump(exclude_none=True) for b in resp.content]})
                for b in messages[-1]["content"]:
                    if b["type"] == "text" and b["text"].strip():
                        print(f"\n🤖 {b['text']}", flush=True)
            calls = [b for b in messages[-1]["content"] if b["type"] == "tool_use"]
            if not calls:
                break
            results = []
            for call in calls:
                cmd = call["input"].get("command", "")
                print(f"\n$ {cmd}", flush=True)
                out = sandbox.run(cmd)
                print(out[:2000], flush=True)
                results.append({"type": "tool_result", "tool_use_id": call["id"], "content": out})
            add({"role": "user", "content": results})
        else:
            print(f"\nstopped after {MAX_STEPS} steps")
    finally:
        if not args.keep:
            sandbox.stop()
        print(f"\nlog: {log}  (files persist in {sandbox.workspace})")


if __name__ == "__main__":
    main()
