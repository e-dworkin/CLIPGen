"""Shared pieces of the verifier layer: config loading, tool environment, tool runs.

A verifier config is a YAML file that says which backend to use and where its tool
and decks are. Paths in it may use ~, $VAR (from the config's env, then the
process environment) and are relative to the config file's folder.

Every check returns a dict with "status" set to one of:
    pass   the tool ran, the rules ran, and nothing was found
    fail   the tool ran and found errors (DRC results, or an LVS mismatch)
    error  the check could not run, or its outcome could not be read
A check is never reported as a pass unless its report was written by this run
and shows that rules were executed.
"""

import os
import re
import shutil
import subprocess
from pathlib import Path

import yaml

BACKENDS = ("calibre", "klayout", "pegasus", "pvs")
DEFAULT_TIMEOUT_S = 3600


class ConfigError(Exception):
    pass


def load_config(path):
    """Read a verifier config. Adds _path and _dir; checks the backend name."""
    path = Path(path).expanduser().resolve()
    if not path.exists():
        raise ConfigError(f"config {path} not found")
    cfg = yaml.safe_load(path.read_text()) or {}
    backend = cfg.get("backend")
    if backend not in BACKENDS:
        raise ConfigError(f"{path}: backend must be one of {', '.join(BACKENDS)}, not {backend!r}")
    cfg["_path"] = str(path)
    cfg["_dir"] = str(path.parent)
    return cfg


def _expand_vars(text, env):
    """Replace $VAR and ${VAR} from env; unknown variables are left as they are."""
    def sub(m):
        name = m.group(1) or m.group(2)
        return env.get(name, m.group(0))
    return re.sub(r"\$\{(\w+)\}|\$(\w+)", sub, text)


def resolve_path(cfg, value, env=None):
    """A path from the config: variables expanded, ~ expanded, relative to the config folder.

    Made absolute WITHOUT following symlinks: Cadence's bin/pvs, bin/pegasus etc. are
    symlinks to one wrapper that picks the tool from the name it was called by.
    """
    if value is None:
        return None
    text = _expand_vars(str(value), env if env is not None else tool_env(cfg))
    p = Path(text).expanduser()
    if not p.is_absolute():
        p = Path(cfg["_dir"]) / p
    return Path(os.path.normpath(str(p)))


def read_env_file(path):
    """KEY=VALUE lines; # comments and blank lines skipped."""
    out = {}
    for line in Path(path).read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            raise ConfigError(f"{path}: line without '=': {line[:40]!r}")
        key, value = line.split("=", 1)
        out[key.strip()] = value.strip()
    return out


def tool_env(cfg):
    """The tool's environment: the process environment, minus unset_env, plus env and env_file.

    env_file holds values that must stay local (license servers); the config only
    names the file.
    """
    env = dict(os.environ)
    for name in cfg.get("unset_env") or []:
        env.pop(name, None)
    for key, value in (cfg.get("env") or {}).items():
        env[key] = _expand_vars(str(value), env)
    if cfg.get("env_file"):
        f = Path(_expand_vars(str(cfg["env_file"]), env)).expanduser()
        if not f.is_absolute():
            f = Path(cfg["_dir"]) / f
        if not f.exists():
            raise ConfigError(f"env_file {f} not found (it holds the license variables)")
        env.update(read_env_file(f))
    return env


def tool_exe(cfg, env=None):
    """The backend's executable from cfg[<backend>]["exe"]; must exist and be executable."""
    section = cfg.get(cfg["backend"]) or {}
    exe = section.get("exe")
    if not exe:
        raise ConfigError(f"{cfg['_path']}: {cfg['backend']}.exe is not set")
    p = resolve_path(cfg, exe, env)
    if not p.exists() or not os.access(p, os.X_OK):
        raise ConfigError(f"{cfg['backend']} executable {p} not found or not executable")
    return p


def timeout_s(cfg):
    return int(cfg.get("timeout_s") or DEFAULT_TIMEOUT_S)


def fresh_dir(path):
    """An empty folder: removed first if it exists, so old results can't be read as new ones."""
    path = Path(path)
    if path.exists():
        shutil.rmtree(path)
    path.mkdir(parents=True)
    return path


def run_tool(cmd, cwd, env, log, timeout):
    """Run cmd with stdout and stderr to log. Returns (exit status, note).

    exit status is None when the command timed out or could not be started.
    """
    with open(log, "w") as f:
        f.write("# command: " + " ".join(str(c) for c in cmd) + "\n")
        f.flush()
        try:
            r = subprocess.run([str(c) for c in cmd], cwd=str(cwd), env=env, stdout=f,
                               stderr=subprocess.STDOUT, timeout=timeout)
            return r.returncode, None
        except subprocess.TimeoutExpired:
            return None, f"timed out after {timeout} s"
        except OSError as e:
            return None, f"could not start: {e}"


# ERROR/FATAL anywhere after a prefix (".cdnWrapperIndep:   ERROR: ..."), or a line
# starting with Error/error/Traceback.
ERROR_RX = re.compile(r"(^|[\s:\[])(\*+\s*)?(ERROR|FATAL)\b|^\s*(\*+\s*)?(Error|error|Fatal|Traceback)\b")
BANNER_RX = re.compile(r"^\s*(//|#\s*command:|-{5,}\s*$|={5,}\s*$)")


def log_lines(log, limit=5):
    """Why a run failed, from its log: its ERROR/FATAL lines, or else its last lines.

    Banner and comment lines (Calibre's // header mentions "sublicense") are skipped.
    """
    try:
        lines = Path(log).read_text(errors="replace").splitlines()
    except OSError:
        return []
    errs = []
    for l in lines:
        if ERROR_RX.search(l) and not BANNER_RX.match(l) and l.strip()[:300] not in errs:
            errs.append(l.strip()[:300])
    if errs:
        # First two and last three: tools that retry (PVS tries its own license, then
        # Pegasus's) log harmless errors early, and the fatal one comes last.
        return errs if len(errs) <= limit else errs[:2] + ["..."] + errs[-3:]
    tail = [l.strip()[:300] for l in lines if l.strip() and not BANNER_RX.match(l)]
    return ["(no ERROR line; log ends with:)"] + tail[-3:] if tail else []


def error(log, *notes):
    """A check result with status error."""
    out = {"status": "error", "log": str(log) if log else None}
    errs = [n for n in notes if n]
    if log:
        errs += log_lines(log)
    out["errors"] = errs or ["no further detail; see the log"]
    return out


def overall(results):
    """Combine check statuses: any error -> error, else any fail -> fail, else pass."""
    states = [r["status"] for r in results]
    if not states or "error" in states:
        return "error"
    return "fail" if "fail" in states else "pass"


def fill(template, values):
    """Fill {name} placeholders in a config string; unknown names are an error."""
    try:
        return str(template).format(**values)
    except KeyError as e:
        raise ConfigError(f"unknown placeholder {e} in {template!r}; known: {', '.join(sorted(values))}")
