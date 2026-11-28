from __future__ import annotations

import fcntl
import tempfile
import json
import os
import sys
from pathlib import Path


registry = Path(sys.argv[1]).expanduser()
port = int(sys.argv[2])
aycf_root = Path(os.environ.get("AYCF_APP_DIR", Path.home() / "aycf-trip-planner")).expanduser()
expense_root = Path(os.environ.get("EXPENSE_APP_DIR", Path.home() / "Expense_manager")).expanduser()
entry = {
    "id": "expenses",
    "name": "Pocketwise",
    "description": "Expenses, income, budgets and debt payoff",
    "working_dir": str(expense_root),
    "service": "expense-manager",
    "install_command": [
        "bash",
        str(aycf_root / "termux" / "install-expense-manager.sh"),
    ],
    "port": port,
    "health_url": f"http://127.0.0.1:{port}/health",
    "open_url": f"http://127.0.0.1:{port}",
    "process_match": f"{expense_root}/.venv/bin/python termux/run-web.py",
}
registry.parent.mkdir(parents=True, exist_ok=True)
with registry.with_name(registry.name + ".lock").open("a") as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    payload = json.loads(registry.read_text()) if registry.exists() else {"apps": []}
    apps = payload["apps"]
    if not isinstance(apps, list):
        raise ValueError("Invalid apps registry")
    if any(row.get("id") != entry["id"] and str(row.get("port")) == str(port) for row in apps):
        raise ValueError(f"Another app is registered on port {port}. Check the saved port.")
    existing = next((row for row in apps if row.get("id") == entry["id"]), {})
    payload["apps"] = [row for row in apps if row.get("id") != entry["id"]] + [{**existing, **entry}]
    with tempfile.NamedTemporaryFile(mode="w", dir=registry.parent, delete=False) as handle:
        json.dump(payload, handle, indent=2)
        handle.write("\n")
    os.replace(handle.name, registry)
