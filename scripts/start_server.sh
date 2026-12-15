#!/usr/bin/env bash
# One-time installation on the owner's server. Credentials never enter argv or git.
set -euo pipefail
cd "$(dirname "$0")/.."
umask 077
bash scripts/bootstrap.sh --source-only
python3 - <<'PY'
import os, secrets, re, getpass
from pathlib import Path
env=Path(".env")
if env.is_symlink():
    raise SystemExit("Use a regular .env file")
content=env.read_text() if env.exists() else ""
def read(key):
    m=re.search(rf'^{key}=(.*)$',content,re.M)
    return m[1].strip().strip("'\"") if m else ""
def put(key,value):
    global content
    if re.search(rf'^{key}=',content,re.M):
        content=re.sub(rf'^{key}=.*$',lambda _:f"{key}={value}",content,flags=re.M)
    else:
        content=content.rstrip()+"\n"+key+"="+value+"\n"
for key in ["INITIAL_API_KEY","POSTGRES_PASSWORD"]:
    if not read(key):
        put(key,secrets.token_hex(32))
if not read("JOB_AGENT_OWNER_EMAIL"):
    with open("/dev/tty") as tty:
        print("Ваш адрес Gmail: ",end="",flush=True)
        email=tty.readline().strip()
    if not re.fullmatch(r"[A-Za-z0-9_.+-]+@gmail\.com",email,re.I):
        raise SystemExit("Проверьте адрес Gmail.")
    put("JOB_AGENT_OWNER_EMAIL",email)
if not read("JOB_AGENT_GMAIL_APP_PASSWORD") and not (read("JOB_AGENT_IMAP_PASSWORD") and read("JOB_AGENT_SMTP_PASSWORD")):
    password=getpass.getpass("Пароль приложения Google (16 символов, ввод скрыт): ").replace(" ","")
    if not re.fullmatch("[a-zA-Z0-9]{16}",password):
        raise SystemExit("Нужен пароль приложения Google из 16 символов.")
    put("JOB_AGENT_GMAIL_APP_PASSWORD",password)
if read("JOB_AGENT_MODE") not in ("","dry_run"):
    raise SystemExit("Для реальных источников в .env нужен JOB_AGENT_MODE=dry_run.")
if env.exists():
    os.chmod(env,0o600)
env.write_text(content.strip()+"\n")
PY
docker compose up -d --build --wait
docker compose exec -T api python -m job_agent.activate enable
docker compose exec -T api python -m job_agent.activate status
