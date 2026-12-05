#!/bin/sh
# Install the local TriMemory runtime copy on macOS (outside TCC-protected ~/Documents),
# launcher symlink, and default config. Scheduled launchd jobs are opt-in.
# --dry-run prints the intended operations and does not change files or launchd.
set -eu

if [ "$(uname -s)" != "Darwin" ]; then
    printf 'TriMemory currently supports macOS only (detected: %s).\n' "$(uname -s)" >&2
    exit 1
fi

dry_run=0
enable_launchd=0
enable_ui_launchd=0
for arg in "$@"; do
    case "$arg" in
        --dry-run) dry_run=1 ;;
        --enable-launchd) enable_launchd=1 ;;
        --enable-ui-launchd) enable_ui_launchd=1 ;;
        -h|--help) printf 'Usage: %s [--dry-run] [--enable-launchd] [--enable-ui-launchd]\n' "$0"; exit 0 ;;
        *) printf 'Unknown option: %s\n' "$arg" >&2; exit 2 ;;
    esac
done

PY_BIN="/usr/bin/python3"
if [ ! -x "$PY_BIN" ]; then
    PY_BIN=$(command -v python3 || true)
fi
if [ -z "$PY_BIN" ]; then
    printf 'python3 (>= 3.9 with SQLite FTS5 trigram) is required.\n' >&2
    exit 1
fi
"$PY_BIN" -c "
import sqlite3, sys
if sys.version_info < (3, 9):
    raise SystemExit('Python >= 3.9 is required')
conn = sqlite3.connect(':memory:')
try:
    conn.execute('CREATE VIRTUAL TABLE t USING fts5(x, tokenize=\"trigram\")')
finally:
    conn.close()
" >/dev/null 2>&1 || {
    printf 'Python >= 3.9 with SQLite FTS5 trigram support is required (checked: %s).\n' "$PY_BIN" >&2
    exit 1
}

repo_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd -P)
memory_dir=${TRIMEMORY_HOME:-"$HOME/.trimemory"}
memory_dir=$("$PY_BIN" -c 'from pathlib import Path; import sys; print(Path(sys.argv[1]).expanduser().resolve())' "$memory_dir")
runtime_dir="$HOME/.local/opt/trimemory"
bin_dir="$HOME/.local/bin"
agent_dir="$HOME/Library/LaunchAgents"
ui_pid_file="$memory_dir/sync/ui.pid"
ui_plist="$agent_dir/local.trimemory.ui.plist"
ui_launchd_active=0
if [ -f "$ui_plist" ]; then
    ui_plist_matches=$("$PY_BIN" -c "
import plistlib, sys
from pathlib import Path
plist_path = Path(sys.argv[1])
memory_dir = Path(sys.argv[2]).expanduser().resolve()
try:
    with plist_path.open('rb') as handle:
        data = plistlib.load(handle)
except Exception:
    raise SystemExit(0)
args = data.get('ProgramArguments') if isinstance(data, dict) else None
if not isinstance(args, list):
    raise SystemExit(0)
for idx, item in enumerate(args):
    if item == '--home' and idx + 1 < len(args) and isinstance(args[idx + 1], str):
        try:
            if Path(args[idx + 1]).expanduser().resolve() == memory_dir:
                print('1')
        except OSError:
            pass
        break
" "$ui_plist" "$memory_dir" 2>/dev/null || true)
    if [ "$ui_plist_matches" = "1" ] && launchctl print "gui/$(id -u)/local.trimemory.ui" >/dev/null 2>&1; then
        ui_launchd_active=1
    fi
fi
ui_restart_port=""
if [ "$ui_launchd_active" -eq 0 ] && [ "$enable_ui_launchd" -eq 0 ] && [ -f "$ui_pid_file" ]; then
    ui_restart_port=$("$PY_BIN" -c "
import json, os, subprocess, sys
from pathlib import Path
pid_file = Path(sys.argv[1])
memory_dir = str(Path(sys.argv[2]).expanduser().resolve())
try:
    info = json.loads(pid_file.read_text(encoding='utf-8'))
    pid = int(info.get('pid', 0))
    port = int(info.get('port', 18930) or 18930)
    recorded_home = str(info.get('home') or '')
except (OSError, ValueError, TypeError, json.JSONDecodeError):
    raise SystemExit(0)
if pid <= 0:
    raise SystemExit(0)
if recorded_home and str(Path(recorded_home).expanduser().resolve()) != memory_dir:
    raise SystemExit(0)
try:
    os.kill(pid, 0)
except OSError:
    raise SystemExit(0)
proc = subprocess.run(['ps', '-p', str(pid), '-o', 'stat=,command='], capture_output=True, text=True)
line = proc.stdout.strip()
if proc.returncode != 0 or not line:
    raise SystemExit(0)
parts = line.split(None, 1)
stat = parts[0]
cmdline = parts[1] if len(parts) > 1 else ''
if stat.startswith('Z'):
    raise SystemExit(0)
import re
expected_homes = {memory_dir, str(Path(memory_dir).expanduser().resolve())}
home_ok = any(
    re.search(r'(?:^|\s)--home[ =]' + re.escape(h) + r'(?:\s|$)', cmdline)
    for h in expected_homes if h
)
if (
    not re.search(r'(?:^|\s)trimemory\.cli(?:\s|$)', cmdline)
    or not re.search(r'(?:^|\s)ui(?:\s|$)', cmdline)
    or not home_ok
):
    raise SystemExit(0)
print(port if 1 <= port <= 65535 else 18930)
" "$ui_pid_file" "$memory_dir" 2>/dev/null || true)
fi

printf 'Runtime:  %s (synced from %s)\n' "$runtime_dir" "$repo_dir"
printf 'Launcher: %s -> %s\n' "$bin_dir/trimemory" "$runtime_dir/bin/trimemory"
printf 'Config:   %s/config.json (preserve existing)\n' "$memory_dir"
if [ "$enable_launchd" -eq 1 ]; then
    printf 'Launchd:  render and enable scan + consolidate in %s\n' "$agent_dir"
fi
if [ "$enable_ui_launchd" -eq 1 ]; then
    printf 'Launchd:  render and enable UI keep-alive in %s\n' "$agent_dir"
elif [ "$ui_launchd_active" -eq 1 ]; then
    printf 'UI:       kickstart launchd service local.trimemory.ui\n'
elif [ -n "$ui_restart_port" ]; then
    printf 'UI:       restart detached UI server on 127.0.0.1:%s\n' "$ui_restart_port"
fi
if [ "$dry_run" -eq 1 ]; then
    printf 'Dry run: no changes made.\n'
    exit 0
fi

mkdir -p "$bin_dir" "$memory_dir/sync/logs" "$(dirname -- "$runtime_dir")"
# Sync runtime code into ~/.local/opt/trimemory so launchd (/usr/bin/python3)
# never hits macOS TCC Operation not permitted when the git repo lives under ~/Documents.
PYTHONDONTWRITEBYTECODE=1 "$PY_BIN" - "$repo_dir" "$runtime_dir" <<'PY'
import os, shutil, stat, sys
from pathlib import Path
repo, runtime = Path(sys.argv[1]), Path(sys.argv[2])
staging = runtime.parent / ('.trimemory-runtime-' + str(os.getpid()))
if staging.exists():
    shutil.rmtree(staging)
staging.mkdir(parents=True)
for item in ('bin', 'src', 'launchd', 'skills'):
    src = repo / item
    if src.is_dir():
        shutil.copytree(src, staging / item, ignore=shutil.ignore_patterns('__pycache__', '*.pyc', '.DS_Store'))
launcher = staging / 'bin' / 'trimemory'
if launcher.is_file():
    launcher.chmod(stat.S_IMODE(launcher.stat().st_mode) | 0o111)
old = runtime.parent / ('.trimemory-runtime-old-' + str(os.getpid()))
if old.exists():
    shutil.rmtree(old)
if runtime.exists():
    os.replace(runtime, old)
os.replace(staging, runtime)
if old.exists():
    shutil.rmtree(old)
PY

# Keep installed AGY/Codex skills and standalone Stop hook aligned with this runtime.
PYTHONDONTWRITEBYTECODE=1 "$PY_BIN" - "$runtime_dir" "$HOME/.gemini/config" "$HOME/.codex" <<'PY'
import os, sys, tempfile
from pathlib import Path
runtime, agy_config, codex_home = map(Path, sys.argv[1:])
skill_files = [p for p in (runtime / 'skills/trimemory').glob('SKILL*.md') if p.is_file()]
pairs = []
if agy_config.is_dir():
    for sf in skill_files:
        pairs.append((sf, agy_config / 'skills/trimemory' / sf.name))
    pairs.append((runtime / 'src/trimemory/output_link_audit.py', agy_config / 'scripts/verify_final_output.py'))
if codex_home.is_dir():
    for sf in skill_files:
        pairs.append((sf, codex_home / 'skills/trimemory' / sf.name))
for source, target in pairs:
    if not source.is_file():
        continue
    if source.resolve() == target.resolve() or (target.is_file() and source.read_bytes() == target.read_bytes()):
        continue
    target = target.resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix='.trimemory-', dir=str(target.parent))
    try:
        with os.fdopen(fd, 'wb') as handle:
            handle.write(source.read_bytes())
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
PY

if [ -e "$bin_dir/trimemory" ] || [ -L "$bin_dir/trimemory" ]; then
    existing_target=$(readlink "$bin_dir/trimemory" || true)
    if [ "$existing_target" = "$repo_dir/bin/trimemory" ]; then
        ln -snf "$runtime_dir/bin/trimemory" "$bin_dir/trimemory"
    elif [ "$existing_target" != "$runtime_dir/bin/trimemory" ]; then
        printf 'Existing launcher preserved: %s\n' "$bin_dir/trimemory" >&2
        exit 1
    fi
else
    ln -s "$runtime_dir/bin/trimemory" "$bin_dir/trimemory"
fi

# Exclusive creation preserves an existing config, including under concurrent installs.
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$runtime_dir/src" "$PY_BIN" - "$memory_dir" <<'PY'
import json, os, sys
from pathlib import Path
from trimemory.config import AppConfig
path = Path(sys.argv[1]) / 'config.json'
try:
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
except FileExistsError:
    pass
else:
    with os.fdopen(fd, 'w', encoding='utf-8') as handle:
        json.dump(AppConfig().to_dict(), handle, ensure_ascii=False, indent=2)
        handle.write('\n')
PY

if [ "$enable_launchd" -eq 1 ]; then
    mkdir -p "$agent_dir"
    # plistlib handles XML escaping for paths containing spaces or special characters.
    "$PY_BIN" - "$runtime_dir" "$memory_dir" "$agent_dir" "$HOME" <<'PY'
import json, os, plistlib, sys, tempfile
from pathlib import Path
runtime, memory, destination, user_home = map(Path, sys.argv[1:])
sched = {}
cfg_file = memory / 'config.json'
if cfg_file.is_file():
    try:
        raw_cfg = json.loads(cfg_file.read_text(encoding='utf-8'))
        if isinstance(raw_cfg, dict) and isinstance(raw_cfg.get('schedule'), dict):
            sched = raw_cfg['schedule']
    except Exception:
        pass
def _safe_int(val, default):
    if isinstance(val, bool) or val is None:
        return default
    try:
        return int(val)
    except (TypeError, ValueError):
        return default
scan_min = max(1, min(1440, _safe_int(sched.get('scan_interval_minutes', 30), 30)))
cons_hour = max(0, min(23, _safe_int(sched.get('consolidate_hour', 4), 4)))
cons_min = max(0, min(59, _safe_int(sched.get('consolidate_minute', 0), 0)))
def render(value):
    if isinstance(value, str):
        return (value.replace('__TRIMEMORY_REPO__', str(runtime))
                     .replace('__TRIMEMORY_HOME__', str(memory))
                     .replace('__USER_HOME__', str(user_home)))
    if isinstance(value, list):
        return [render(item) for item in value]
    if isinstance(value, dict):
        return {key: render(item) for key, item in value.items()}
    return value
for name in ('local.trimemory.scan', 'local.trimemory.consolidate'):
    path = destination / (name + '.plist')
    with (runtime / 'launchd' / (name + '.plist')).open('rb') as handle:
        data = render(plistlib.load(handle))
    if name == 'local.trimemory.scan':
        data['StartInterval'] = scan_min * 60
    elif name == 'local.trimemory.consolidate':
        data['StartCalendarInterval'] = {'Hour': cons_hour, 'Minute': cons_min}
    contents = plistlib.dumps(data)
    fd, temporary = tempfile.mkstemp(prefix='.trimemory-', dir=str(destination))
    try:
        with os.fdopen(fd, 'wb') as handle:
            handle.write(contents)
        os.replace(temporary, str(path))
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
PY
    uid=$(id -u)
    for name in local.trimemory.scan local.trimemory.consolidate; do
        if launchctl print "gui/$uid/$name" >/dev/null 2>&1; then
            launchctl bootout "gui/$uid" "$agent_dir/$name.plist" >/dev/null 2>&1 || true
        fi
        launchctl bootstrap "gui/$uid" "$agent_dir/$name.plist"
    done
fi
if [ "$enable_ui_launchd" -eq 1 ]; then
    mkdir -p "$agent_dir"
    "$PY_BIN" - "$runtime_dir" "$memory_dir" "$agent_dir" "$HOME" <<'PY'
import os, plistlib, sys, tempfile
from pathlib import Path
runtime, memory, destination, user_home = map(Path, sys.argv[1:])
def render(value):
    if isinstance(value, str):
        return (value.replace('__TRIMEMORY_REPO__', str(runtime))
                     .replace('__TRIMEMORY_HOME__', str(memory))
                     .replace('__USER_HOME__', str(user_home)))
    if isinstance(value, list):
        return [render(item) for item in value]
    if isinstance(value, dict):
        return {key: render(item) for key, item in value.items()}
    return value
name = 'local.trimemory.ui'
path = destination / (name + '.plist')
with (runtime / 'launchd' / (name + '.plist')).open('rb') as handle:
    data = render(plistlib.load(handle))
contents = plistlib.dumps(data)
fd, temporary = tempfile.mkstemp(prefix='.trimemory-', dir=str(destination))
try:
    with os.fdopen(fd, 'wb') as handle:
        handle.write(contents)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, str(path))
finally:
    if os.path.exists(temporary):
        os.unlink(temporary)
PY
    if [ -f "$ui_pid_file" ]; then
        "$bin_dir/trimemory" --home "$memory_dir" ui --stop >/dev/null || true
    fi
    uid=$(id -u)
    if launchctl print "gui/$uid/local.trimemory.ui" >/dev/null 2>&1; then
        launchctl bootout "gui/$uid" "$ui_plist" >/dev/null 2>&1 || true
        for _ in 1 2 3 4 5 6 7 8 9 10; do
            launchctl print "gui/$uid/local.trimemory.ui" >/dev/null 2>&1 || break
            sleep 0.1
        done
    fi
    bootstrapped=0
    for attempt in 1 2 3; do
        if launchctl bootstrap "gui/$uid" "$ui_plist"; then
            bootstrapped=1
            break
        fi
        [ "$attempt" -lt 3 ] && sleep 0.2
    done
    [ "$bootstrapped" -eq 1 ] || exit 1
    printf 'UI launchd keep-alive enabled (local.trimemory.ui -> http://127.0.0.1:18930/)\n'
elif [ "$ui_launchd_active" -eq 1 ]; then
    uid=$(id -u)
    launchctl kickstart -k "gui/$uid/local.trimemory.ui"
    printf 'UI launchd service restarted (local.trimemory.ui)\n'
elif [ -n "$ui_restart_port" ]; then
    "$bin_dir/trimemory" --home "$memory_dir" ui --stop >/dev/null
    "$bin_dir/trimemory" --home "$memory_dir" ui --port "$ui_restart_port" --detach --no-open >/dev/null
    printf 'UI restarted on http://127.0.0.1:%s/\n' "$ui_restart_port"
fi
