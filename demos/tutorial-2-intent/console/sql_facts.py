"""
sql_facts - extractor (v2). Reads one SQL statement (params.query) with a tokenizer and a small
depth-aware parser, and returns the same facts the walkaround's sqlglot code computes
(read_tables + extract_assignments in databricks_verifier.py). It decides nothing; the policy does.

Facts, read as derived.sql_facts.<key>:
  stmt_type    select | insert | update | delete | merge | create | drop | truncate | other
  tables       every table the statement names, ",catalog/schema/table," lower case, sorted;
               ",unknown," when it names none (so it falls to the base rules)
  table_list   the same tables as a list, ["catalog/schema/table", ...], or ["unknown"]. The app policy
               names one object policy per item: databricks:{derived.sql_facts.table_list}
  table_count  number of tables (0 for unknown)
  resolution   {column: "resolved" | "unresolved"} for every column the statement writes
  values       {column: integer} for the columns written with an integer literal (largest wins)

Refuses (raises, so the call is denied) where the sqlglot code refuses: an empty query, more than
one statement, a statement it cannot read (SHOW, EXPLAIN, ...), UPDATE SET *, and an INSERT whose
columns are not listed. A call without a query (poll_sql_result) gets empty facts.
"""

TOKEN = re.compile(
    r"(?P<ws>\s+)"
    r"|(?P<lc>--[^\n]*)"
    r"|(?P<bc>/\*.*?\*/)"
    r"|(?P<st>'(?:[^'\\]|\\.|'')*'|\"(?:[^\"\\]|\\.)*\")"
    r"|(?P<qi>`(?:[^`]|``)*`)"
    r"|(?P<nu>\d+(?:\.\d*)?(?:[eE][+-]?\d+)?|\.\d+(?:[eE][+-]?\d+)?)"
    r"|(?P<wo>[A-Za-z_][A-Za-z0-9_$]*)"
    r"|(?P<op><>|!=|<=|>=|\|\||::|=>|[(),.;=+\-*/<>%&|^~:\[\]{}?!@#])"
    r"|(?P<xx>.)",
    re.S,
)
KINDS = ("ws", "wo", "op", "nu", "st", "qi", "lc", "bc", "xx")   # checked most-frequent first
UNREADABLE = ("show", "explain", "list", "refresh", "msck", "cache", "uncache", "fsck", "execute", "reset",
              "add", "restore", "vacuum", "optimize", "analyze", "repair", "sync", "apply", "convert", "clone")
ROOT_WORDS = ("select", "insert", "update", "delete", "merge", "create", "drop", "truncate")
TABLE_AFTER = ("from", "join", "update", "into", "using", "table", "describe", "desc", "view", "on", "catalog",
               "schema", "database", "namespace", "use", "to")
STARTS = ("select", "from", "with", "insert", "update", "delete", "merge", "create", "drop", "truncate", "alter",
          "describe", "desc", "use", "set", "grant", "revoke", "values", "copy", "replace", "comment", "table")
CLAUSE_WORDS = ("select", "from", "where", "group", "order", "having", "limit", "join", "inner", "left", "right",
                "full", "outer", "cross", "semi", "anti", "natural", "on", "using", "union", "intersect", "except",
                "minus", "window", "qualify", "lateral", "as", "with", "when", "then", "else", "end", "set", "values",
                "into", "table", "update", "delete", "insert", "merge", "matched", "not", "by", "and", "or", "sort",
                "cluster", "distribute", "pivot", "unpivot", "tablesample", "offset", "fetch", "returning", "partition",
                "options", "location", "comment", "tblproperties", "if", "exists", "only", "overwrite", "view")
SKIP_BEFORE_NAME = ("if", "not", "exists", "only", "extended", "formatted", "temporary", "temp", "global", "external",
                    "or", "replace", "materialized", "streaming", "live", "table", "lateral")
INTEGER = re.compile(r"\d+")


def tokenize(sql):
    toks = []
    for m in TOKEN.finditer(sql):
        d = m.groupdict()
        kind = "xx"
        for k in KINDS:
            if d[k] is not None:
                kind = k
                break
        text = d[kind]
        if kind in ("ws", "lc", "bc"):
            continue
        if kind == "xx" or (kind == "op" and text == "/" and sql[m.end():m.end() + 1] == "*"):
            raise ValueError("Unparseable SQL, denied (fail-closed): an unclosed string, identifier or comment")
        if kind == "wo":
            toks.append(("w", text.lower()))
        elif kind == "qi":
            toks.append(("q", text[1:-1].replace("``", "`").lower()))
        else:
            toks.append((kind, text))
    return toks


def split_statements(toks):
    stmts, cur, depth = [], [], 0
    for t in toks:
        if t == ("op", "("):
            depth += 1
        elif t == ("op", ")"):
            depth -= 1
        if t == ("op", ";") and depth <= 0:
            if cur:
                stmts.append(cur)
            cur = []
        else:
            cur.append(t)
    if cur:
        stmts.append(cur)
    return stmts


def is_name(t):
    return t[0] == "q" or (t[0] == "w" and t[1] not in CLAUSE_WORDS)


def read_name(toks, i):
    """A dotted name starting at i: returns (parts, next index), or ([], i) when there is none."""
    if i >= len(toks) or toks[i][0] not in ("w", "q"):
        return [], i
    parts, j = [toks[i][1]], i + 1
    while j + 1 < len(toks) and toks[j] == ("op", ".") and toks[j + 1][0] in ("w", "q"):
        parts.append(toks[j + 1][1])
        j += 2
    return parts, j


def depths(toks):
    out, d = [], 0
    for t in toks:
        if t == ("op", ")"):
            d -= 1
        out.append(d)
        if t == ("op", "("):
            d += 1
    return out


def close_paren(toks, i):
    """Index of the ")" matching the "(" at i."""
    d = 0
    for j in range(i, len(toks)):
        if toks[j] == ("op", "("):
            d += 1
        elif toks[j] == ("op", ")"):
            d -= 1
            if d == 0:
                return j
    return len(toks) - 1


def cte_names(toks):
    names, n = set(), len(toks)
    for i in range(n):
        if toks[i] == ("w", "with"):
            j = i + 1
            if j < n and toks[j] == ("w", "recursive"):
                j += 1
            while j < n and toks[j][0] in ("w", "q"):
                name = toks[j][1]
                k = j + 1
                if k < n and toks[k] == ("op", "("):
                    k = close_paren(toks, k) + 1
                if not (k < n and toks[k] == ("w", "as")):
                    break
                k += 1
                if k < n and toks[k] == ("w", "not"):
                    k += 1
                if k < n and toks[k] == ("w", "materialized"):
                    k += 1
                if not (k < n and toks[k] == ("op", "(")):
                    break
                names.add(name)
                k = close_paren(toks, k) + 1
                if k < n and toks[k] == ("op", ","):
                    j = k + 1
                    continue
                break
    return names


def statement_type(toks, dep):
    top = [t for t, d in zip(toks, dep) if d == 0]
    setop = ("w", "intersect") in top or ("w", "except") in top or ("w", "minus") in top
    first = toks[0]
    if first == ("op", "("):
        return "select" if ("w", "union") in top and not setop else "other"
    word = first[1] if first[0] == "w" else ""
    if word in UNREADABLE or word not in STARTS:
        raise ValueError("Denied: the verifier cannot read which tables this statement uses")
    if word == "with":
        word = "select"
        for t in top[1:]:
            if t[0] == "w" and t[1] in ("insert", "update", "delete", "merge"):
                word = t[1]
                break
    if word in ("select", "from"):
        return "other" if setop else "select"
    if word in ROOT_WORDS:
        return word
    return "other"


def tables(toks):
    ctes = cte_names(toks)
    found, n, i = [], len(toks), 0
    while i < n:
        t = toks[i]
        if t[0] == "w" and t[1] in TABLE_AFTER:
            kw = t[1]
            j = i + 1
            if kw == "on" and not (j < n and toks[j] == ("w", "table")):       # GRANT ... ON TABLE x, not JOIN ... ON
                i += 1
                continue
            if kw == "using" and toks[0] != ("w", "merge"):                    # MERGE INTO t USING s; not USING DELTA
                i += 1
                continue
            if kw == "to" and not (i > 0 and toks[i - 1] == ("w", "rename")):   # ALTER TABLE a RENAME TO b
                i += 1
                continue
            if kw in ("catalog", "schema", "database", "namespace") and not (i > 0 and toks[i - 1] == ("w", "use")):
                i += 1
                continue
            if kw == "use" and j < n and toks[j][0] == "w" and toks[j][1] in ("catalog", "schema", "database", "namespace"):
                i += 1                                                       # USE CATALOG x: read at "catalog"
                continue
            if kw == "view" and i > 0 and toks[i - 1] == ("w", "lateral"):
                i += 1
                continue
            while j < n and toks[j][0] == "w" and toks[j][1] in SKIP_BEFORE_NAME:
                j += 1
            while True:
                parts, k = read_name(toks, j)
                if not parts or (len(parts) == 1 and toks[j][0] == "w" and parts[0] in CLAUSE_WORDS):
                    break
                if k < n and toks[k] == ("op", "(") and kw in ("from", "join", "using"):   # a function: range(10)
                    break
                name = "/".join(parts)
                if not (len(parts) == 1 and parts[0] in ctes) and name not in found:
                    found.append(name)
                j = k
                if kw != "from":
                    break
                if j < n and toks[j] == ("w", "as"):                         # alias
                    j += 1
                if j < n and is_name(toks[j]):
                    j += 1
                if j < n and toks[j] == ("op", ",") and not (j + 1 < n and toks[j + 1] == ("w", "lateral")):
                    j += 1                                                    # FROM a, b
                    continue
                break
        i += 1
    return found


def split_commas(seq):
    parts, cur, d = [], [], 0
    for t in seq:
        if t == ("op", "("):
            d += 1
        elif t == ("op", ")"):
            d -= 1
        if t == ("op", ",") and d == 0:
            parts.append(cur)
            cur = []
        else:
            cur.append(t)
    if cur or parts:
        parts.append(cur)
    return parts


def literal_of(expr):
    if len(expr) == 1 and expr[0][0] == "nu" and INTEGER.fullmatch(expr[0][1]):
        return expr[0][1]
    return None


def record(out, col, literal):
    col = col.lower()
    new = ("resolved", int(literal)) if literal is not None else ("unresolved", None)
    if col in out:
        old = out[col]
        if old[0] == "unresolved" or new[0] == "unresolved":
            new = ("unresolved", None)
        else:
            new = ("resolved", max(old[1], new[1]))
    out[col] = new


def assignments(toks, dep):
    out, n, i = {}, len(toks), 0
    while i < n:
        t = toks[i]
        if t == ("w", "set") and any(toks[k] == ("w", "update") for k in range(max(0, i - 8), i)):
            if i + 1 < n and toks[i + 1] == ("op", "*"):
                raise ValueError("Denied: UPDATE SET * copies every column from the source, so the values cannot be read. Name the columns.")
            base, j = dep[i], i + 1
            while j < n and not (dep[j] < base or (dep[j] == base and toks[j][0] == "w" and (
                    toks[j][1] in ("where", "from", "when", "returning", "limit")
                    or (toks[j][1] == "order" and j + 1 < n and toks[j + 1] == ("w", "by"))))):
                j += 1
            for item in split_commas(toks[i + 1:j]):
                eq = [k for k in range(len(item)) if item[k] == ("op", "=")]
                if eq:
                    left = item[:eq[0]]
                    parts, end = read_name(left, 0)
                    if not parts or end != len(left):                       # the target must be one (dotted) column
                        raise ValueError("Unparseable SQL, denied (fail-closed): a SET target is not a single column")
                    record(out, parts[-1], literal_of(item[eq[0] + 1:]))
            i = j
            continue
        if t == ("w", "insert"):
            j = i + 1
            while j < n and toks[j][0] == "w" and toks[j][1] in ("into", "overwrite", "table"):
                j += 1
            parts, k = read_name(toks, j)
            if parts and not (len(parts) == 1 and toks[j][0] == "w" and parts[0] in ("values", "select", "with")):
                j = k
            if j + 1 < n and toks[j] == ("w", "partition") and toks[j + 1] == ("op", "("):
                j = close_paren(toks, j + 1) + 1
            if not (j < n and toks[j] == ("op", "(")) or (j + 1 < n and toks[j + 1][0] == "w" and toks[j + 1][1] in ("select", "with")):
                raise ValueError("Denied: INSERT without a column list, the verifier cannot tell which value goes into which column. List the columns.")
            end = close_paren(toks, j)
            cols = [x[1] for x in toks[j + 1:end] if x[0] in ("w", "q")]
            k, rows = end + 1, []
            if k < n and toks[k] == ("w", "values"):
                k += 1
                while k < n and toks[k] == ("op", "("):
                    close = close_paren(toks, k)
                    rows.append([literal_of(v) for v in split_commas(toks[k + 1:close])])
                    k = close + 1
                    if k < n and toks[k] == ("op", ","):
                        k += 1
                    else:
                        break
            else:
                rows = [[None] * len(cols)]
            for row in rows:
                for col, val in zip(cols, row):
                    record(out, col, val)
            i = k
            continue
        i += 1
    return out


def extract(value, **config):
    if value is None:            # a call without a query (poll_sql_result): nothing to read, nothing to name
        return {"stmt_type": "none", "tables": ",,", "table_list": [], "table_count": 0, "resolution": {}, "values": {}}
    sql = value if isinstance(value, str) else ""
    stmts = split_statements(tokenize(sql))
    if len(stmts) != 1:
        raise ValueError(f"Denied: send one statement per call, got {len(stmts)}")
    toks = stmts[0]
    dep = depths(toks)
    kind = statement_type(toks, dep)
    names = sorted(tables(toks))
    writes = assignments(toks, dep)
    return {
        "stmt_type": kind,
        "tables": "," + ",".join(names or ["unknown"]) + ",",
        "table_list": names or ["unknown"],
        "table_count": len(names),
        "resolution": {c: v[0] for c, v in writes.items()},
        "values": {c: v[1] for c, v in writes.items() if v[0] == "resolved"},
    }
