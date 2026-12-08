"""A stand-in docker CLI for the installer tests: queries answered, changes recorded.

``docker ps`` (``docker container ls``) and ``docker inspect`` (``docker
container inspect``) answer from a fake container table, as the real CLI does
(checked on Docker 29.7 and 29.10). Each container has an ID (64 hex digits),
a name, a state (``running``, ``restarting``, ``paused``, ``exited``,
``created``, ...), labels and an environment:

- ``--filter name=RE`` is a regular expression searched (not matched) in each
  name, with or without its leading ``/``: ``name=monitoring-service`` also
  finds ``monitoring-service-ptp``, ``name=^monitoring-service$`` does not;
  ``label=KEY=VALUE`` holds that label with exactly that value, ``label=KEY``
  holds the label (any value); ``id=PREFIX`` an ID starting with it;
  ``status=STATE`` that state (an unknown one is refused, exit 1). Filters of
  one key are ORed, but ``label=`` filters are ANDed; different keys are
  ANDed; ``status=`` lists stopped containers without ``-a``; an unknown key
  is refused (exit 1);
- without ``-a`` (and without ``status=``) only the running, restarting and
  paused containers are listed;
- ``-q`` prints the IDs, 12 digits, all 64 with ``--no-trunc``; ``--format``
  runs a Go template on each container (``.Names``, ``.ID``, ``.Status``,
  ``.State``, ``.Image``, ``.Labels``, ``.Label "key"``: empty for a missing
  label); the default table; an unknown flag exits 125;
- ``inspect`` takes names (a leading ``/`` allowed), full IDs and unique ID
  prefixes; ``-f``/``--format`` runs a Go template on each container found,
  one line each, in argument order, on ``.Id``, ``.Name`` (its leading
  ``/``), ``.State.Status``, ``.State.Running`` (true when running,
  restarting or paused), ``.State.Paused``, ``.State.Restarting``,
  ``.Config.Labels`` (a map: ``index`` on a missing label is empty),
  ``.Config.Env`` (a list), ``.Config.Image``; a missing container prints its
  error on stderr and makes the call exit 1 (an empty line when none was
  found); a template error prints an empty line and fails (exit 1);
- the templates (the Go ``text/template`` subset docker's callers use):
  fields, ``(...)``, ``if``/``else``/``end``, ``range``/``end`` (``.`` each
  item), and the functions ``eq`` (whole values, an error across types),
  ``ne``, ``not``, ``index``, ``json`` (Go's JSON: ``""`` for an empty
  string, ``<``, ``>``, ``&`` kept), ``len``; anything else fails as a
  template error, loudly;
- ``info``: the daemon's version, or, the daemon down, its error (exit 1), as
  every daemon call then.

``stop`` and ``kill`` (a running, restarting or paused container becomes
``exited``) and ``rm`` (gone) take names and IDs as ``inspect`` does; one that
names no container prints ``Error response from daemon: No such container:
X`` and makes the call exit 1, the others still acted on; the value of
``stop``'s ``-t``/``--timeout`` and ``-s``/``--signal``, and of ``kill``'s
``-s``, names no container. Every call is appended to a log as ``docker
<args>``. Any other call (and stop, kill, rm) prints ``+ docker <args>
[DRIVERS=<its DRIVERS>]`` (``other: "print"``, the installers' trace) or
fails (``other: "fail"``).

The container table is a file of lines, each either ``name state`` (a
container without labels or environment, its ID derived from its name) or a
JSON object as :func:`container` makes; or a variable of ``name:state`` words.
"""

import hashlib
import json
import shlex
import sys
from pathlib import Path

# Compose's labels on the containers it makes.
PROJECT_LABEL = "com.docker.compose.project"
SERVICE_LABEL = "com.docker.compose.service"
ONEOFF_LABEL = "com.docker.compose.oneoff"


def container_id(name: str, generation: int = 0) -> str:
    """The stub's ID of a container named ``name`` (64 hex digits); another
    ``generation`` gives another container by the same name."""
    seed = name if generation == 0 else f"{name}#{generation}"
    return hashlib.sha256(seed.encode()).hexdigest()


def container(name: str, state: str = "running", *, project: str | None = None,
              service: str | None = None, oneoff: str | None = None, env=(),
              labels: dict | None = None, generation: int = 0) -> dict:
    """A container of the stub's table. ``project`` and ``service`` set Compose's
    labels (none when None), and then ``oneoff`` defaults to ``False`` as
    Compose sets it on a service container (``True``: a ``compose run`` one);
    ``labels`` any others (they win); ``env`` its environment (``KEY=VALUE``
    strings, in order)."""
    all_labels = {}
    if project is not None:
        all_labels[PROJECT_LABEL] = project
    if service is not None:
        all_labels[SERVICE_LABEL] = service
    if oneoff is not None:
        all_labels[ONEOFF_LABEL] = oneoff
    elif project is not None:
        all_labels[ONEOFF_LABEL] = "False"
    all_labels.update(labels or {})
    return {"id": container_id(name, generation), "name": name, "state": state,
            "labels": all_labels, "env": list(env)}


def table_line(row) -> str:
    """One line of the table file: ``name state`` for a (name, state) pair, JSON
    for a :func:`container`."""
    if isinstance(row, dict):
        return json.dumps(row, sort_keys=True)
    name, state = row
    return f"{name} {state}"


def read_table(path: Path) -> list[dict]:
    """The table file's containers, in order, each as :func:`container` makes it."""
    rows = []
    for line in Path(path).read_text().splitlines():
        if not line.strip():
            continue
        if line.startswith("{"):
            rows.append(json.loads(line))
        else:
            name, state = line.split()
            rows.append(container(name, state))
    return rows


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


def ident(name):
    return hashlib.sha256(name.encode()).hexdigest()


def plain(name, state):
    return {"id": ident(name), "name": name, "state": state, "labels": {}, "env": [],
            "plain": True}


def table():
    """The containers, in order, as dicts (id, name, state, labels, env)."""
    if config.get("containers_env"):
        words = (os.environ.get(config["containers_env"]) or "").split()
        return [plain(*word.rsplit(":", 1)) for word in words]
    path = config.get("containers")
    rows = []
    if path and os.path.exists(path):
        for line in open(path).read().splitlines():
            if not line.strip():
                continue
            if line.startswith("{"):
                row = json.loads(line)
                row.setdefault("id", ident(row["name"]))
                row.setdefault("labels", {})
                row.setdefault("env", [])
                rows.append(row)
            else:
                rows.append(plain(*line.split()))
    return rows


def save(rows):
    path = config.get("containers")
    if path and not config.get("containers_env"):
        lines = []
        for row in rows:
            if row.get("plain"):
                lines.append(f"{row['name']} {row['state']}\n")
            else:
                lines.append(json.dumps({k: v for k, v in row.items() if k != "plain"},
                                        sort_keys=True) + "\n")
        with open(path, "w") as out:
            out.write("".join(lines))


STATES = ("created", "running", "paused", "restarting", "removing", "exited", "dead")
# The states docker ps lists without -a: State.Running is true.
UP = ("running", "restarting", "paused")
STATUS = {"running": "Up 5 minutes", "exited": "Exited (0) 5 minutes ago", "created": "Created",
          "paused": "Up 5 minutes (Paused)", "restarting": "Restarting (1) 5 seconds ago",
          "dead": "Dead", "removing": "Removal In Progress"}


# --- Go text/template, the subset docker's callers use ---------------------

class TemplateError(Exception):
    pass


def go_json(value):
    """Go's JSON as docker's json function writes it: HTML characters kept,
    U+2028/9 and control characters escaped, no spaces."""
    if isinstance(value, str):
        out = ['"']
        for ch in value:
            code = ord(ch)
            if ch == '"':
                out.append('\\"')
            elif ch == "\\":
                out.append("\\\\")
            elif ch == "\n":
                out.append("\\n")
            elif ch == "\r":
                out.append("\\r")
            elif ch == "\t":
                out.append("\\t")
            elif code < 0x20 or code in (0x2028, 0x2029):
                out.append(f"\\u{code:04x}")
            else:
                out.append(ch)
        out.append('"')
        return "".join(out)
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return "null"
    if isinstance(value, dict):
        return "{" + ",".join(go_json(k) + ":" + go_json(v) for k, v in sorted(value.items())) + "}"
    if isinstance(value, list):
        return "[" + ",".join(go_json(v) for v in value) + "]"
    return json.dumps(value)


def go_text(value):
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return "<nil>"
    if isinstance(value, dict):
        return "map[" + " ".join(f"{k}:{go_text(v)}" for k, v in sorted(value.items())) + "]"
    if isinstance(value, list):
        return "[" + " ".join(go_text(v) for v in value) + "]"
    return str(value)


def truth(value):
    return not (value is None or value is False or value == 0 and not isinstance(value, str)
                or value in ("", [], {}))


TOKEN = re.compile(r'\s*(?:(\()|(\))|(\.[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*)'
                   r'|(\.)|"((?:[^"\\]|\\.)*)"|([A-Za-z_][A-Za-z0-9_]*)|(-?[0-9]+))')


def lex(expr):
    tokens, pos = [], 0
    while pos < len(expr):
        if expr[pos:].strip() == "":
            break
        match = TOKEN.match(expr, pos)
        if not match or match.end() == pos:
            raise TemplateError(f"template parsing error: unsupported by the stub: {expr}")
        group = match.lastindex
        value = match.group(group)
        if group == 5:
            value = json.loads('"' + value + '"')
        tokens.append((("(", ")", "field", "dot", "str", "ident", "num")[group - 1], value))
        pos = match.end()
    return tokens


def parse_command(tokens, pos, closing):
    """The operands of one command up to ``)`` (closing) or the end: [(kind, value)]."""
    args = []
    while pos < len(tokens):
        kind, value = tokens[pos]
        if kind == ")":
            if not closing:
                raise TemplateError("template parsing error: unexpected right paren")
            return args, pos + 1
        if kind == "(":
            sub, pos = parse_command(tokens, pos + 1, True)
            args.append(("sub", sub))
            continue
        if kind == "field":
            value = value[1:].split(".")
        if kind == "num":
            value = int(value)
        args.append((kind, value))
        pos += 1
    if closing:
        raise TemplateError("template parsing error: unclosed left paren")
    return args, pos


def operand(arg, dot):
    kind, value = arg
    if kind == "dot":
        return dot
    if kind in ("str", "num"):
        return value
    if kind == "sub":
        return run_command(value, dot)
    if kind == "field":
        return field(dot, value, ())
    if kind == "ident":
        return call_function(value, [])
    raise TemplateError("template parsing error: unexpected operand")


def field(dot, path, call_args):
    current = dot
    for i, key in enumerate(path):
        if not isinstance(current, dict) or key not in current:
            raise TemplateError(f"template: :1: executing \"\" at <.{'.'.join(path)}>: "
                                f"can't evaluate field {key}")
        current = current[key]
        if callable(current):
            current = current(*(call_args if i == len(path) - 1 else ()))
        elif call_args and i == len(path) - 1:
            raise TemplateError(f"template: :1: executing \"\" at <.{'.'.join(path)}>: "
                                f"{key} has arguments but cannot be invoked")
    return current


def same_kind(a, b):
    kinds = (bool, int, str)
    for kind in kinds:
        if isinstance(a, kind) or isinstance(b, kind):
            return type(a) is type(b)
    return False


def call_function(name, values):
    if name in ("eq", "ne"):
        if len(values) < 2:
            raise TemplateError(f"template: :1: error calling {name}: missing argument")
        first = values[0]
        found = False
        for other in values[1:]:
            if not same_kind(first, other):
                raise TemplateError(f"template: :1: error calling {name}: incompatible types "
                                    "for comparison")
            found = found or first == other
        return found if name == "eq" else not found
    if name == "not" and len(values) == 1:
        return not truth(values[0])
    if name == "len" and len(values) == 1:
        return len(values[0])
    if name == "json" and len(values) == 1:
        return go_json(values[0])
    if name == "index" and len(values) >= 2:
        current = values[0]
        for key in values[1:]:
            if isinstance(current, dict) or current is None:
                current = (current or {}).get(key, "")
            elif isinstance(current, list) and isinstance(key, int) and 0 <= key < len(current):
                current = current[key]
            else:
                raise TemplateError("template: :1: error calling index: cannot index")
        return current
    raise TemplateError(f"template: :1: function \"{name}\" not defined or misused")


def run_command(args, dot):
    if not args:
        raise TemplateError("template parsing error: missing value for command")
    head = args[0]
    if head[0] == "ident":
        return call_function(head[1], [operand(arg, dot) for arg in args[1:]])
    if head[0] == "field" and len(args) > 1:
        return field(dot, head[1], [operand(arg, dot) for arg in args[1:]])
    if len(args) != 1:
        raise TemplateError("template: :1: can't give argument to non-function")
    return operand(head, dot)


def pipeline(expr):
    if "|" in expr.replace('"|"', ""):
        raise TemplateError(f"template parsing error: unsupported by the stub: {expr}")
    args, _ = parse_command(lex(expr), 0, False)
    return args


def parse(template):
    """The template's tree: [("text", s) | ("action", args) | ("if", args, then, else)
    | ("range", args, body)]."""
    pieces = re.split(r"(\{\{.*?\}\})", template, flags=re.S)
    root = []
    stack = [(root, None)]
    for piece in pieces:
        if not piece:
            continue
        if not (piece.startswith("{{") and piece.endswith("}}")):
            stack[-1][0].append(("text", piece))
            continue
        inner = piece[2:-2]
        if inner.startswith("-") or inner.endswith("-") or inner.strip().startswith("/*"):
            raise TemplateError(f"template parsing error: unsupported by the stub: {piece}")
        inner = inner.strip()
        word = inner.split(None, 1)[0] if inner else ""
        if word in ("if", "range"):
            node = [word, pipeline(inner[len(word):]), [], []]
            stack[-1][0].append(node)
            stack.append((node[2], node))
        elif word == "else" and inner == "else":
            body, node = stack[-1]
            if node is None or node[0] != "if" or body is not node[2]:
                raise TemplateError("template parsing error: unexpected {{else}}")
            stack[-1] = (node[3], node)
        elif word == "end" and inner == "end":
            if len(stack) == 1:
                raise TemplateError("template parsing error: unexpected {{end}}")
            stack.pop()
        elif word in ("else", "end", "with", "define", "template", "block", "break", "continue"):
            raise TemplateError(f"template parsing error: unsupported by the stub: {piece}")
        else:
            stack[-1][0].append(("action", pipeline(inner)))
    if len(stack) != 1:
        raise TemplateError("template parsing error: unexpected EOF")
    return root


def execute(nodes, dot):
    out = []
    for node in nodes:
        kind = node[0]
        if kind == "text":
            out.append(node[1])
        elif kind == "action":
            out.append(go_text(run_command(node[1], dot)))
        elif kind == "if":
            out.append(execute(node[2] if truth(run_command(node[1], dot)) else node[3], dot))
        else:
            items = run_command(node[1], dot)
            if isinstance(items, dict):
                items = [items[k] for k in sorted(items)]
            elif items is not None and not isinstance(items, list):
                raise TemplateError("template: :1: range can't iterate over value")
            for item in items or []:
                out.append(execute(node[2], item))
            if not items:
                out.append(execute(node[3], dot))
    return "".join(out)


def render(template, dot):
    """The template run on ``dot``; a template error ends the call as docker's does."""
    try:
        return execute(parse(template), dot)
    except TemplateError as error:
        print()
        sys.stderr.write(f"{error}\n")
        sys.exit(1)


def ps_fields(row):
    labels = row["labels"]
    return {"Names": row["name"], "ID": row["id"][:12],
            "Status": STATUS.get(row["state"], row["state"]), "State": row["state"],
            "Image": "monitoring-service",
            "Labels": ",".join(f"{k}={v}" for k, v in sorted(labels.items())),
            "Label": lambda key="": labels.get(key, "")}


def inspected(row):
    state = row["state"]
    return {"Id": row["id"], "Name": "/" + row["name"],
            "State": {"Status": state, "Running": state in UP, "Paused": state == "paused",
                      "Restarting": state == "restarting"},
            "Config": {"Labels": dict(row["labels"]), "Env": list(row["env"]),
                       "Image": "monitoring-service"}}


def down():
    sys.stderr.write("Cannot connect to the Docker daemon at unix:///var/run/docker.sock. "
                     "Is the docker daemon running?\n")
    sys.exit(1)


def lookup(rows, ref):
    """The row a name or ID (a unique prefix) designates, else None."""
    for row in rows:
        if row["id"] == ref:
            return row
    key = ref[1:] if ref.startswith("/") else ref
    for row in rows:
        if row["name"] == key:
            return row
    if re.fullmatch(r"[0-9a-f]+", ref):
        found = [row for row in rows if row["id"].startswith(ref)]
        if len(found) == 1:
            return found[0]
    return None


def ps(rest):
    show_all = quiet = no_trunc = False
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
            no_trunc = True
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
        if not sep or key not in ("name", "status", "label", "id"):
            sys.stderr.write(f"Error response from daemon: invalid filter '{item}'\n")
            sys.exit(1)
        if key == "status" and value not in STATES:
            sys.stderr.write(f"Error response from daemon: invalid filter '{item}': invalid "
                             f"value for state ({value}): must be one of {', '.join(STATES)}\n")
            sys.exit(1)
        by_key.setdefault(key, []).append(value)
    if "status" in by_key:
        show_all = True

    def has_label(row, wanted):
        key, sep, value = wanted.partition("=")
        if key not in row["labels"]:
            return False
        return not sep or row["labels"][key] == value

    rows = []
    for row in table():
        name = row["name"]
        if not show_all and row["state"] not in UP:
            continue
        if "name" in by_key and not any(re.search(p, name) or re.search(p, "/" + name)
                                        for p in by_key["name"]):
            continue
        if "status" in by_key and row["state"] not in by_key["status"]:
            continue
        if "label" in by_key and not all(has_label(row, w) for w in by_key["label"]):
            continue
        if "id" in by_key and not any(row["id"].startswith(p) for p in by_key["id"]):
            continue
        rows.append(row)
    if quiet:
        out = [row["id"] if no_trunc else row["id"][:12] for row in rows]
    elif template is not None:
        table_form = template.startswith("table")
        body = template[len("table"):].strip() if table_form else template
        out = [render(body, ps_fields(row)) for row in rows]
    else:
        out = ["CONTAINER ID   IMAGE                COMMAND                  CREATED         STATUS"
               "                     PORTS     NAMES"]
        out += [f"{row['id'][:12]}   monitoring-service   \"/opt/monitoring/...\"   5 minutes ago"
                f"   {STATUS.get(row['state'], row['state']):<26} {'':9} {row['name']}"
                for row in rows]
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
    rows = table()
    status = 0
    found = []
    for name in names:
        row = lookup(rows, name)
        if row is None:
            status = 1
            sys.stderr.write(f"Error response from daemon: No such container: {name}\n"
                             if container_cmd else f"error: no such object: {name}\n")
            continue
        found.append(row)
    if template is not None:
        lines = [render(template, inspected(row)) for row in found]
        for line in lines:
            print(line)
        if not found:
            print()
    else:
        print(json.dumps([inspected(row) for row in found], indent=4))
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
    status = 0
    for name in names:
        row = lookup(rows, name)
        if row is None:
            sys.stderr.write(f"Error response from daemon: No such container: {name}\n")
            status = 1
            continue
        if command == "rm":
            rows = [other for other in rows if other is not row]
        elif row["state"] in UP:
            row["state"] = "exited"
    save(rows)
    return status


def replace_at():
    """Each ``config["replace_at"]`` entry [pattern, n, lines]: before the n-th call
    (from 1) whose arguments, joined by spaces, the pattern is searched in acts,
    the table file becomes ``lines``."""
    joined = " ".join(args)
    for index, (pattern, nth, rows) in enumerate(config.get("replace_at") or []):
        if not re.search(pattern, joined):
            continue
        counter = config["containers"] + f".seen.{index}"
        seen = int(open(counter).read()) if os.path.exists(counter) else 0
        with open(counter, "w") as out:
            out.write(str(seen + 1))
        if seen + 1 == nth:
            with open(config["containers"], "w") as out:
                out.write("".join(line + "\n" for line in rows))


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
if command in config.get("fail_commands", []) or any(
        re.search(pattern, " ".join(args)) for pattern in config.get("fail_matching", [])):
    sys.stderr.write(f"Error response from daemon: {command} failed (stub)\n")
    sys.exit(1)
replace_at()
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
status = 0
if command in ("stop", "kill", "rm"):
    status = change(command, rest)
if config.get("other") == "fail":
    sys.stderr.write("docker stub: no such call here: " + " ".join(args) + "\n")
    sys.exit(1)
print("+ docker " + " ".join(args) + " [DRIVERS=" + os.environ.get("DRIVERS", "") + "]")
sys.exit(status)
'''


def write_docker_stub(bin_dir: Path, root: Path, **config) -> Path:
    """Write a ``docker`` stand-in into ``bin_dir``, its program and settings into ``root``.

    ``config`` keys: ``calls`` (the log, a path) or ``calls_env`` (the variable
    naming it); ``containers`` (the table file, :func:`table_line` lines,
    updated by stop/kill/rm) or ``containers_env`` (a variable of
    ``name:state`` words); ``daemon_env`` (a variable: the daemon answers when
    it is not empty; up when not given); ``other`` (``print`` or ``fail``);
    ``env_log`` (a file: ``<args>|<ADECWATTS_PORT>|<MCP39F_PORT>`` per call,
    ``unset`` for a variable not in its environment); ``env_record`` ([path,
    [names]]: one JSON line per call, ``{"args": [...], "env": {name: value or
    null}}``, null for a name not in its environment); ``snapshot``
    ([deploy_dir, at_up]: the deployment directory copied when ``up`` first
    runs); ``snapshot_at`` ([[verb, directory, copy], ...]: ``directory``
    copied when the first ``docker <verb>`` (``container <verb>`` included)
    runs, before it acts); ``fail_commands`` (verbs, e.g. ``["ps"]``,
    ``["stop"]``: logged, then exit 1 with a daemon error, changing nothing);
    ``fail_matching`` (regular expressions searched in the call's arguments
    joined by spaces: a call one matches fails so); ``replace_at`` ([[pattern,
    n, [table lines]], ...]: before the n-th call (from 1) whose arguments,
    joined by spaces, the regular expression ``pattern`` is searched in acts,
    the table file becomes those lines, e.g. a container removed and another
    made under its name). Returns the stub.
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
