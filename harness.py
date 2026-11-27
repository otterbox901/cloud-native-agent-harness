import argparse
import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

import anthropic

MODEL = os.environ.get("MODEL", "claude-sonnet-5-5")
MAX_STEPS = 30
MAX_OUTPUT = 10_000  # chars of tool output sent back to the model
SESSIONS = Path("sessions")

# Backends: SANDBOX=docker|k8s, DATABASE_URL set -> logs go to Postgres instead of sessions/*.jsonl
SANDBOX = os.environ.get("SANDBOX", "docker")
DATABASE_URL = os.environ.get("DATABASE_URL")
NAMESPACE = os.environ.get("K8S_NAMESPACE", "harness")
SANDBOX_IMAGE = os.environ.get("SANDBOX_IMAGE", "python:3.12-slim")

SYSTEM = (
    "You are an agent working in a Linux sandbox. Your working directory is /work. "
    "Use the bash tool to run commands, write files, and check your work. "
    "When the task is done, reply with a short summary and no tool call."
)

TOOLS = [{
    "name": "bash",
    "description": "Run a bash command in the sandbox and return stdout+stderr.",
    "input_schema": {
        "type": "object",
        "properties": {"command": {"type": "string"}},
        "required": ["command"],
    },
}]


class Sandbox:
    exec_prefix: list  # argv that runs a command inside the sandbox

    def run(self, command: str, timeout: int = 120) -> str:
        try:
            p = subprocess.run(
                self.exec_prefix + ["bash", "-lc", command],
                capture_output=True, text=True, timeout=timeout,
            )
            out = (p.stdout + p.stderr) or "(no output)"
            out += f"\n[exit code {p.returncode}]"
        except subprocess.TimeoutExpired:
            out = f"[timed out after {timeout}s]"
        if len(out) > MAX_OUTPUT:
            out = out[:MAX_OUTPUT // 2] + "\n...[truncated]...\n" + out[-MAX_OUTPUT // 2:]
        return out

    def stop(self):
        raise NotImplementedError

    @property
    def workspace(self) -> str:
        raise NotImplementedError


class DockerSandbox(Sandbox):
    def __init__(self, session_id: str, network: bool):
        self.name = f"agent-{session_id}"
        self.volume = f"agent-ws-{session_id}"  # workspace survives container restarts
        self.exec_prefix = ["docker", "exec", self.name]
        running = subprocess.run(
            ["docker", "ps", "-q", "-f", f"name=^{self.name}$"],
            capture_output=True, text=True,
        ).stdout.strip()
        if not running:
            subprocess.run([
                "docker", "run", "-d", "--rm", "--name", self.name,
                "--network", "bridge" if network else "none",
                "--memory", "1g", "--cpus", "1",
                "-v", f"{self.volume}:/work", "-w", "/work",
                SANDBOX_IMAGE, "sleep", "infinity",
            ], check=True, capture_output=True)

    def stop(self):
        subprocess.run(["docker", "rm", "-f", self.name], capture_output=True)

    @property
    def workspace(self) -> str:
        return f"docker volume {self.volume}"


class K8sSandbox(Sandbox):

    def __init__(self, session_id: str, network: bool):
        self.name = f"agent-{session_id}"
        self.pvc = f"agent-ws-{session_id}"  # workspace survives pod restarts
        self.kubectl = ["kubectl", "-n", NAMESPACE]
        self.exec_prefix = self.kubectl + ["exec", self.name, "--"]

        phase = subprocess.run(
            self.kubectl + ["get", "pod", self.name, "--ignore-not-found",
                            "-o", "jsonpath={.status.phase}"],
            capture_output=True, text=True, check=True,
        ).stdout.strip()
        if phase == "Running":
            return
        if phase:  # finished / failed pod from an earlier run
            subprocess.run(self.kubectl + ["delete", "pod", self.name], check=True,
                           capture_output=True)

        labels = {"app": "sandbox", "session": session_id,
                  "sandbox-net": "on" if network else "off"}
        manifest = {"apiVersion": "v1", "kind": "List", "items": [
            {"apiVersion": "v1", "kind": "PersistentVolumeClaim",
             "metadata": {"name": self.pvc, "labels": labels},
             "spec": {"accessModes": ["ReadWriteOnce"],
                      "resources": {"requests": {"storage": "1Gi"}}}},
            {"apiVersion": "v1", "kind": "Pod",
             "metadata": {"name": self.name, "labels": labels},
             "spec": {
                 "restartPolicy": "Never",
                 "activeDeadlineSeconds": 3600,  # reaps pods if the harness dies
                 "automountServiceAccountToken": False,  # no cluster API access
                 "enableServiceLinks": False,
                 "containers": [{
                     "name": "sandbox", "image": SANDBOX_IMAGE,
                     "command": ["sleep", "infinity"], "workingDir": "/work",
                     "resources": {"limits": {"memory": "1Gi", "cpu": "1"}},
                     "securityContext": {"allowPrivilegeEscalation": False},
                     "volumeMounts": [{"name": "work", "mountPath": "/work"}],
                 }],
                 "volumes": [{"name": "work",
                              "persistentVolumeClaim": {"claimName": self.pvc}}],
             }},
        ]}
        subprocess.run(self.kubectl + ["apply", "-f", "-"], input=json.dumps(manifest),
                       text=True, check=True, capture_output=True)
        subprocess.run(self.kubectl + ["wait", "--for=condition=Ready",
                                       f"pod/{self.name}", "--timeout=180s"],
                       check=True, capture_output=True)

    def stop(self):
        subprocess.run(self.kubectl + ["delete", "pod", self.name, "--wait=false"],
                       capture_output=True)

    @property
    def workspace(self) -> str:
        return f"pvc {NAMESPACE}/{self.pvc}"


class FileLog:
    def __init__(self, session_id: str):
        self.path = SESSIONS / f"{session_id}.jsonl"

    def load(self) -> list:
        if not self.path.exists():
            return []
        return [json.loads(line) for line in self.path.read_text().splitlines() if line]

    def append(self, message: dict):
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

    def __init__(self, session_id: str, url: str):
        import psycopg  # only needed when DATABASE_URL is set
        from psycopg.types.json import Jsonb
        self.Jsonb = Jsonb
        self.session_id = session_id
        self.conn = psycopg.connect(url, autocommit=True)
        self.conn.execute(self.SCHEMA)

    def load(self) -> list:
        rows = self.conn.execute(
            "SELECT message FROM messages WHERE session_id = %s ORDER BY id",
            (self.session_id,),
        ).fetchall()
        return [r[0] for r in rows]

    def append(self, message: dict):
        self.conn.execute(
            "INSERT INTO messages (session_id, message) VALUES (%s, %s)",
            (self.session_id, self.Jsonb(message)),
        )

    def __str__(self):
        return f"postgres messages where session_id='{self.session_id}'"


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

    if args.task:
        msg = {"role": "user", "content": args.task}
        messages.append(msg)
        log.append(msg)
    if not messages:
        sys.exit("Give a task, or --session <id> to resume one.")

    print(f"session {session_id}", flush=True)
    client = anthropic.Anthropic()  # reads ANTHROPIC_API_KEY
    sandbox = {"docker": DockerSandbox, "k8s": K8sSandbox}[SANDBOX](session_id, network=args.net)

    try:
        for _ in range(MAX_STEPS):
            last = messages[-1]
            if last["role"] == "assistant":
                calls = [b for b in last["content"] if b["type"] == "tool_use"]
                if not calls:
                    break  # model already finished
            else:
                resp = client.messages.create(
                    model=MODEL, max_tokens=4096, system=SYSTEM,
                    tools=TOOLS, messages=messages,
                )
                msg = {"role": "assistant",
                       "content": [b.model_dump(exclude_none=True) for b in resp.content]}
                messages.append(msg)
                log.append(msg)  # log BEFORE acting

                for b in msg["content"]:
                    if b["type"] == "text" and b["text"].strip():
                        print(f"\n🤖 {b['text']}", flush=True)
                calls = [b for b in msg["content"] if b["type"] == "tool_use"]
                if not calls:
                    break

            results = []
            for call in calls:
                cmd = call["input"].get("command", "")
                print(f"\n$ {cmd}", flush=True)
                out = sandbox.run(cmd)
                print(out[:2000], flush=True)
                results.append({"type": "tool_result",
                                "tool_use_id": call["id"], "content": out})
            msg = {"role": "user", "content": results}
            messages.append(msg)
            log.append(msg)
        else:
            print(f"\nstopped after {MAX_STEPS} steps")
    finally:
        if not args.keep:
            sandbox.stop()
        print(f"\nlog: {log}  (files persist in {sandbox.workspace})")


if __name__ == "__main__":
    main()
