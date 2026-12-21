"""Fast Alembic head inspection and DB currency check without loading SQLAlchemy."""
import ast
import asyncio
import os
from pathlib import Path
import sys


def migration_heads(versions_dir: Path | None = None) -> list[str]:
    directory = versions_dir or (Path(__file__).resolve().parent / "migrations" / "versions")
    revisions: set[str] = set()
    downs: set[str] = set()
    for path in sorted(directory.glob("*.py")):
        values: dict[str, object] = {}
        for node in ast.parse(path.read_text(encoding="utf-8")).body:
            if isinstance(node, ast.Assign) and len(node.targets) == 1:
                target = node.targets[0]
            elif isinstance(node, ast.AnnAssign) and node.value is not None:
                target = node.target
            else:
                continue
            if isinstance(target, ast.Name) and target.id in {"revision", "down_revision"}:
                values[target.id] = ast.literal_eval(node.value)
        revision = values.get("revision")
        if isinstance(revision, str) and revision:
            revisions.add(revision)
            down = values.get("down_revision")
            if isinstance(down, (tuple, list)):
                downs.update(item for item in down if isinstance(item, str) and item)
            elif isinstance(down, str) and down:
                downs.add(down)
    return sorted(revisions - downs)


async def at_head(heads_file: Path = Path("/app/backend/.alembic-heads")) -> bool:
    import asyncpg

    expected = {line.strip() for line in heads_file.read_text(encoding="utf-8").splitlines() if line.strip()}
    if not expected:
        return False
    url = os.getenv("DATABASE_URL")
    if url:
        dsn = url.replace("postgresql+asyncpg://", "postgresql://", 1)
        conn = await asyncpg.connect(dsn=dsn, timeout=2)
    else:
        conn = await asyncpg.connect(
            host=os.getenv("POSTGRES_HOST", "database"),
            port=int(os.getenv("POSTGRES_PORT", "5432")),
            user=os.environ["POSTGRES_USER"],
            password=os.environ["POSTGRES_PASSWORD"],
            database=os.environ["POSTGRES_DB"],
            timeout=2,
        )
    try:
        rows = await conn.fetch("SELECT version_num FROM alembic_version")
        actual = {row["version_num"] for row in rows}
        return bool(actual) and actual == expected
    finally:
        await conn.close()


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if args == ["--print-heads"]:
        print(",".join(migration_heads()))
        return 0
    if len(args) == 2 and args[0] == "--write-heads":
        heads = migration_heads()
        Path(args[1]).write_text("\n".join(heads) + ("\n" if heads else ""), encoding="utf-8")
        return 0
    try:
        return 0 if asyncio.run(at_head()) else 1
    except Exception:
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
