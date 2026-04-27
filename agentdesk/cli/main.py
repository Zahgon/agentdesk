import os
import shutil
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as pkgversion
from typing import Optional

import typer
from namesgenerator import get_random_name
from tabulate import tabulate

from agentdesk.config import AGENTSEA_HOME
from agentdesk.key import SSHKeyPair
from agentdesk.server.models import V1ProviderData
from agentdesk.util import convert_unix_to_datetime
from agentdesk.runtime import DesktopInstance
from agentdesk.runtime.load import load_provider

app = typer.Typer(no_args_is_help=True)

# Global option to enable dev-specific commands
dev_mode: bool = typer.Option(False, "--dev", help="Enable developer-specific commands")


try:
    __version__ = pkgversion("agentdesk")
except PackageNotFoundError:
    # Fallback version or error handling
    __version__ = "unknown"


@app.command(help="Show the version of the CLI")
def version():
    """Show the CLI version."""
    pass


@app.callback()
def main(dev: bool = dev_mode):
    pass


@app.command(help="Create a desktop.")
def create(
    name: Optional[str] = typer.Option(
        None, help="The name of the desktop to create. Defaults to a generated name."
    ),
    provider: str = typer.Option(
        "docker",
        help="The provider type for the desktop. Options are 'docker', 'kube', 'ec2', 'gce', and 'qemu'",
    ),
    image: Optional[str] = typer.Option(
        None, help="The image to use for the desktop. Defaults to Ubuntu Jammy."
    ),
    memory: int = typer.Option(4, help="The amount of memory (in GB) for the desktop."),
    cpu: int = typer.Option(2, help="The number of CPU cores for the desktop."),
    disk: str = typer.Option(
        "30gb",
        help="The disk size for the desktop. Format as '<size>gb'.",
    ),
    reserve_ip: bool = typer.Option(
        False,
        help="Whether to reserve an IP address for the desktop.",
    ),
    enable_basic_auth: bool = typer.Option(
        False,
        help="Whether to enable basic authentication for the desktop.",
    ),
):
    if not name:
        name = get_random_name(sep="-")

    data = V1ProviderData(type=provider)
    _provider = load_provider(data)

    print(f"Creating desktop '{name}' using '{provider}' provider")
    try:
        _provider.create(
            name=name,
            image=image,
            memory=memory,
            cpu=cpu,
            disk=disk,
            reserve_ip=reserve_ip,
            enable_basic_auth=enable_basic_auth,
        )
    except KeyboardInterrupt:
        print("Keyboard interrupt received, exiting...")
        return


@app.command(help="Get or list desktops.")
def get(
    name: Optional[str] = typer.Option(
        None,
        help="The name of the desktop to retrieve. If not provided, all desktops will be listed.",
    ),
    provider: Optional[str] = typer.Option(
        None, help="The provider type for the desktop."
    ),
):
    if name:
        desktop = DesktopInstance.get(name)
        if not desktop:
            raise ValueError("desktop not found")
        if not desktop.provider:
            raise ValueError("no desktop provider")
        if provider and desktop.provider.type != provider:
            print(f"Desktop '{name}' not found")
            return

        _provider = load_provider(desktop.provider)
        if not desktop.reserved_ip:
            _provider.refresh(log=False)
            desktop = DesktopInstance.get(name)
            if not desktop:
                print(f"Desktop '{name}' not found")
                return

        if desktop:
            print(desktop.to_v1_schema().model_dump_json(indent=2))
        else:
            print(f"Desktop '{name}' not found")
        return

    provider_is_refreshed = {}
    instances = DesktopInstance.find()
    if not instances:
        print("No desktops found")
    else:
        table = []
        for desktop in instances:
            if not desktop.provider:
                continue
            if provider:
                if desktop.provider.type != provider:
                    continue
            _provider = load_provider(desktop.provider)

            if not provider_is_refreshed.get(desktop.provider.type):
                if not desktop.reserved_ip:
                    _provider.refresh(log=False)
                    provider_is_refreshed[desktop.provider.type] = True
                    desktop = DesktopInstance.get(desktop.name)
                    if not desktop:
                        continue

            table.append(
                [
                    desktop.name,
                    desktop.addr,
                    desktop.ssh_port,
                    desktop.status,
                    convert_unix_to_datetime(int(desktop.created)),
                    desktop.provider.type,  # type: ignore
                    desktop.reserved_ip,
                    desktop.agentd_port,
                ]
            )

        print(
            tabulate(
                table,
                headers=[
                    "Name",
                    "Address",
                    "SSH Port",
                    "Status",
                    "Created",
                    "Provider",
                    "Reserved IP",
                    "Agentd Port",
                ],
            )
        )
        print("")


@app.command(help="Delete a desktop.")
def delete(
    name: str = typer.Argument(..., help="The name of the desktop to delete."),
):
    desktop = DesktopInstance.get(name)
    if not desktop:
        print(f"Desktop '{name}' not found")
        return

    if not desktop.provider:
        raise ValueError("no desktop provider")

    _provider = load_provider(desktop.provider)

    print("refreshing provider...")
    _provider.refresh()
    desktop = DesktopInstance.get(name)
    if not desktop:
        print(f"Desktop '{name}' not found")
        return

    print(f"Deleting '{name}' desktop...")
    desktop.delete()
    print(f"\nDesktop '{name}' successfully deleted")


@app.command(help="View a desktop in a browser.")
def view(
    name: str = typer.Argument(..., help="The name of the desktop to view."),
    bind: str = typer.Option("127.0.0.1", help="The address to bind the vnc to."),
    browser: bool = typer.Option(
        True, help="Whether to not open the browser automatically."
    ),
):
    desktop = DesktopInstance.get(name)
    if not desktop:
        print(f"Desktop '{name}' not found")
        return

    if not desktop.reserved_ip:
        print("refreshing provider...")
        if not desktop.provider:
            raise ValueError("no desktop provider")
        _provider = load_provider(desktop.provider)
        _provider.refresh()
        desktop = DesktopInstance.get(name)
        if not desktop:
            print(f"Desktop '{name}' not found")
            return

    desktop.view(bind_addr=bind, browser=browser)


@app.command(help="Refresh a provider.")
def refresh(
    provider: str = typer.Argument(..., help="The provider type for the desktop."),
):
    data = V1ProviderData(type=provider)
    _provider = load_provider(data)
    _provider.refresh()
    print(f"\nProvider '{provider}' successfully refreshed")


@app.command(help="Demostrate a task.")
def demostrate(
    name: str = typer.Argument(
        ..., help="The name of the desktop to use for demostration."
    ),
):
    pass


@app.command(help="Stop a desktop.")
def stop(
    name: str = typer.Argument(..., help="The name of the desktop to stop."),
):
    desktop = DesktopInstance.get(name)
    if not desktop:
        print(f"Desktop '{name}' not found")
        return

    if not desktop.provider:
        raise ValueError("no desktop provider")

    _provider = load_provider(desktop.provider)

    if not desktop.reserved_ip:
        print("refreshing provider...")
        _provider.refresh()
        desktop = DesktopInstance.get(name)
        if not desktop:
            print(f"Desktop '{name}' not found")
            return

    print(f"Stopping desktop '{name}'...")
    _provider.stop(name)
    print(f"\nDesktop '{name}' successfully stopped")


@app.command(help="Start a desktop.")
def start(
    name: str = typer.Argument(..., help="The name of the desktop to start."),
):
    pass


@app.command(help="Clean cache")
def clear_cache():
    pass


# START Dev mode commands
@app.command(
    name="export-keypair",
    help="Export the decrypted private key and public key for a device. Requires dev mode enabled.",
)
def export_keypair(
    name: str = typer.Argument(
        ..., help="The name of the device to export the keys for."
    ),
):
    pass


@app.command(
    name="list-keys",
    help="List all SSH keys stored in the local database. Requires dev mode enabled.",
)
def list_keys():
    pass


# END Dev mode commands

if __name__ == "__main__":
    app()
