"""Thin wrapper around the `vx` CLI (virtax control) and psql over vx exec."""
import subprocess


def vx(*args):
    r = subprocess.run(["vx", *args], capture_output=True, text=True, timeout=300)
    if r.returncode != 0:
        raise RuntimeError(f"vx {args[0]} {args[1]} failed: {r.stderr.strip()}")
    return r.stdout


def sql(machine, query):
    return vx("machine", "exec", machine, "--", "psql", "-U", "postgres",
              "-v", "ON_ERROR_STOP=1", "-qXAtc", query).strip()


def fingerprint_sql(table):
    return (f"select count(*) || ':' || md5(coalesce(string_agg(t::text, ',' order by t::text), '')) "
            f"from {table} t")
