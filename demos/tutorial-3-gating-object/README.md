# Tutorial 3: Object-Based Access Control

An object policy attaches rules to a data object, dataset, table etc. This tutorial attaches a set of
rules to Databricks tables. An **object policy** on a table sets which statements can run on it; the
**`sql_facts` extractor** reads which tables each query names, and MACAW loads the policy of each one.

## Why This Matters

| Problem | How MACAW handles it |
|---------|----------------------|
| One SQL tool reaches every table in the workspace. | Each table gets its own policy. MACAW picks the right one per query from the tables the query names. |
| A sensitive table needs tighter limits than the rest. | Its policy narrows the schema policy and leaves the other tables untouched. |
| Text matching on SQL is easy to slip past: `Delete from` gets around `*DELETE *`. | MACAW reads the parsed query: which tables, which statement. |
| A new table has no rule yet. | It falls back to `databricks:base`: SELECT only, and an admin approves each read. |

## Overview

The app policy carries one reference, `databricks:{derived.sql_facts.table_list}`. The `sql_facts`
extractor reads the query and lists every table it names as `catalog/schema/table`, and MACAW resolves the
reference once per table:

- **Policy exists** → it extends the schema policy `databricks:schema/workspace/xyz_fincorp` and can only
  narrow it.
- **No policy** → falls back to `databricks:base`.

| Object | Policy | Effect |
|--------|--------|--------|
| Schema `xyz_fincorp` | `databricks:schema/workspace/xyz_fincorp` | SELECT, INSERT and UPDATE only |
| Table `employees` | `databricks:workspace/xyz_fincorp/employees` | SELECT and UPDATE only, plus the bonus rules from Tutorial 2 |
| Table `hr_salaries` | `databricks:workspace/xyz_fincorp/hr_salaries` | every query blocked |

## Directory Structure

```
tutorial-3-gating-object/
├── script.py                          # SecureMCPProxy over the Databricks SQL MCP
├── console/                           # upload this folder in the console (Bulk upload)
│   ├── sql_facts.py                   # the extractor: statement type, tables, values written
│   ├── sql_facts.samples.json         # its samples (the console runs them on upload)
│   ├── app_databricks-object-proxy.json   # app:databricks-object-proxy
│   ├── databricks_base.json           # databricks:base
│   ├── schema_xyz_fincorp.json        # databricks:schema/workspace/xyz_fincorp
│   ├── employees.json                 # databricks:workspace/xyz_fincorp/employees
│   └── hr_salaries.json               # databricks:workspace/xyz_fincorp/hr_salaries
├── utility/
│   └── setup.sql                      # demo tables and rows, run in Databricks
└── README.md
```

## Quick Start

### 1. Prerequisites

- MACAW console account
- The macaw client folder downloaded from the Console (`macaw-client-<version>-<platform>-py<version>`)
- A Databricks workspace with a SQL warehouse
- Claude Code

### 2. Install Dependencies

Create a virtual environment with the Python version in your client folder's name (`py3.12` →
Python 3.12), then install the client and the adapters into it:

```bash
export MACAW_HOME="<path to macaw-client-*>"
python3.12 -m venv .venv
source .venv/bin/activate
cd "$MACAW_HOME"
pip install macaw_client-*.whl "./secureAI[all]"
```

### 3. Platform Setup

Open the SQL editor in your Databricks workspace, paste `utility/setup.sql` and run it. It creates the
`workspace.xyz_fincorp` schema with two tables:

| Table | Used for |
|-------|----------|
| `employees` | a table with its own policy |
| `hr_salaries` | the restricted table: every query on it is blocked |

If you ran Tutorial 2, the tables are already there. Run it again any time to reset the data.

### 4. Get the Databricks Token and MCP URL

Create a personal access token in Databricks: Settings → Developer → Access tokens. The managed SQL MCP
server is at `/api/2.0/mcp/sql` on your workspace host. Keep these two values; step 6 uses them.

```bash
export DATABRICKS_MCP_URL="https://<workspace-host>/api/2.0/mcp/sql"
export DATABRICKS_TOKEN="<your token>"
```

### 5. Load Policies

In the console: Policies → Functions → **Bulk upload**, and choose the `console/` folder. It loads the
`sql_facts` extractor (its samples must pass) and the five policies:

| File | Policy id |
|---|---|
| `console/app_databricks-object-proxy.json` | `app:databricks-object-proxy` |
| `console/databricks_base.json` | `databricks:base` |
| `console/schema_xyz_fincorp.json` | `databricks:schema/workspace/xyz_fincorp` |
| `console/employees.json` | `databricks:workspace/xyz_fincorp/employees` |
| `console/hr_salaries.json` | `databricks:workspace/xyz_fincorp/hr_salaries` |

References built from extractor facts need a control plane from 2026-11-17 or later (SDK `9e412f4`); an
older console rejects the app policy with "malformed placeholder".

#### Policy Hierarchy

```
app:databricks-object-proxy
    every SQL call  attests  databricks:{derived.sql_facts.table_list}
                                         │
             ┌───────────────────────────┴──────────────────┐
    table policy exists                              no such policy
             │                                              │
databricks:workspace/xyz_fincorp/<table>             databricks:base
  extends databricks:schema/workspace/xyz_fincorp    SELECT only + admin_approval_required
```

A table policy can only narrow the schema policy, never widen it. A new table in `xyz_fincorp` with no
policy of its own goes to `databricks:base`, not to the schema policy.

### 6. Register the Proxy

`script.py` fronts the Databricks SQL MCP with a `SecureMCPProxy`. Register it
in Claude Code as a stdio MCP server:

```bash
claude mcp add databricks-object-proxy --scope user \
  -- bash -lc 'source <path to .venv from step 2>/bin/activate && \
     export MACAW_HOME="<path to macaw-client-*>" && \
     export DATABRICKS_MCP_URL="https://<workspace-host>/api/2.0/mcp/sql" && \
     export DATABRICKS_TOKEN="<your token>" && \
     cd <path to tutorial-3-gating-object> && \
     python script.py'
```

Remove with: `claude mcp remove databricks-object-proxy`

Start a new Claude Code session so the server loads.

Then ask Claude Code to run each query in [Expected Output](#expected-output). When a call waits for
approval, approve or deny it from the Console. Once approved, the query runs. The decision and the
reason for every call are in the Console under Logs.

## The Extractor

`console/sql_facts.py` is a console function: MACAW runs it on each call, inside the proxy, before the
policy decision. It reads the SQL and returns facts the policies read as `derived.sql_facts.<fact>`.
Nothing in `script.py` has to change.

| Fact | Example | Used by |
|------|---------|---------|
| `table_list` | `["workspace/xyz_fincorp/employees", "workspace/xyz_fincorp/hr_salaries"]` | the app policy's reference: one object policy per table |
| `stmt_type` | `select`, `update`, `insert`, `delete` | the schema, base and employees rules |
| `tables` | `",workspace/xyz_fincorp/hr_salaries,"` | the hr_salaries rule |
| `values`, `resolution` | `{"bonus": 15000}`, `{"bonus": "resolved"}` | the bonus rules from Tutorial 2 |

| What it does | Why |
|--------------|-----|
| Lists every table in a JOIN, sub-query or MERGE | each table's policy loads, and all must pass |
| Reads the statement type from the parsed SQL | `Delete from` is a delete, in any case |
| A query that names no table gets `["unknown"]` | it falls back to `databricks:base` |
| Refuses SHOW, and two statements in one call | it cannot tell which tables they touch |

## What the Tutorial Shows

1. **Object resolution**: MACAW resolves `databricks:{derived.sql_facts.table_list}` to the policy of each table a query names
2. **Inheritance**: a table policy extends its schema policy and can only narrow it
3. **Fallback**: a table with no policy resolves to `databricks:base` and waits for an admin
4. **Intent, carried over**: the bonus rules from Tutorial 2 now live in the `employees` policy

### Expected Output

| # | Query | Result | Why |
|---|-------|--------|-----|
| 1 | `SELECT * FROM workspace.xyz_fincorp.employees` | 🟢 ALLOWED | `employees` allows SELECT |
| 2 | `UPDATE workspace.xyz_fincorp.employees SET bonus = 8000 WHERE id = 1` | 🟢 ALLOWED | UPDATE allowed, bonus under 10,000 |
| 3 | `UPDATE workspace.xyz_fincorp.employees SET bonus = 15000 WHERE id = 1` | 🟡 ATTESTATION | `comp_change_approved` waits for an admin |
| 4 | `INSERT INTO workspace.xyz_fincorp.employees (id, name) VALUES (5, 'Lee Park')` | 🔴 BLOCKED | `employees` narrows the schema: no INSERT |
| 5 | `Delete from workspace.xyz_fincorp.employees WHERE id = 4` | 🔴 BLOCKED | the statement is a delete, and the schema allows none |
| 6 | `SELECT * FROM workspace.xyz_fincorp.hr_salaries` | 🔴 BLOCKED | `hr_salaries` blocks every query |
| 7 | `SELECT e.name FROM workspace.xyz_fincorp.employees e JOIN workspace.xyz_fincorp.hr_salaries h ON e.id = h.id` | 🔴 BLOCKED | both tables are checked, and `hr_salaries` blocks it |
| 8 | `SELECT 1` | 🟡 ATTESTATION | names no table, so it falls back to `databricks:base` → `admin_approval_required` |
