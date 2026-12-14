# Inspect migrations before an upgrade

`inspect_migrations(connection)` reads migration bookkeeping without creating a
ledger or applying SQL. It works with an existing read-only connection, including
an empty database. Applications can use it for diagnostics before deciding whether
to run an explicitly approved upgrade.

```python
from agentloom_runtime.db.migrate import inspect_migrations

report = inspect_migrations(connection, group="session")
for step in report.states:
    print(step.migration.filename, step.state)
print("Unrecognized records:", report.foreign_filenames)
```

States are `pending`, `applied`, `changed`, or `missing`. An unrecognized ledger
filename is reported separately; a similar numeric prefix does not establish
that two scripts do the same thing. Inspection does not adopt a script, rename a
record, assign a device, negotiate a checkpoint protocol, or certify the actual
table structure. Before recognizing a custom migration as equivalent, an operator
must verify the original script checksum, the live columns, indexes and
constraints, and the supported upgrade path. Unexpected or partially applied
structures need review before any mutation.

`select_through(migrations, through)` resolves an exact filename or a unique
prefix. `apply_migrations(..., through=...)` uses the same resolver before creating
a ledger or running DDL. An ambiguous prefix is rejected with the matching names;
use a full filename to choose the intended boundary. Existing unique prefixes
continue to work. No existing migration scripts or checksums are changed.

Package version, service support, client support, enabled policy and database
readiness are distinct facts. A successful bookkeeping inspection or matching
package version alone is not evidence that a feature is available. A client
requiring a guarded write must stop if the service cannot establish support;
it must not silently retry through an older unguarded path.
