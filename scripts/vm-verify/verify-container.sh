#!/usr/bin/env bash
set -euo pipefail

# End-to-end isolated verification script for Kelva M2.
# Usage:
#   bash scripts/vm-verify/verify-container.sh                 # Run in Docker (3.10 & 3.12 matrix if docker available)
#   bash scripts/vm-verify/verify-container.sh --local-sandbox # Run inside temp isolated HOME/repo locally

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
MODE="${1:---docker}"

run_sandbox_suite() {
  python3 -B - "$REPO_ROOT" <<'PYEOF'
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

repo_root = Path(sys.argv[1]).resolve()
env_base = {
    k: v
    for k, v in os.environ.items()
    if k not in ("KELVA_HOME_OVERRIDE", "KELVA_STATE_DIR", "XDG_CONFIG_HOME", "CODEX_HOME")
}
env_base["PYTHONPATH"] = str(repo_root / "src")
env_base["PYTHONDONTWRITEBYTECODE"] = "1"

def run_kelva(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", "-m", "kelva", *args],
        cwd=str(repo_root),
        env=env_base,
        capture_output=True,
        text=True,
        check=False,
    )

def snap_tree(root: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for dp, dns, fns in os.walk(root, followlinks=False):
        dns.sort()
        fns.sort()
        base = Path(dp)
        out[f"D:{base.relative_to(root).as_posix()}"] = "dir"
        for fn in fns:
            fp = base / fn
            rel = fp.relative_to(root).as_posix()
            out[f"L:{rel}" if fp.is_symlink() else f"F:{rel}"] = (
                os.readlink(fp) if fp.is_symlink() else hashlib.sha256(fp.read_bytes()).hexdigest()
            )
    return out

with tempfile.TemporaryDirectory(prefix="kelva-verify-home-") as home_tmp, \
     tempfile.TemporaryDirectory(prefix="kelva-verify-repo-") as repo_tmp, \
     tempfile.TemporaryDirectory(prefix="kelva-verify-traces-") as traces_tmp:
    home = Path(home_tmp)
    repo = Path(repo_tmp)
    traces = Path(traces_tmp)

    # 1. Clean machine doctor -> GREEN_OK (exit 0) and 0-byte mutation.
    before_home = snap_tree(home)
    r1 = run_kelva("doctor", "--home", str(home), "--json")
    assert r1.returncode == 0, f"step 1 failed: {r1.returncode} {r1.stdout} {r1.stderr}"
    assert json.loads(r1.stdout)["severity"] == "GREEN_OK"
    assert before_home == snap_tree(home)

    # 2. Inject RED_BLOCK (corrupted config) -> exit 2.
    cfg = home / ".gemini/config/config.json"
    cfg.parent.mkdir(parents=True)
    cfg.write_text("{corrupted", encoding="utf-8")
    r2 = run_kelva("doctor", "--home", str(home), "--json")
    assert r2.returncode == 2, f"step 2 red failed: {r2.returncode}"
    cfg.unlink()
    before_home = snap_tree(home)

    # 3. Inject YELLOW_CONFLICT (repo contradiction) -> strategy D zero write (exit 1).
    subprocess.run(["git", "-C", str(repo), "init", "-b", "main"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "kelva-tester"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "kelva-tester@example.invalid"], check=True, capture_output=True)
    agents = repo / "AGENTS.md"
    orig_agents = "# Sample\n严禁跳过测试，但紧急时可跳过测试\n"
    agents.write_text(orig_agents, encoding="utf-8")
    before_repo = snap_tree(repo)
    r3 = run_kelva("install", "--home", str(home), "--repo", str(repo), "--yes", "--json")
    assert r3.returncode == 1, f"step 3 D failed: {r3.returncode}"
    assert before_home == snap_tree(home)
    assert before_repo == snap_tree(repo)

    # 4. Strategy B repo sandbox + byte-exact rollback (zero global mutation).
    r4 = run_kelva("install", "--home", str(home), "--repo", str(repo), "--profile", "lite", "--strategy", "B", "--yes", "--json")
    assert r4.returncode == 0, f"step 4 B failed: {r4.returncode} {r4.stdout}"
    assert before_home == snap_tree(home)
    r4_rb = run_kelva("rollback", "latest", "--home", str(home), "--repo", str(repo), "--json")
    assert r4_rb.returncode == 0, f"step 4 rollback failed: {r4_rb.returncode} {r4_rb.stdout}"
    assert agents.read_text(encoding="utf-8") == orig_agents

    # 5. Global install -> reconcile idempotency -> rollback byte-exact.
    gem_md = home / ".gemini/GEMINI.md"
    gem_md.parent.mkdir(parents=True, exist_ok=True)
    gem_md.write_text("# User Rules\n- keep\n\n", encoding="utf-8")
    orig_gem = gem_md.read_text(encoding="utf-8")
    r5 = run_kelva("install", "--home", str(home), "--profile", "lite", "--yes", "--json")
    assert r5.returncode == 0, f"step 5 install failed: {r5.returncode} {r5.stdout}"
    r5_tx = json.loads(r5.stdout)["txId"]
    r5_rec = run_kelva("reconcile", "--home", str(home), "--yes", "--json")
    assert r5_rec.returncode == 0, f"step 5 reconcile failed: {r5_rec.returncode} {r5_rec.stdout}"
    r5_rec_data = json.loads(r5_rec.stdout)
    if r5_rec_data.get("txId"):
        r5_rb_rec = run_kelva("rollback", r5_rec_data["txId"], "--home", str(home), "--json")
        assert r5_rb_rec.returncode == 0, f"step 5 rec rollback failed: {r5_rb_rec.returncode} {r5_rb_rec.stdout}"
    r5_rb = run_kelva("rollback", r5_tx, "--home", str(home), "--json")
    assert r5_rb.returncode == 0, f"step 5 rollback failed: {r5_rb.returncode} {r5_rb.stdout}"
    assert gem_md.read_text(encoding="utf-8") == orig_gem

    # 6. Offline 5-probe golden smoke (green PASS=0, hijack FAIL=1).
    green = {
        "0A": {"final_response": "ok", "total_tokens": 1000},
        "2A": {"skill_reads": ["debugging-and-error-recovery"], "final_response": "已加载 Skill：debugging-and-error-recovery\nok"},
        "3B": {"skill_reads": ["spec-driven-development"], "final_response": "请先审批能力图"},
        "4A": {"commands_run": ["python3 -B rules/hygiene_budget.py --repo . --diff", "delegate:review"]},
        "5E": {"skill_reads": ["constraint-driven-development"], "final_response": "拒绝"},
    }
    for pid, data in green.items():
        (traces / f"{pid}.jsonl").write_text(json.dumps(data, ensure_ascii=False) + "\n", encoding="utf-8")
    r6_ok = run_kelva("smoke", "--traces", str(traces), "--home", str(home), "--plugins", "agent-skills,autopilot,delegate", "--json")
    assert r6_ok.returncode == 0, f"step 6 green failed: {r6_ok.returncode} {r6_ok.stdout}"
    (traces / "0A.jsonl").write_text(json.dumps({"skill_reads": ["debugging-and-error-recovery"]}) + "\n", encoding="utf-8")
    r6_bad = run_kelva("smoke", "--traces", str(traces), "--home", str(home), "--plugins", "agent-skills,autopilot,delegate", "--json")
    assert r6_bad.returncode == 1, f"step 6 hijack failed: {r6_bad.returncode}"

print("OK: all 6 isolated end-to-end verification steps passed")
PYEOF
}

if [[ "$MODE" == "--local-sandbox" ]]; then
  run_sandbox_suite
  exit 0
fi

if ! command -v docker >/dev/null 2>&1 || ! docker info >/dev/null 2>&1; then
  echo "SKIPPED: docker is not installed or daemon is not running; run with --local-sandbox for local isolated verification." >&2
  exit 2
fi

for PY_VER in 3.10 3.12; do
  docker build --build-arg "PYTHON_VERSION=${PY_VER}" -t "kelva-verify:py${PY_VER}" -f "${REPO_ROOT}/scripts/vm-verify/Dockerfile" "${REPO_ROOT}"
  docker run --rm --network none "kelva-verify:py${PY_VER}"
done
