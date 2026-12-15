"""Loopback-only test doubles. All requests contain synthetic data."""

import json
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

JOBS = [
    {
        "title": "Backend engineer",
        "company": "Test API",
        "description": "Build Python APIs with FastAPI and PostgreSQL for a remote team.",
    },
    {
        "title": "Applied AI engineer",
        "company": "Test ML",
        "description": "Build LLM tools and automated model evaluation pipelines for a remote team.",
    },
]


@dataclass
class Lab:
    now: datetime = datetime(2026, 12, 15, 9, tzinfo=UTC)
    prompts: list[str] = field(default_factory=list)
    forms: list[dict] = field(default_factory=list)
    mail: list[dict] = field(default_factory=list)

    def model(self, payload):
        prompt = payload["prompt"]
        self.prompts.append(prompt)
        system = payload["system"]
        if "resume parser" in system:
            return {"summary": prompt.split("Resume text:\n")[1].strip()}
        if "senior tech recruiter" in system:
            backend = "FastAPI" in prompt.split("JOB DESCRIPTION:")[-1]
            scores = (
                {"Backend": 96, "Applied AI": 32} if backend else {"Backend": 43, "Applied AI": 94}
            )
            return {"scores": scores, "best_cv": max(scores, key=scores.get)}
        if "cover-letter writer" in system:
            return {
                "body_paragraphs": [
                    "My experience with FastAPI."
                    if "FastAPI" in prompt
                    else "My experience with LLM tools."
                ]
            }
        raise ValueError("Unexpected model request")


@contextmanager
def serve_lab():
    lab = Lab()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, body):
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(body).encode())

        def do_GET(self):
            if self.path == "/jobs":
                self.reply(JOBS)
            else:
                self.send_error(404)

        def do_POST(self):
            data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if self.path == "/api/generate":
                self.reply({"response": json.dumps(lab.model(data))})
            elif self.path == "/mail":
                lab.mail.append(data)
                self.reply({"message_id": len(lab.mail)})
            elif self.path in {"/apply", "/apply/drop"}:
                lab.forms.append({"received": lab.now, **data})
                if self.path == "/apply":
                    self.reply({"receipt": len(lab.forms)})
                # /drop closes the connection after the record is saved.
            else:
                self.send_error(404)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        try:
            yield lab, f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join()
