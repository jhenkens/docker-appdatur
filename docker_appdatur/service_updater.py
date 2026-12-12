import fcntl
import json
import logging
import os
import re
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, List, Optional, Union, IO
from urllib.parse import urlparse

# How long to wait for the bootstrap stack to finish before tearing it down anyway
UPDATE_LOCK_TIMEOUT_SECONDS = 600


class ServiceUpdater:
    def __init__(  # pylint: disable=too-many-arguments
        self,
        server_name: str,
        server_repo_path: str,
        service_name: Optional[str],
        compose_file_name: str,
        repo_url: str,
        repo_dest: str,
        bootstrap: bool,
        pull_on_start: bool,
        docker_compose_pull: bool,
        bootstrap_compose_file_name: Optional[str],
    ) -> None:
        self.server_name = server_name
        self.service_name = service_name
        self.repo_url = repo_url
        self.server_path = None
        self.repo_dest = Path(repo_dest)
        self.server_path = self.repo_dest / server_repo_path

        self.docker_compose_pull = docker_compose_pull

        self.compose_file = self.server_path / "docker-compose" / compose_file_name
        self.bootstrap_compose_file = None
        if bootstrap_compose_file_name:
            self.bootstrap_compose_file = (
                self.server_path / "docker-compose" / bootstrap_compose_file_name
            )
        self.compose_project_name = f"docker-appdatur-{self.server_name}"
        self.bootstrap_compose_project_name = (
            f"docker-appdatur-{self.server_name}-bootstrap"
        )

        if bootstrap:
            self.bootstrap()
        if bootstrap or pull_on_start:
            self.pull()

    def _run(
        self,
        cmd: List[Union[str, Path]],
        cwd: Optional[Union[str, Path]] = None,
        check: bool = True,
        capture_output: bool = False,
        merge_stderr: bool = True,
    ) -> subprocess.CompletedProcess[bytes]:
        _cmd = [str(c) for c in cmd]
        logging.debug(
            "Executing '%(cmd)s' in cwd='%(cwd)s'", {"cmd": " ".join(_cmd), "cwd": cwd}
        )
        stdout: int | IO = sys.stdout
        stderr: int | IO = sys.stderr
        if capture_output:
            stdout = subprocess.PIPE
            # Keep warnings out of output that we parse
            stderr = subprocess.STDOUT if merge_stderr else sys.stderr
        result = subprocess.run(
            cmd,
            cwd=cwd,
            stdout=stdout,
            stderr=stderr,
            check=check,
        )
        logging.debug(
            "Completed '%(cmd)s' in cwd='%(cwd)s'", {"cmd": " ".join(_cmd), "cwd": cwd}
        )
        return result

    def bootstrap(self) -> None:
        logging.info(
            "Bootstrapping %(repo_dest)s",
            {"repo_url": self.repo_url, "repo_dest": self.repo_dest},
        )
        self.clone()

    def clone(self) -> None:
        if self.repo_dest and self.repo_url and not self.repo_dest.exists():
            logging.info(
                "Pulling %(repo_url)s to %(repo_dest)s",
                {"repo_url": self.repo_url, "repo_dest": self.repo_dest},
            )
            self._run(
                ["git", "clone", self.repo_url, self.repo_dest],
            )

    def pull(self) -> None:
        if self.repo_dest:
            logging.info(
                "Pulling %(repo_dest)s",
                {"repo_dest": self.repo_dest},
            )
            self._run(
                ["git", "pull", "--ff-only"],
                cwd=self.repo_dest,
            )
            self.run_scripts("after_pull.sh")
            self.compose_pull_up()

    def run_scripts(self, script_name: str) -> None:
        logging.debug(
            "Looking for %(script_name)s in %(server_path)s",
            {"server_path": self.server_path, "script_name": script_name},
        )
        if self.server_path and self.server_path.exists():
            for service_dir_str in os.listdir(self.server_path):
                service_dir = self.server_path / service_dir_str
                logging.debug(
                    "Looking in %(service_dir)s", {"service_dir": service_dir}
                )
                if service_dir.name.startswith(".") or not os.path.isdir(service_dir):
                    continue

                script_path = service_dir / script_name

                if not script_path.is_file():
                    continue

                logging.info(
                    "Running %(script_path)s", {"script_path": str(script_path)}
                )

                self._run([str(script_path)], cwd=str(service_dir))

    def _compose(  # pylint: disable=too-many-arguments
        self,
        compose_file: Path,
        args: List[Union[str, Path]],
        project_name: Optional[str] = None,
        dry_run: bool = False,
        capture_output: bool = False,
        merge_stderr: bool = True,
    ) -> subprocess.CompletedProcess[bytes]:
        if project_name is None:
            project_name = self.compose_project_name
        combined_args: List[Union[str, Path]] = ["docker", "compose"]
        combined_args += [
            "--project-name",
            project_name,
            "--file",
            compose_file,
        ]
        if dry_run:
            combined_args += ["--dry-run"]
        combined_args += args
        return self._run(
            combined_args,
            cwd=compose_file.parent,
            capture_output=capture_output,
            merge_stderr=merge_stderr,
        )

    def bootstrap_compose_down(self) -> None:
        if self.bootstrap_compose_file and self.bootstrap_compose_file.exists():
            logging.debug("Running compose-down on boostrap stack")
            self._compose(
                self.bootstrap_compose_file,
                ["down"],
                project_name=self.bootstrap_compose_project_name,
            )

    def _config(self, compose_file: Path) -> dict:
        result = self._compose(
            compose_file,
            ["config", "--format", "json"],
            capture_output=True,
            merge_stderr=False,
        )
        return json.loads(result.stdout)

    def docker_host_service(self, compose_file: Path) -> Optional[str]:
        """The compose service we reach Docker through (e.g. a socket proxy), if it is part of this stack."""
        host = urlparse(os.getenv("DOCKER_HOST", "")).hostname
        if not host:
            return None
        return host if host in self._config(compose_file)["services"] else None

    def changes_for_self(self, service_names: List[str], compose_file: Path) -> bool:
        logging.debug("Dry run compose for %(services)s", {"services": service_names})
        compose_self_args: list[Union[str, Path]] = ["up", "-d", *service_names]
        # Run twice, so we get stremaing output the first time
        self._compose(compose_file, compose_self_args, dry_run=True)
        dry_run = self._compose(
            compose_file, compose_self_args, dry_run=True, capture_output=True
        )
        output = dry_run.stdout.decode("utf-8")
        logging.debug(
            "Dry run output: \n%(dry_run_output)s", {"dry_run_output": output}
        )
        services = self._config(compose_file)["services"]
        for service_name in service_names:
            # Compose reports container names, which may differ from the service name
            name = services.get(service_name, {}).get("container_name", service_name)
            # An interrupted recreate leaves containers named <old id>_<name>
            pattern = rf"Container (?:[0-9a-f]{{12}}_)?{re.escape(name)}[ \t]+(\S+)"
            states = re.findall(pattern, output)
            # If we can't find it, assume the worst
            if not states or any(state != "Running" for state in states):
                return True
        return False

    def _docker(self, *args: str) -> str:
        result = self._run(["docker", *args], capture_output=True, merge_stderr=False)
        return result.stdout.decode("utf-8")

    def repair_containers(self, compose_file: Path) -> None:
        """
        An interrupted `compose up` can leave a container named <old id>_<name>, or attached
        to only some of its networks. Compose does not notice either on later runs.
        """
        config = self._config(compose_file)
        ids = self._docker(
            "ps",
            "--all",
            "--quiet",
            "--filter",
            f"label=com.docker.compose.project={self.compose_project_name}",
        ).split()
        if not ids:
            return

        for container in json.loads(self._docker("inspect", *ids)):
            service_name = container["Config"]["Labels"].get(
                "com.docker.compose.service"
            )
            service = config["services"].get(service_name)
            if service is None:
                continue
            try:
                self._repair_name(container, service)
                self._repair_networks(container, service_name, service, config)
            except subprocess.CalledProcessError:
                logging.warning(
                    "Failed to repair %(service)s", {"service": service_name}
                )

    def _repair_name(self, container: dict, service: dict) -> None:
        name = container["Name"].lstrip("/")
        wanted = service.get("container_name")
        if wanted and re.fullmatch(rf"[0-9a-f]{{12}}_{re.escape(wanted)}", name):
            logging.warning(
                "Renaming %(name)s to %(wanted)s", {"name": name, "wanted": wanted}
            )
            self._docker("rename", container["Id"], wanted)

    def _repair_networks(
        self, container: dict, service_name: str, service: dict, config: dict
    ) -> None:
        if service.get("network_mode"):
            return
        attached = container["NetworkSettings"]["Networks"]
        connected = False
        for key, options in (service.get("networks") or {}).items():
            network = config["networks"][key]["name"]
            if network in attached:
                continue
            logging.warning(
                "Connecting %(service)s to %(network)s",
                {"service": service_name, "network": network},
            )
            options = options or {}
            args = ["network", "connect"]
            for alias in [service_name, *options.get("aliases", [])]:
                args += ["--alias", alias]
            if options.get("ipv4_address"):
                args += ["--ip", options["ipv4_address"]]
            self._docker(*args, network, container["Id"])
            connected = True

        # Restart so it picks up the network, unless that would cut us off
        critical = [self.service_name, urlparse(os.getenv("DOCKER_HOST", "")).hostname]
        if connected and service_name not in critical:
            self._docker("restart", container["Id"])

    @contextmanager
    def update_lock(self) -> Iterator[None]:
        """Lock shared (through the repo volume) between the main and bootstrap stacks."""
        lock_path = self.repo_dest / ".git" / "appdatur-update.lock"
        with open(lock_path, "a", encoding="utf-8") as lock_file:
            deadline = time.monotonic() + UPDATE_LOCK_TIMEOUT_SECONDS
            while True:
                try:
                    fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        logging.warning(
                            "Timed out waiting for %(path)s", {"path": lock_path}
                        )
                        break
                    time.sleep(1)
            # Closing the file releases the lock
            yield

    def bootstrap_self_update(self) -> None:
        logging.debug("Starting a new bootstrap to update this stack, then ending.")
        if self.bootstrap_compose_file and self.bootstrap_compose_file.exists():
            self._compose(
                self.bootstrap_compose_file,
                ["up", "-d"],
                project_name=self.bootstrap_compose_project_name,
            )

    def broken_self_update(self, self_service_name: str) -> None:
        compose_file = self.compose_file
        logging.debug(
            "We need to update ourself, but we are going to cause the stack to go down. Please manually intervene"
        )
        logging.debug(
            "Compose up on %(service_name)s @ %(compose_file)s",
            {
                "service_name": self_service_name,
                "compose_file": compose_file,
            },
        )
        compose_self_args: list[Union[str, Path]] = ["up", "-d", self_service_name]
        self._compose(compose_file, compose_self_args)

    def _pull_if_possible(self, compose_file: Path, service_name: str) -> None:
        try:
            self._compose(compose_file, ["pull", service_name])
        except subprocess.CalledProcessError:
            logging.warning("Failed to pull %(service)s", {"service": service_name})

    def compose_pull_up(self) -> None:
        if self.bootstrap_compose_file:
            # We are the main stack. The bootstrap stack may still be bringing things up
            # (it is what started us), so wait for it to finish before tearing it down.
            with self.update_lock():
                pass
            self.bootstrap_compose_down()
            self._pull_up()
        else:
            # We are the bootstrap stack, hold the lock so we don't get torn down midway
            with self.update_lock():
                self._pull_up()

    def _pull_up(self) -> None:
        compose_file = self.compose_file
        if compose_file.exists():
            if self.docker_compose_pull:
                logging.debug(
                    "Compose pull on %(compose_file)s",
                    {"compose_file": compose_file},
                )
                self._compose(compose_file, ["pull"])

            if self.service_name:
                # Recreating ourself, or the proxy we talk to Docker through, would kill
                # this compose run partway, so either one must be done by the bootstrap stack
                critical_services = [self.service_name]
                proxy_service = self.docker_host_service(compose_file)
                if proxy_service:
                    critical_services.append(proxy_service)
                    self._pull_if_possible(compose_file, proxy_service)

                if self.changes_for_self(critical_services, compose_file):
                    logging.debug(
                        "Going to update %(services)s.",
                        {"services": critical_services},
                    )
                    if self.bootstrap_compose_file:  # pylint: disable=no-else-return
                        self._pull_if_possible(compose_file, self.service_name)
                        self.bootstrap_self_update()
                        return  # fast - exit
                    else:
                        self.broken_self_update(self.service_name)

            logging.debug(
                "Compose up on %(compose_file)s", {"compose_file": compose_file}
            )
            self._compose(
                compose_file,
                ["up", "-d", "--remove-orphans", "--build"],
            )
            self.repair_containers(compose_file)
