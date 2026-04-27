# from __future__ import annotations
import atexit
import base64
import io
import os
import urllib.parse
from enum import Enum
from typing import Any, List, Optional, Tuple, Type

import requests
from devicebay import Action, Device, ReactComponent, action, observation
from PIL import Image
from pydantic import BaseModel
from tenacity import retry, stop_after_attempt, wait_fixed

from agentdesk.server.models import V1DesktopInstance

from .key import SSHKeyPair
from .runtime.base import DesktopInstance
from .runtime.load import load_provider
from .server.models import V1ProviderData

try:
    from .runtime.gce import GCEProvider
except ImportError:
    print(
        "GCE provider unavailable, install with `pip install agentdesk[gce] if desired"
    )
try:
    from .runtime.ec2 import EC2Provider
except ImportError:
    print(
        "AWS provider unavailable, install with `pip install agentdesk[aws] if desired"
    )

from .proxy import cleanup_proxy, ensure_ssh_proxy
from .runtime.docker import DockerProvider
from .runtime.kube import KubeConnectConfig, KubernetesProvider
from .runtime.qemu import QemuProvider
from .util import (
    b64_to_image,
    extract_file_path,
    extract_gcs_info,
    generate_random_string,
)


class StorageStrategy(Enum):
    GCS = "gcs"
    LOCAL = "local"


class ConnectConfig(BaseModel):
    agentd_url: Optional[str] = None
    instance: Optional[V1DesktopInstance | str] = (
        None  # instance can be either a json stringified V1DesktopInstance or a searchable instance name
    )
    api_key: Optional[str] = None
    storage_uri: str = "file://.media"
    type_min_interval: float = 0.02
    type_max_interval: float = 0.5
    move_mouse_duration: float = 1.0
    mouse_tween: str = "easeInOutQuad"
    store_img: bool = False
    requires_proxy: bool = True
    proxy_type: str = "process"
    proxy_port: int = 8000
    private_ssh_key: Optional[str] = None
    ssh_port: int = 22


class ProvisionConfig(BaseModel):
    provider: V1ProviderData = V1ProviderData(type="docker")
    image: Optional[str] = None
    memory: int = 4
    cpus: int = 2
    disk: str = "30gb"
    reserve_ip: bool = False
    ssh_key_pair: Optional[str] = None
    proxy_port: int = 8000


class Desktop(Device):
    """Desktop OS as a device via agentd"""

    def __init__(
        self,
        agentd_url: Optional[str] = None,
        instance: Optional[DesktopInstance] = None,
        storage_uri: str = "file://.media",
        type_min_interval: float = 0.02,
        type_max_interval: float = 0.5,
        move_mouse_duration: float = 1.0,
        mouse_tween: str = "easeInOutQuad",
        store_img: bool = False,
        requires_proxy: bool = True,
        proxy_type: str = "process",
        proxy_port: int = 8000,
        private_ssh_key: Optional[str] = None,
        ssh_port: int = 22,
        check_health: bool = True,
        api_key: Optional[str] = None,
    ) -> None:
        """Connect to an agent desktop

        Args:
            agentd_url (str, optional): URL of a running agentd server. Defaults to None.
            instance (str, optional): Optional desktop VM to use. Defaults to None.
            storage_uri (str): The directory where to store images or videos taken of the Instance, supports gs:// or file://. Defaults to file://.media.
            type_min_interval (float, optional): Min interval between pressing next key. Defaults to 0.05.
            type_max_interval (float, optional): Max interval between pressing next key. Defaults to 0.25.
            move_mouse_duration (float, optional): How long should it take to move. Defaults to 1.0.
            mouse_tween (str, optional): The movement tween. Defaults to "easeInOutQuad".
            store_img (bool, optional): Whether to store the image in the cloud. Defaults to false
            requires_proxy (bool, optional): Whether to use a proxy. Defaults to True.
            proxy_type (str, optional): The type of proxy to use. Defaults to process.
            proxy_port (int, optional): The port to use for the proxy. Defaults to 8000.
            private_ssh_key (str, optional): The private ssh key to use for the proxy. Defaults to None.
            ssh_port (int, optional): The port to use for the ssh connection. Defaults to 22.
            check_health (bool, optional): Whether to check the health of the server. Defaults to True.
        """
        super().__init__()
        self._instance = instance
        self._agentd_url = agentd_url
        self.api_key = api_key
        self._key_pair_name = None
        if instance:
            if instance.requires_proxy:
                self._agentd_url = instance.addr
                self.base_url = f"localhost:{proxy_port}"
            else:
                self.base_url = instance.addr
                if instance.provider and instance.provider.type == "qemu":
                    self.base_url = f"{instance.addr}:8000"
                self._agentd_url = self.base_url

            if instance.key_pair_name:
                self._key_pair_name = instance.key_pair_name
                keys = SSHKeyPair.find(name=self._key_pair_name)
                if not keys:
                    raise ValueError(f"No key found with name {self._key_pair_name}")
                key_pair = keys[0]

                private_ssh_key = key_pair.decrypt_private_key(key_pair.private_key)

        else:
            self.base_url = agentd_url

        if not self.base_url.startswith("http"):  # type: ignore
            self.base_url = f"http://{self.base_url}"

        self.storage_uri = storage_uri
        self._type_min_interval = type_min_interval
        self._type_max_interval = type_max_interval
        self._move_mouse_duration = move_mouse_duration
        self._mouse_tween = mouse_tween
        self._store_img = store_img
        self._proxy_port = proxy_port
        self._requires_proxy = (
            requires_proxy if instance is None else instance.requires_proxy
        )
        self._private_ssh_key = private_ssh_key
        self._ssh_port = ssh_port
        self._proxy_type = proxy_type
        self.provider = None
        self.resource_name = None
        if self._requires_proxy:
            if (
                instance and instance.provider and instance.provider.type == "kube" and os.getenv("WORKLOAD_PROXY_URL") and instance.resource_name
            ):  # TODO: use `provider.proxy` for everything
                if not instance.provider.args:
                    raise ValueError(f"No args for intance {instance.id}")

                cfg = KubeConnectConfig.model_validate_json(
                    instance.provider.args["cfg"]
                )
                provider = KubernetesProvider(cfg=cfg)
                self.provider = KubernetesProvider(cfg=cfg)
                self.resource_name = instance.resource_name
                provider.call(name=instance.resource_name, path="/health", method="GET", port=8000)
                status_code, response_text = provider.call(name=instance.resource_name, path="/health", method="GET", port=8000)
                if status_code != 200:
                    raise Exception(
                        f"Pod {instance.resource_name} at path /health is not ready. Status code: {status_code}, response: {response_text}"
                    )
            elif (
                instance and instance.provider and instance.provider.type == "kube"
            ):  # TODO: use `provider.proxy` for everything
                if not instance.provider.args:
                    raise ValueError(f"No args for intance {instance.id}")

                cfg = KubeConnectConfig.model_validate_json(
                    instance.provider.args["cfg"]
                )
                provider = KubernetesProvider(cfg=cfg)

                local_port, _ = provider.proxy(
                    instance.name, container_port=instance.agentd_port
                )
                self._agentd_url = f"http://localhost:{local_port}"
                self.base_url = f"http://localhost:{local_port}"

            elif proxy_type == "process":
                print("starting proxy to instance...")
                proxy_pid = ensure_ssh_proxy(
                    local_port=proxy_port,
                    remote_port=8000,
                    ssh_port=instance.ssh_port if instance else ssh_port,
                    ssh_user="agentsea",
                    ssh_host=instance.addr if instance else agentd_url,  # type: ignore
                    ssh_key=private_ssh_key,
                )
                atexit.register(cleanup_proxy, proxy_pid)
                print(
                    f"proxy from local port {proxy_port} to remote port 8000 started..."
                )
                self.base_url = f"http://localhost:{proxy_port}"
            elif proxy_type == "mock":
                pass
        else:
            print("instance doesn't require proxy")

        try:
            if check_health:

                @retry(stop=stop_after_attempt(5), wait=wait_fixed(1))
                def connect():
                    pass

                connect()

        except Exception as e:
            raise SystemError(f"could not connect to desktop, is agentd running? {e}")

    @classmethod
    def ensure(
        cls,
        name: str,
        config: ProvisionConfig,
    ) -> "Desktop":
        """Find or create a desktop"""
        pass

    @classmethod
    def create(
        cls,
        name: Optional[str] = None,
        config: ProvisionConfig = ProvisionConfig(),
    ) -> "Desktop":
        """Create a desktop VM"""

        provider = load_provider(config.provider)
        instance = provider.create(
            name=name,
            image=config.image,
            memory=config.memory,
            cpu=config.cpus,
            disk=config.disk,
            reserve_ip=config.reserve_ip,
            ssh_key_pair=config.ssh_key_pair,
        )
        return cls.from_instance(instance, proxy_port=config.proxy_port)

    def delete(self) -> None:
        """Delete the desktop VM"""
        if not self._instance:
            raise ValueError("Desktop instance not found")
        self._instance.delete()

    @classmethod
    def ec2(
        cls,
        name: Optional[str] = None,
        region: Optional[str] = None,
        image: Optional[str] = None,
        memory: int = 4,
        cpus: int = 2,
        disk: str = "30gb",
        reserve_ip: bool = False,
        ssh_key_pair: Optional[str] = None,
    ) -> "Desktop":
        """Create a desktop VM on EC2"""
        pass

    @classmethod
    def docker(
        cls,
        name: Optional[str] = None,
        image: Optional[str] = None,
        memory: int = 2,
        cpus: int = 1,
        disk: str = "30gb",
        reserve_ip: bool = False,
        ssh_key_pair: Optional[str] = None,
    ) -> "Desktop":
        """Create a desktop container on docker"""
        pass

    @classmethod
    def kube(
        cls,
        name: Optional[str] = None,
        image: Optional[str] = None,
        memory: int = 2,
        cpus: int = 1,
        disk: str = "30gb",
        reserve_ip: bool = False,
        ssh_key_pair: Optional[str] = None,
    ) -> "Desktop":
        """Create a desktop container on kubernetes"""
        pass

    @classmethod
    def gce(
        cls,
        name: Optional[str] = None,
        project: Optional[str] = None,
        zone: str = "us-central1-a",
        region: str = "us-central1",
        image: Optional[str] = None,
        memory: int = 4,
        cpus: int = 2,
        disk: str = "30gb",
        reserve_ip: bool = False,
        ssh_key_pair: Optional[str] = None,
    ) -> "Desktop":
        """Create a desktop VM on GCE"""
        pass

    @classmethod
    def local(
        cls,
        name: Optional[str] = None,
        memory: int = 4,
        cpus: int = 2,
    ) -> "Desktop":
        """Create a local VM

        Args:
            name (str, optional): Name of the instance. Defaults to None.
            memory (int, optional): Memory the VM has. Defaults to 4.
            cpus (int, optional): CPUs the VM has. Defaults to 2.

        Returns:
            Desktop: A desktop
        """
        config = ProvisionConfig(
            provider=QemuProvider().to_data(), memory=memory, cpus=cpus
        )
        return cls.create(name=name, config=config)

    @classmethod
    def connect(cls, config: ConnectConfig) -> "Desktop":
        pass

    def disconnect(self) -> None:
        """Disconnect from the device"""
        pass

    def connect_config(self) -> ConnectConfig:
        pass

    @classmethod
    def connect_config_type(cls) -> Type[ConnectConfig]:
        pass

    @classmethod
    def provision_config_type(cls) -> Type[ProvisionConfig]:
        pass

    @classmethod
    def react_component(cls) -> ReactComponent:
        pass

    @classmethod
    def from_instance(
        cls,
        instance: DesktopInstance,
        proxy_type: str = "process",
        proxy_port: int = 8000,
        check_health: bool = True,
    ) -> "Desktop":
        """Create a desktop from a VM

        Args:
            instance (DesktopInstance): Instance to use
            proxy_type (str, optional): The type of proxy to use. Defaults to process.
            proxy_port (int, optional): The port to use for the proxy. Defaults to 8000.
            check_health (bool, optional): Check the health of the VM. Defaults to True.

        Returns:
            Desktop: A desktop
        """
        return Desktop(
            instance=instance,
            proxy_type=proxy_type,
            proxy_port=proxy_port,
            check_health=check_health,
            ssh_port=instance.ssh_port,
        )

    @classmethod
    def get(cls, name: str) -> Optional[DesktopInstance]:
        """Get a desktop by name

        Args:
            name (str): Name of the desktop

        Returns:
            Desktop: A desktop
        """
        return DesktopInstance.get(name)

    @classmethod
    def find(cls, **kwargs: Any) -> list[DesktopInstance]:
        """List all desktops

        Returns:
            list[DesktopInstance]: A list of desktop vms
        """
        return DesktopInstance.find(**kwargs)

    def _get_headers(self) -> dict:
        """Helper to return headers with optional Authorization"""
        headers = {}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    def info(self) -> dict:
        """Get info on the desktop runtime

        Returns:
            dict: A dictionary of info
        """
        response = requests.get(f"{self.base_url}/v1/info", headers=self._get_headers())
        response.raise_for_status()
        return response.json()

    def view(self, background: bool = False) -> None:
        """View the desktop

        Args:
            background (bool, optional): Whether to run in the background and not block. Defaults to False.
        """

        if not self._instance:
            raise ValueError("Desktop not created with a VM, don't know how to proxy")

        self._instance.view(background)

    def health(self) -> dict:
        """Health of agentd

        Returns:
            dict: Agentd health
        """
        pass

    @action
    def open_url(self, url: str) -> None:
        """Open a URL in chromium

        Args:
            url (str): URL to open
        """
        pass

    @action
    def move_mouse(self, x: int, y: int) -> None:
        """Move mouse to a position

        Args:
            x (int): x coordinate
            y (int): y coordinate
        """
        pass

    @action
    def click(
        self, button: str = "left", x: Optional[int] = None, y: Optional[int] = None
    ) -> None:
        """Click mouse button

        Args:
            button (str, optional): Button to click. Defaults to "left".
            x (Optional[int], optional): X coordinate to move to, if not provided it will click on current location. Defaults to None.
            y (Optional[int], optional): Y coordinate to move to, if not provided it will click on current location. Defaults to None.
        """
        pass

    @action
    def press_key(self, key: str) -> None:
        """Press a key

        Args:
            key (str): Which key to press. Options are:
                [ "\\t", "\\n", "\\r", " ", "!", '\\"', "\\#", "\\$", "\\%", "\\&", "\\'",
                "\\(", "\\)", "\\*", "\\+", ",", "-", "\\.", "/", "0", "1", "2", "3",
                "4", "5", "6", "7", "8", "9", ":", ";", "<", "=", ">", "\\?", "@",
                "\\[", "\\\\", "\\]", "\\^", "\\_", "\\`", "a", "b", "c", "d", "e",
                "f", "g", "h", "i", "j", "k", "l", "m", "n", "o", "p", "q", "r", "s",
                "t", "u", "v", "w", "x", "y", "z", "{", "|", "}", "~", "accept", "add",
                "alt", "altleft", "altright", "apps", "backspace", "browserback",
                "browserfavorites", "browserforward", "browserhome", "browserrefresh",
                "browsersearch", "browserstop", "capslock", "clear", "convert", "ctrl",
                "ctrlleft", "ctrlright", "decimal", "del", "delete", "divide", "down",
                "end", "enter", "esc", "escape", "execute", "f1", "f10", "f11", "f12",
                "f13", "f14", "f15", "f16", "f17", "f18", "f19", "f2", "f20", "f21",
                "f22", "f23", "f24", "f3", "f4", "f5", "f6", "f7", "f8", "f9", "final",
                "fn", "help", "home", "insert", "left", "numlock", "pagedown", "pageup", "pause",
                "pgdn", "pgup", "playpause", "prevtrack", "print", "printscreen",
                "prntscrn", "prtsc", "prtscr", "return", "right", "scrolllock",
                "select", "separator", "shift", "shiftleft", "shiftright", "sleep",
                "space", "stop", "subtract", "tab", "up", "volumedown", "volumemute",
                "volumeup", "win", "winleft", "winright", "yen", "command", "option",
                "optionleft", "optionright" ]
        """
        pass

    @action
    def hot_key(self, keys: List[str]) -> None:
        """Press a hot key. For example ctrl+c

        Args:
            keys (List[str]): Which keys to press. Options are:
                [ "\\t", "\\n", "\\r", " ", "!", '\\"', "\\#", "\\$", "\\%", "\\&", "\\'",
                "\\(", "\\)", "\\*", "\\+", ",", "-", "\\.", "/", "0", "1", "2", "3",
                "4", "5", "6", "7", "8", "9", ":", ";", "<", "=", ">", "\\?", "@",
                "\\[", "\\\\", "\\]", "\\^", "\\_", "\\`", "a", "b", "c", "d", "e",
                "f", "g", "h", "i", "j", "k", "l", "m", "n", "o", "p", "q", "r", "s",
                "t", "u", "v", "w", "x", "y", "z", "{", "|", "}", "~", "accept", "add",
                "alt", "altleft", "altright", "apps", "backspace", "browserback",
                "browserfavorites", "browserforward", "browserhome", "browserrefresh",
                "browsersearch", "browserstop", "capslock", "clear", "convert", "ctrl",
                "ctrlleft", "ctrlright", "decimal", "del", "delete", "divide", "down",
                "end", "enter", "esc", "escape", "execute", "f1", "f10", "f11", "f12",
                "f13", "f14", "f15", "f16", "f17", "f18", "f19", "f2", "f20", "f21",
                "f22", "f23", "f24", "f3", "f4", "f5", "f6", "f7", "f8", "f9", "final",
                "fn", "help", "home", "insert", "left", "numlock", "pagedown", "pageup", "pause",
                "pgdn", "pgup", "playpause", "prevtrack", "print", "printscreen",
                "prntscrn", "prtsc", "prtscr", "return", "right", "scrolllock",
                "select", "separator", "shift", "shiftleft", "shiftright", "sleep",
                "space", "stop", "subtract", "tab", "up", "volumedown", "volumemute",
                "volumeup", "win", "winleft", "winright", "yen", "command", "option",
                "optionleft", "optionright" ]
        """
        pass

    @action
    def scroll(self, clicks: int = -3) -> None:
        """Scroll the screen

        Args:
            clicks (int, optional): Number of clicks, negative scrolls down, positive scrolls up. Defaults to -3.
        """
        pass

    @action
    def drag_mouse(self, x: int, y: int) -> None:
        """Drag the mouse

        Args:
            x (int): x coordinate
            y (int): y coordinate
        """
        pass

    @action
    def double_click(
        self, button: str = "left", x: Optional[int] = None, y: Optional[int] = None
    ) -> None:
        """Double click the mouse"""
        pass

    @action
    def type_text(self, text: str) -> None:
        """Type text

        Args:
            text (str): Text to type
        """
        pass

    @action
    def exec(self, cmd: str) -> dict:
        """Execute a command

        Args:
            cmd (str): Command to execute

        Returns:
            dict: Command execution result containing status, output and return code if error
        """
        pass

    @action
    def use_secret(
        self, 
        name: str, 
        field: str, 
        secret_server: str = "https://api.hub.agentlabs.xyz"
    ) -> dict:
        """Use Secret

        Args:
            name (str): the secret name (EX. uber_eats_credentials)
            field (str): the field name within the secret to use. (EX. username, password, or address)

        Returns:
            dict: Command execution result containing status, output and return code if error
        """
        pass

    @observation
    def take_screenshots(self, count: int = 1, delay: float = 0.0) -> List[Image.Image]:
        """Take screenshots

        Returns:
            List[Image.Image]: List of PIL Image objects
        """
        pass
    
    @observation
    def get_secrets(
        self, 
        owner_id: str,
        server_address: str = "https://api.hub.agentlabs.xyz",
    ) -> List[dict]:
        """Get available secrets

        Args:
            owner_id (str): The owner id for who owns the secrets to be used can be a user id or and org id
            server_address (str): the secret server address

        Returns:
            List[{"name": str, "fields": List[str]}]: List of secrets available for use with the specific secret fields contained for use.
        """
        pass

    @observation
    def mouse_coordinates(self) -> Tuple[int, int]:
        """Get the current mouse coordinates

        Returns:
            Tuple[int, int]: x, y coordinates
        """
        pass

    def close(self):
        pass

    def demostrate(
        self,
        task: str,
        owner_id: str,
        token: str,
        tracker_url: str = "https://api.hub.agentlabs.xyz",
    ) -> None:
        """Demostrate a task on the desktop

        Args:
            task (str): Task to demostrate.
            token (str): Token to use for the tracker.
            tracker_url (str): URL of the tracker
        """
        pass


class SimpleDesktop(Desktop):
    """A more simple desktop"""

    def actions(self) -> List[Action]:
        """Actions the agent can take

        Returns:
            List[Action]: List of actions
        """
        pass
