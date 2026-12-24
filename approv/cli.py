"""The ``approv`` command."""

from __future__ import annotations

import json
import math
import os
import secrets
import signal
import subprocess
import sys
import tempfile
import time
import urllib.request
import zipfile
from pathlib import Path

import click

from approv import oidc, settings

UI = Path(__file__).resolve().parent / "ui" / "Home.py"


@click.group()
def cli():
    """ApproV: workflow approvals."""


def _data_option(command):
    return click.option(
        "--data", type=click.Path(file_okay=False), help="Data folder (default ./approv-data)."
    )(command)


def _use(data: str | None) -> None:
    if data:
        os.environ["APPROV_DATA"] = data


@cli.command()
@click.option("--host", default="127.0.0.1", show_default=True, help="Address the web page listens on.")
@click.option("--port", default=8501, show_default=True, help="Port of the web page.")
@click.option("--api-host", default="127.0.0.1", show_default=True, help="Address the API listens on.")
@click.option("--api-port", default=8000, show_default=True, help="Port of the API.")
@_data_option
def start(host, port, api_host, api_port, data):
    """Run the API and the web page until stopped."""
    _use(data)
    api_url = local_url(api_host, api_port)
    shown = "localhost" if host in ("127.0.0.1", "0.0.0.0") else host
    public_url = (os.environ.get("APPROV_URL") or f"http://{shown}:{port}").rstrip("/")
    os.environ["APPROV_URL"] = public_url  # for links in e-mails
    # One API process: it is the only writer of the data.
    api = [sys.executable, "-m", "uvicorn", "approv.api.main:app", "--host", api_host, "--port", str(api_port)]
    ui = [
        sys.executable, "-m", "streamlit", "run", str(UI),
        "--server.address", host, "--server.port", str(port),
        "--server.headless", "true", "--browser.gatherUsageStats", "false",
        "--server.maxUploadSize", str(max(1, math.ceil(float(os.environ.get("APPROV_MAX_UPLOAD_MB", "10"))))),
    ]
    if oidc.enabled():
        ui += ["--secrets.files", str(_write_sso_secrets(public_url))]
    elif oidc.client_id() or os.environ.get("APPROV_ENTRA_TENANT_ID"):
        raise click.ClickException(
            "Single sign-on needs APPROV_OIDC_CLIENT_ID and either APPROV_ENTRA_TENANT_ID (your tenant's id) "
            "or APPROV_OIDC_METADATA_URL"
        )

    def stop(*_):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)
    processes = [subprocess.Popen(api)]
    code = 0
    try:
        _wait_for(f"{api_url}/health", processes[0])
        processes.append(subprocess.Popen(ui, env={**os.environ, "APPROV_API_URL": api_url}))
        click.echo(f"\nApproV is running at {public_url}  (Ctrl+C to stop)\n")
        while all(p.poll() is None for p in processes):
            time.sleep(0.5)
        code = 1
        click.echo("A part of ApproV stopped; stopping the rest.", err=True)
    except KeyboardInterrupt:
        pass
    finally:
        # The page first, so nothing calls the API while it saves and closes.
        for process in reversed(processes):
            _stop(process)
    sys.exit(code)


def _write_sso_secrets(public_url: str) -> Path:
    """Streamlit reads its sign-in settings from a file; write one only we can read."""
    secret = os.environ.get("APPROV_OIDC_CLIENT_SECRET")
    if not secret:
        raise click.ClickException("Single sign-on needs APPROV_OIDC_CLIENT_SECRET")
    folder = settings.data_dir()
    folder.mkdir(parents=True, exist_ok=True)
    cookie_path = folder / "cookie.key"
    if not cookie_path.exists():
        _write_private(cookie_path, secrets.token_hex(32))
    values = {
        "redirect_uri": f"{public_url}/oauth2callback",
        "cookie_secret": cookie_path.read_text().strip(),
        "client_id": oidc.client_id(),
        "client_secret": secret,
        "server_metadata_url": oidc.metadata_url(),
        "expose_tokens": "id",
    }
    path = folder / "streamlit-secrets.toml"
    # A JSON string is also a valid TOML string.
    _write_private(path, "[auth]\n" + "".join(f"{k} = {json.dumps(v)}\n" for k, v in values.items()))
    return path.resolve()


def _write_private(path: Path, text: str) -> None:
    temp = path.with_name(path.name + ".tmp")
    temp.unlink(missing_ok=True)
    with os.fdopen(os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
        f.write(text)
    os.replace(temp, path)


def local_url(host: str, port: int) -> str:
    """Where this machine reaches a server listening on ``host``."""
    host = {"0.0.0.0": "127.0.0.1", "::": "::1"}.get(host, host)
    return f"http://[{host}]:{port}" if ":" in host else f"http://{host}:{port}"


def _wait_for(url: str, process: subprocess.Popen, seconds: float = 120) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise click.ClickException("The API did not start; see the messages above")
        try:
            with urllib.request.urlopen(url, timeout=2):
                return
        except OSError:
            time.sleep(0.3)
    raise click.ClickException("The API did not answer in time")


def _stop(process: subprocess.Popen) -> None:
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=30)
        except subprocess.TimeoutExpired:
            process.kill()


def _fail_cleanly(action):
    from flashduck import FlashDuckError

    try:
        return action()
    except (FlashDuckError, ValueError, OSError) as e:
        raise click.ClickException(str(e))


@cli.command("import-sqlite")
@click.argument("database", type=click.Path(exists=True, dir_okay=False))
@_data_option
def import_sqlite(database, data):
    """Copy an approv.db from an earlier version into a new data folder. Stop ApproV first."""
    _use(data)

    def run():
        from approv.db import db_manager
        from approv.migrate import import_sqlite, read_sqlite

        read_sqlite(database)  # refuse a bad file before creating anything
        db_manager.open()
        try:
            return import_sqlite(db_manager, database)
        finally:
            db_manager.close()

    for table, count in _fail_cleanly(run).items():
        click.echo(f"{count:>6}  {table}")


@cli.command()
@click.argument("destination")
@_data_option
def backup(destination, data):
    """Copy the data to DESTINATION (folder or s3://). Stop ApproV first."""
    _use(data)

    def run():
        from approv.db import db_manager

        if not (settings.data_dir() / "catalog.sqlite").exists():
            raise ValueError(f"No ApproV data in {settings.data_dir()}")
        db_manager.open()
        try:
            return db_manager.backup(destination)
        finally:
            db_manager.close()

    click.echo(f"Backup {_fail_cleanly(run)} written to {destination}")


@cli.command()
@click.argument("source")
@click.option("--copy", type=int, help="An older copy number.")
@click.option("--remote", help="Where to copy the restored data from now on [default: APPROV_REMOTE].")
@_data_option
def restore(source, copy, remote, data):
    """Rebuild an empty data folder from SOURCE: a backup folder, .zip or s3:// URL."""
    _use(data)

    def run():
        from flashduck import Store
        from flashduck.remote import open_remote

        from approv import files

        endpoint = os.environ.get("APPROV_S3_ENDPOINT") or None
        target = remote or os.environ.get("APPROV_REMOTE") or None

        def rebuild(origin):
            path = Store.restore(
                settings.data_dir(), origin, copy=copy, remote=target, endpoint_url=endpoint
            )
            files.copy_in(path, open_remote(origin, endpoint))
            if target is not None:
                files.copy_out(path, open_remote(target, endpoint))
            if target is None:
                # FlashDuck would otherwise keep writing to the backup it came from.
                (path / "flashduck.json").write_text(json.dumps({"remote": None, "endpoint_url": endpoint}))
            damaged = files.missing(path)
            if damaged:
                raise OSError(
                    f"The data is restored into {path}, but these attached files are missing or "
                    f"damaged in the backup: {', '.join(damaged)}"
                )
            return path

        if not source.lower().endswith(".zip"):
            return rebuild(source)
        with tempfile.TemporaryDirectory() as tmp:
            with zipfile.ZipFile(source) as archive:
                archive.extractall(tmp)
            return rebuild(tmp)

    click.echo(f"Restored into {_fail_cleanly(run)}")
    if not (remote or os.environ.get("APPROV_REMOTE")):
        click.echo("Data is now only on this server. Set APPROV_REMOTE to copy it elsewhere.")


@cli.command("verify-audit")
@_data_option
def verify_audit(data):
    """Check that no audit entry was changed or removed. Works while ApproV is running."""
    _use(data)

    def run():
        from flashduck import Store

        from approv import audit
        from approv.db import _plain

        with Store.open(settings.data_dir(), read_only=True) as store:
            return audit.check(lambda sql: _plain(store.query(sql)))

    result = _fail_cleanly(run)
    if not result["ok"]:
        raise click.ClickException(f"The audit trail was altered (first bad entry: {result['first_bad'] or 'end'})")
    click.echo(f"{result['entries']} entries unchanged. Latest hash: {result['head'] or '-'}")


@cli.command()
@click.argument("workflow_file", type=click.Path(exists=True, dir_okay=False))
@click.option("--form", "form_file", type=click.Path(exists=True, dir_okay=False), required=True,
              help="The form that goes with it; its actions decide the new routes.")
def convert(workflow_file, form_file):
    """Print a 1.x workflow definition in the current format."""
    import yaml

    from approv import definition

    config = _fail_cleanly(
        lambda: definition.load(
            Path(workflow_file).read_text(encoding="utf-8"), Path(form_file).read_text(encoding="utf-8")
        )
    )
    click.echo(yaml.safe_dump(config, sort_keys=False, allow_unicode=True), nl=False)


@cli.command()
@click.argument("query")
@_data_option
def sql(query, data):
    """Run one SELECT against the data. Works while ApproV is running."""
    _use(data)

    def run():
        from flashduck import Store

        with Store.open(settings.data_dir(), read_only=True) as store:
            return store.query_df(query)

    frame = _fail_cleanly(run)
    click.echo(frame.to_string(index=False) if len(frame) else "No rows")


if __name__ == "__main__":
    cli()
