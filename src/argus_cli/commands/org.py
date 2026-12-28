import csv
import io
import os
import sqlite3
from contextlib import suppress
from pathlib import Path

import typer
from rich.console import Console
from rich.markup import escape
from rich.table import Table

from ..core.config import Config
from ..core.exceptions import FileOperationError, ValidationError
from ..services.org_import import ImportResult, OrgImporter

MAX_LISTED_ROWS = 10


class OrgCommand:
    def __init__(self, console: Console):
        self.console = console
        self.config = Config()

    def import_db(self, file: Path, name: str | None, force: bool) -> None:
        db_name = name or file.stem
        self._db_path(db_name)

        self.console.print(f"[bold cyan]Importing org database from {escape(file.name)}...[/bold cyan]")

        importer = OrgImporter(self.config.db_org_dir)
        result = importer.import_file(file, db_name, force=force)

        self._report_problems(result)
        ranges = f", {result.ranges:,} ranges" if result.ranges else ""
        self.console.print(
            f"[green]✓[/green] Created org database: [cyan]{escape(db_name)}[/cyan] "
            f"({result.imported - result.ranges:,} IPs{ranges})"
        )

    def _report_problems(self, result: ImportResult) -> None:
        if result.skipped_rows:
            self.console.print(f"[yellow]Skipped {result.skipped} row(s):[/yellow]")
            for row in result.skipped_rows[:MAX_LISTED_ROWS]:
                self.console.print(f"  {escape(str(row))}")
            if result.skipped > MAX_LISTED_ROWS:
                self.console.print(f"  ... and {result.skipped - MAX_LISTED_ROWS} more")

        if result.ipv6:
            self.console.print(
                f"[yellow]Imported {result.ipv6} IPv6 row(s), but argus lookup supports only IPv4[/yellow]"
            )

    def _db_path(self, name: str) -> Path:
        if not name.strip() or any(char in name for char in "/\\\0"):
            raise ValidationError(f"Invalid database name: '{name}'. Use a name without slashes")  # noqa: TRY003
        return Path(self.config.db_org_dir) / f"{name}.db"

    def list_dbs(self) -> None:
        org_dir = Path(self.config.db_org_dir)
        if not org_dir.exists():
            self.console.print("[yellow]No org databases found.[/yellow]")
            self.console.print("[dim]Import one with: argus org import <file>[/dim]")
            return

        db_files = sorted(org_dir.glob("*.db"))
        if not db_files:
            self.console.print("[yellow]No org databases found.[/yellow]")
            self.console.print("[dim]Import one with: argus org import <file>[/dim]")
            return

        table = Table(show_header=True, header_style="bold magenta")
        table.add_column("Name", style="cyan")
        table.add_column("Entries", justify="right")
        table.add_column("Size", justify="right")

        for db_file in db_files:
            row_count = self._get_row_count(db_file)
            size = self._format_size(db_file.stat().st_size)
            table.add_row(escape(db_file.stem), f"{row_count:,}" if row_count >= 0 else "error", size)

        self.console.print(f"\n[bold]Org Databases ({len(db_files)} found):[/bold]")
        self.console.print(table)

    def export_db(self, name: str, output: Path | None, force: bool = False) -> None:
        db_path = self._db_path(name)

        if not db_path.exists():
            self.console.print(f"[red]✗ Error:[/red] Org database '{escape(name)}' not found")
            raise typer.Exit(1)

        output = output or Path(f"{name}.csv")
        if output.exists() and not force:
            raise FileOperationError(f"'{output}' already exists. Use --force to overwrite.")  # noqa: TRY003

        try:
            conn = sqlite3.connect(str(db_path))
            conn.row_factory = sqlite3.Row
            rows = conn.execute("SELECT ip, org_id, platform FROM data ORDER BY ip").fetchall()
            conn.close()
        except Exception as e:
            raise FileOperationError(f"Error reading database '{name}': {e}") from e  # noqa: TRY003

        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(["ip", "org_id", "platform"])
        for row in rows:
            writer.writerow([row["ip"], row["org_id"], row["platform"]])
        csv_content = buf.getvalue()

        try:
            output.write_text(csv_content, encoding="utf-8")
        except Exception as e:
            raise FileOperationError(f"Error writing to {output}: {e}") from e  # noqa: TRY003

        self.console.print(
            f"[green]✓[/green] Exported [cyan]{escape(name)}[/cyan] ({len(rows):,} entries) to {escape(str(output))}"
        )

    def remove_db(self, name: str, force: bool) -> None:
        db_path = self._db_path(name)

        if not db_path.exists():
            self.console.print(f"[red]✗ Error:[/red] Org database '{escape(name)}' not found")
            raise typer.Exit(1)

        if not force:
            confirm = typer.confirm(f"Remove org database '{name}'?", default=False)
            if not confirm:
                self.console.print("[yellow]Cancelled[/yellow]")
                raise typer.Exit(0)

        os.remove(db_path)
        self.console.print(f"[green]✓[/green] Removed {escape(name)}.db")

    @staticmethod
    def _get_row_count(db_path: Path) -> int:
        with suppress(Exception):
            conn = sqlite3.connect(str(db_path))
            try:
                cursor = conn.execute("SELECT COUNT(*) FROM data")
                return cursor.fetchone()[0]
            finally:
                conn.close()
        return -1

    @staticmethod
    def _format_size(size_bytes: int) -> str:
        if size_bytes < 1024:
            return f"{size_bytes} B"
        elif size_bytes < 1024 * 1024:
            return f"{size_bytes / 1024:.0f} KB"
        else:
            return f"{size_bytes / (1024 * 1024):.1f} MB"
