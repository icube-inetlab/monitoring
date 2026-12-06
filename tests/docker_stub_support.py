"""A stand-in docker CLI for the installer tests: queries answered, changes recorded.

``docker ps`` (``docker container ls``) and ``docker inspect`` (``docker
container inspect``) answer from a fake container table, as the real CLI does
(checked on Docker 29.7):

- ``--filter name=RE`` is a regular expression searched (not matched) in each
  name, with or without its leading ``/``: ``name=monitoring-service`` also
  finds ``monitoring-service-ptp``, ``name=^monitoring-service$`` does not;
  filters of one key are ORed, of different keys ANDed; ``status=`` lists
  stopped containers without ``-a``; an unknown key is refused (exit 1);
- ``-a``, ``-q``, ``--format`` with ``{{.Names}}``, ``{{.ID}}``,
  ``{{.Status}}``, ``{{.State}}``, ``{{.Image}}`` (another field fails, exit
  1), the default table; an unknown flag exits 125;
- ``inspect`` with ``-f`` ``{{.State.Running}}``, ``{{.State.Status}}``,
  ``{{.Name}}``, ``{{.Id}}``: a missing container prints an empty line, its
  error on stderr, and exits 1;
- ``info``: the daemon's version, or, the daemon down, its error (exit 1), as
  every daemon call then.

``stop``, ``kill`` and ``rm`` also update the table (a stopped container is
``exited``, a removed one gone; the value of ``stop``'s ``-t``/``--timeout``
and ``-s``/``--signal``, and of ``kill``'s ``-s``, names no container). Every call is appended to a log as ``docker
<args>``. Any other call prints ``+ docker <args> [DRIVERS=<its DRIVERS>]``
(``other: "print"``, the installers' trace) or fails (``other: "fail"``).
"""

import json
import shlex
import sys
from pathlib import Path

DOCKER_STUB_PY = r'''
import hashlib, json, os, re, shutil, sys

config = json.loads(open(sys.argv[1]).read())
args = sys.argv[2:]


def env_or(key):
    name = config.get(key + "_env")
    if name:
        return os.environ.get(name)
    return config.get(key)


calls = env_or("calls")
if calls:
    with open(calls, "a") as log:
        log.write("docker " + " ".join(args) + "\n")
if config.get("env_log"):
    with open(config["env_log"], "a") as log:
        log.write(" ".join(args) + "|" + os.environ.get("ADECWATTS_PORT", "unset") + "|"
                  + os.environ.get("MCP39F_PORT", "unset") + "\n")
if config.get("env_record"):
    record_path, record_names = config["env_record"]
    with open(record_path, "a") as log:
        log.write(json.dumps({"args": args,
                              "env": {name: os.environ.get(name) for name in record_names}})
                  + "\n")
if config.get("snapshot") and " up " in " " + " ".join(args) + " ":
    deploy_dir, at_up = config["snapshot"]
    if not os.path.exists(at_up):
        shutil.copytree(deploy_dir, at_up, symlinks=True)


def daemon_up():
    name = config.get("daemon_env")
    return bool(os.environ.get(name)) if name else True


def table():
    """The containers, in order: [(name, state)]."""
    if config.get("containers_env"):
        words = (os.environ.get(config["containers_env"]) or "").split()
        return [tuple(word.rsplit(":", 1)) for word in words]
    path = config.get("containers")
    if path and os.path.exists(path):
        return [tuple(line.split()) for line in open(path).read().splitlines() if line.strip()]
    return []


def save(rows):
    path = config.get("containers")
    if path and not config.get("containers_env"):
        with open(path, "w") as out:
            out.write("".join(f"{name} {state}\n" for name, state in rows))


def ident(name):
    return hashlib.sha256(name.encode()).hexdigest()


STATUS = {"running": "Up 5 minutes", "exited": "Exited (0) 5 minutes ago", "created": "Created"}


def fields(name, state):
    return {"Names": name, "ID": ident(name)[:12], "Status": STATUS.get(state, state),
            "State": state, "Image": "monitoring-service"}


def render(template, values, kind):
    def one(match):
        key = match.group(1)
        if key not in values:
            sys.stderr.write(f"template: :1: executing at <.{key}>: can't evaluate field {key} "
                             f"in type {kind}\n")
            sys.exit(1)
        return str(values[key])
    if re.search(r"\{\{(?!\s*\.[A-Za-z.]+\s*\}\})", template):
        sys.stderr.write(f"template parsing error: unsupported by the stub: {template}\n")
        sys.exit(1)
    return re.sub(r"\{\{\s*\.([A-Za-z.]+)\s*\}\}", one, template)


def down():
    sys.stderr.write("Cannot connect to the Docker daemon at unix:///var/run/docker.sock. "
                     "Is the docker daemon running?\n")
    sys.exit(1)


def ps(rest):
    show_all = quiet = False
    template = None
    filters = []
    i = 0
    while i < len(rest):
        arg = rest[i]
        if arg in ("-a", "--all"):
            show_all = True
        elif arg in ("-q", "--quiet"):
            quiet = True
        elif arg == "--no-trunc":
            pass
        elif arg in ("-f", "--filter", "--format") and i + 1 < len(rest):
            i += 1
            if arg == "--format":
                template = rest[i]
            else:
                filters.append(rest[i])
        elif arg.startswith("--filter="):
            filters.append(arg.split("=", 1)[1])
        elif arg.startswith("--format="):
            template = arg.split("=", 1)[1]
        elif re.fullmatch(r"-[aq]+", arg):
            show_all = show_all or "a" in arg
            quiet = quiet or "q" in arg
        elif re.fullmatch(r"-[aq]*f.+", arg):
            show_all = show_all or "a" in arg.split("f", 1)[0]
            quiet = quiet or "q" in arg.split("f", 1)[0]
            filters.append(arg.split("f", 1)[1])
        else:
            sys.stderr.write(f"unknown flag: {arg}\nSee 'docker ps --help'.\n")
            sys.exit(125)
        i += 1
    if not daemon_up():
        down()
    by_key = {}
    for item in filters:
        key, sep, value = item.partition("=")
        if not sep or key not in ("name", "status"):
            sys.stderr.write(f"Error response from daemon: invalid filter '{item}'\n")
            sys.exit(1)
        by_key.setdefault(key, []).append(value)
    if "status" in by_key:
        show_all = True
    rows = []
    for name, state in table():
        if not show_all and state != "running":
            continue
        if "name" in by_key and not any(re.search(p, name) or re.search(p, "/" + name)
                                        for p in by_key["name"]):
            continue
        if "status" in by_key and state not in by_key["status"]:
            continue
        rows.append((name, state))
    if quiet:
        out = [ident(name)[:12] for name, _ in rows]
    elif template is not None:
        table_form = template.startswith("table")
        body = template[len("table"):].strip() if table_form else template
        out = [render(body, fields(name, state), "*formatter.ContainerContext")
               for name, state in rows]
    else:
        out = ["CONTAINER ID   IMAGE                COMMAND                  CREATED         STATUS"
               "                     PORTS     NAMES"]
        out += [f"{ident(name)[:12]}   monitoring-service   \"/opt/monitoring/...\"   5 minutes ago"
                f"   {STATUS.get(state, state):<26} {'':9} {name}" for name, state in rows]
    for line in out:
        print(line)
    sys.exit(0)


def inspect(rest, container_cmd):
    template = None
    names = []
    i = 0
    while i < len(rest):
        arg = rest[i]
        if arg in ("-f", "--format") and i + 1 < len(rest):
            i += 1
            template = rest[i]
        elif arg.startswith("--format="):
            template = arg.split("=", 1)[1]
        elif arg in ("--type",) and i + 1 < len(rest):
            i += 1
        elif arg in ("-s", "--size") or arg.startswith("--type="):
            pass
        elif arg.startswith("-"):
            sys.stderr.write(f"unknown flag: {arg}\n")
            sys.exit(125)
        else:
            names.append(arg)
        i += 1
    if not names:
        sys.stderr.write("\"docker inspect\" requires at least 1 argument.\n")
        sys.exit(1)
    if not daemon_up():
        down()
    known = dict(table())
    status = 0
    found = []
    for name in names:
        key = name[1:] if name.startswith("/") else name
        if key not in known:
            status = 1
            sys.stderr.write(f"Error response from daemon: No such container: {name}\n"
                             if container_cmd else f"error: no such object: {name}\n")
            continue
        found.append((key, known[key]))
    if template is not None:
        for key, state in found:
            values = {"State.Running": "true" if state == "running" else "false",
                      "State.Status": state, "Name": "/" + key, "Id": ident(key)}
            print(render(template, values, "*types.ContainerJSON"))
        if not found:
            print()
    else:
        print(json.dumps([{"Id": ident(key), "Name": "/" + key,
                           "State": {"Status": state, "Running": state == "running"}}
                          for key, state in found], indent=4))
    sys.exit(status)


# The options of stop and kill that take a value (``-t 35``): never a name.
VALUED = {"stop": ("-t", "--timeout", "--time", "-s", "--signal"),
          "kill": ("-s", "--signal")}


def change(command, rest):
    names = []
    i = 0
    while i < len(rest):
        if rest[i] in VALUED.get(command, ()):
            i += 1
        elif not rest[i].startswith("-"):
            names.append(rest[i])
        i += 1
    rows = table()
    if command in ("stop", "kill"):
        rows = [(name, "exited" if name in names else state) for name, state in rows]
    else:
        rows = [(name, state) for name, state in rows if name not in names]
    save(rows)


if args in (["--version"], ["-v"]):
    print("Docker version 29.7.2, build stub")
    sys.exit(0)
command = args[0] if args else ""
rest = args[1:]
container_cmd = command == "container" and bool(rest)
if container_cmd:
    command, rest = rest[0], rest[1:]
    command = {"ls": "ps", "list": "ps"}.get(command, command)
for verb, source, copy in config.get("snapshot_at", []):
    if command == verb and not os.path.exists(copy):
        shutil.copytree(source, copy, symlinks=True)
if command in config.get("fail_commands", []):
    sys.stderr.write(f"Error response from daemon: {command} failed (stub)\n")
    sys.exit(1)
if command == "info":
    if not daemon_up():
        down()
    print("Server Version: 29.7.2")
    sys.exit(0)
if command == "ps":
    ps(rest)
if command == "inspect":
    inspect(rest, container_cmd)
if config.get("other") == "fail" and not daemon_up():
    down()
if command in ("stop", "kill", "rm"):
    change(command, rest)
if config.get("other") == "fail":
    sys.stderr.write("docker stub: no such call here: " + " ".join(args) + "\n")
    sys.exit(1)
print("+ docker " + " ".join(args) + " [DRIVERS=" + os.environ.get("DRIVERS", "") + "]")
'''


def write_docker_stub(bin_dir: Path, root: Path, **config) -> Path:
    """Write a ``docker`` stand-in into ``bin_dir``, its program and settings into ``root``.

    ``config`` keys: ``calls`` (the log, a path) or ``calls_env`` (the variable
    naming it); ``containers`` (a file of ``name state`` lines, updated by
    stop/kill/rm) or ``containers_env`` (a variable of ``name:state`` words);
    ``daemon_env`` (a variable: the daemon answers when it is not empty; up
    when not given); ``other`` (``print`` or ``fail``); ``env_log`` (a file:
    ``<args>|<ADECWATTS_PORT>|<MCP39F_PORT>`` per call, ``unset`` for a
    variable not in its environment); ``env_record`` ([path, [names]]: one
    JSON line per call, ``{"args": [...], "env": {name: value or null}}``,
    null for a name not in its environment); ``snapshot`` ([deploy_dir,
    at_up]: the deployment directory copied when ``up`` first runs);
    ``snapshot_at`` ([[verb, directory, copy], ...]: ``directory`` copied when
    the first ``docker <verb>`` (``container <verb>`` included) runs, before it
    acts); ``fail_commands`` (verbs, e.g. ``["ps"]``, ``["stop"]``: logged,
    then exit 1 with a daemon error, changing nothing). Returns the stub.
    """
    program = root / "docker_stub.py"
    program.write_text(DOCKER_STUB_PY)
    settings = root / "docker_stub.json"
    settings.write_text(json.dumps(config, default=str))
    stub = bin_dir / "docker"
    stub.write_text(f"#!/bin/sh\nexec {shlex.quote(sys.executable)} -I "
                    f'{shlex.quote(str(program))} {shlex.quote(str(settings))} "$@"\n')
    stub.chmod(0o755)
    return stub
