""" Launchpad Charm Builder
"""

import hashlib
import os
import re
import time
import urllib.request
import zipfile
import zlib

from configparser import ConfigParser
from datetime import datetime, timedelta
from functools import cached_property
from pathlib import Path
from typing import Dict, List, Optional

from launchpadlib.launchpad import Launchpad
from lazr.restfulclient.errors import NotFound
from lazr.restfulclient.resource import Resource

from builder_local import Artifact, BuildEntity, BuildException


class LPBuildEntity(BuildEntity):
    """The launchpad builder entity class.

    Builds charms on launchpad with charm recipes, then downloads locally
    """

    SNAP_CHANNEL = {"charmcraft": "2.x/stable"}
    BUILD_STATES_PENDING = {
        "Cancelling build",
        "Currently building",
        "Gathering build output",
        "Needs building",
        "Uploading build",
    }
    BUILD_STATES_SUCCESS = {
        "Successfully built",
    }
    POLL_SECONDS = 30.0
    REQUEST_TIMEOUT = timedelta(minutes=5)
    STATUS_LOG_INTERVAL = timedelta(minutes=10)
    TOTAL_TIMEOUT = timedelta(hours=12)
    MAX_POLL_ERRORS = 3

    def _lp_recipe_from_branch(self, branch: str):
        """Recipe names must be lowercase alphanumerics with allowed +, -, and ."""
        subbed = re.sub(r"[^0-9a-zA-Z\+\-\.]+", "-", branch)
        return f"{self.name}-{subbed.lower()}"

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._lp_bugs = self.opts.get("bugs", "")
        self._lp_branch = self.branch
        self._lp_project_name = self._lp_bugs.rsplit("/")[-1]
        self._lp_recipe_name = self._lp_recipe_from_branch(self._lp_branch)
        self._lp_build_log_cache = {}
        self._lp_started_at: Optional[datetime] = None
        self._lp_git_sha: Optional[str] = None
        self._lp_repo = None
        self._lp_build_request = None
        self._lp_request_started_at: Optional[datetime] = None
        self._lp_builds: List[Resource] = []
        self._lp_pending_builds: set = set()
        self._lp_status_logged: Dict[str, tuple] = {}
        self._lp_poll_errors = 0

        assert self.type == "Charm", "Only supports charm builds"
        assert "launchpad.net" in self._lp_bugs, "No associated with launchpad"

    @cached_property
    def _lp(self):
        """Use launchpad credentials to interact with launchpad."""
        cred_file = os.environ.get("LPCREDS", None)
        creds_local = os.environ.get("LPLOCAL", None)
        if cred_file:
            parser = ConfigParser()
            parser.read(cred_file)
            return Launchpad.login_with(
                application_name=parser["1"]["consumer_key"],
                service_root="production",
                version="devel",
                credentials_file=cred_file,
            )
        elif creds_local:
            return Launchpad.login_with(
                "localhost",
                "production",
                version="devel",
            )

    @cached_property
    def _lp_project(self):
        """Link to the charm project in launchpad."""
        return self._lp.projects[self._lp_project_name]

    @cached_property
    def _lp_owner(self):
        """Link to the charm project's owner in launchpad."""
        return self._lp.people[self._lp_project.owner.name]

    @cached_property
    def _lp_channels(self):
        channels = dict(self.SNAP_CHANNEL)
        charmcraft_channel_file = Path(self.src_path) / ".charmcraft-channel"
        if charmcraft_channel_file.exists():
            channels["charmcraft"] = charmcraft_channel_file.read_text().strip()
            self.echo(
                f"Using channel from {charmcraft_channel_file}: {channels['charmcraft']}"
            )
        return channels

    @cached_property
    def _lp_recipe(self):
        """Lookup or create the charm recipe."""
        try:
            rec = self._lp.charm_recipes.getByName(
                owner=self._lp_owner,
                project=self._lp_project,
                name=self._lp_recipe_name,
            )
        except NotFound:
            self.echo(f"Creating recipe for branch :{self._lp_branch}")
            repo = self._lp.git_repositories.getDefaultRepository(
                target=self._lp_project
            )
            ref = repo.refs_collection_link.replace("refs", f"+ref/{self._lp_branch}")
            rec = self._lp.charm_recipes.new(
                name=self._lp_recipe_name,
                auto_build=False,
                auto_build_channels={},
                build_path=self.opts.get("subdir"),
                description=f"Recipe for {self._lp_project} {self._lp_branch}",
                git_ref=ref,
                owner=self._lp_owner,
                project=self._lp_project,
                store_channels=[],
                store_upload=False,
            )
        rec.auto_build_channels = self._lp_channels
        rec.lp_save()
        return rec

    def _lp_build_log(self, build: Resource) -> str:
        """Request the build log of a completed build."""
        if build.buildstate in self.BUILD_STATES_PENDING:
            return ""
        if cache := self._lp_build_log_cache.get(build.self_link):
            return cache
        if not build.build_log_url:
            return ""

        with urllib.request.urlopen(build.build_log_url) as f:
            contents = zlib.decompress(f.read(), 16 + zlib.MAX_WBITS)
        self._lp_build_log_cache[build.self_link] = c_str = contents.decode()
        return c_str

    def _lp_poll_build_request(self) -> bool:
        """Check whether the build request has produced its builds."""
        req = self._lp_build_request
        req.lp_refresh()
        status = req.status
        if status == "Failed":
            err_msg = f"Failed requesting launchpad build {self.entity}, aborting"
            raise BuildException(err_msg)
        if status == "Completed":
            self.echo(f"Build recipe started @ {self._lp_recipe.web_link}")
            self._lp_builds = [build for build in req.builds]
            if not self._lp_builds:
                err_msg = f"Launchpad created no builds for {self.entity}, aborting"
                raise BuildException(err_msg)
            self._lp_pending_builds = {_.self_link for _ in self._lp_builds}
            return True
        if datetime.now() - self._lp_request_started_at > self.REQUEST_TIMEOUT:
            err_msg = f"Timed out requesting launchpad build {self.entity}, aborting"
            raise BuildException(err_msg)
        return False

    def _lp_log_build_status(self, build: Resource, state: str, completed: bool):
        """Log a build's status when it changes or periodically while it waits."""
        now = datetime.now()
        last_state, last_logged = self._lp_status_logged.get(
            build.self_link, (None, None)
        )
        if (
            completed
            or state != last_state
            or now - last_logged >= self.STATUS_LOG_INTERVAL
        ):
            verb = "Completed" if completed else "Waiting for"
            self.echo(
                f"{verb} {build.title} status='{state}' "
                f"elapsed={now - self._lp_started_at}"
            )
            self._lp_status_logged[build.self_link] = (state, now)

    def _lp_poll_builds(self) -> bool:
        """Refresh the builds of this charm without blocking.

        Returns True once every build succeeded, False while any is pending.
        Raises BuildException when a build fails.
        """
        failed_builds = set()
        for build in self._lp_builds:
            if build.self_link not in self._lp_pending_builds:
                continue
            build.lp_refresh()
            state = build.buildstate
            completed = state not in self.BUILD_STATES_PENDING
            self._lp_log_build_status(build, state, completed)
            if completed:
                self._lp_pending_builds.remove(build.self_link)
                if state not in self.BUILD_STATES_SUCCESS:
                    failed_builds.add(build.self_link)

        if not failed_builds and self._lp_pending_builds:
            return False

        self.lp_cancel()
        for build in self._lp_builds:
            if build.self_link in failed_builds:
                err_msg = (
                    f"Failed launchpad build {self.entity} due to "
                    f"unsuccessful build state '{build.buildstate}'."
                )

                self.echo(err_msg + "\n" + self._lp_build_log(build))
                raise BuildException(err_msg)
        return True

    def lp_cancel(self):
        """Cancel any launchpad builds of this charm which are still running."""
        for build in self._lp_builds:
            try:
                if (
                    build.self_link in self._lp_pending_builds
                    and build.can_be_cancelled
                ):
                    self.echo(f"Cancelling {build.title}...")
                    build.cancel()
            except Exception as ex:
                self.echo(f"Failed to cancel {build.title}: {ex}")

    def _lp_charm_filename_from_build(self, build) -> str:
        """Determine the charm file name of a particular build.

        Currently, this is accomplished by reading the buildlog
        and looking for a regex match of the charmn name.

        replace once LP#2028406 is fixed
        """

        content = self._lp_build_log(build)
        charm_file_matches = re.findall(
            r"\s([\w\-\.@]+\.charm)\s", content, re.MULTILINE
        )
        uniq = set(charm_file_matches)
        if not uniq:
            err_msg = (
                f"Failed launchpad build {self.entity} due to "
                "not finding a named packed charm."
            )
            raise BuildException(err_msg)
        elif len(uniq) > 1:
            err_msg = (
                f"Failed launchpad build {self.entity} due to "
                "not finding too many named packed charms."
                "Found charm files: " + ", ".join(uniq)
            )
            raise BuildException(err_msg)

        return uniq.pop()

    def _lp_build_download(self, build, dst_target: Path) -> Artifact:
        """Download charm file for a launchpad build."""
        charm_file = self._lp_charm_filename_from_build(build)
        dl_link = build.web_link + f"/+files/{charm_file}"
        with urllib.request.urlopen(dl_link) as src:
            buffer = src.read()

        sha256sum = hashlib.sha256(buffer).hexdigest()
        target = dst_target / charm_file
        with target.open("wb") as dst:
            dst.write(buffer)

        self.echo(f"Downloaded {build.title} sha256sum={sha256sum}")
        return Artifact.from_charm(target)

    def _lp_amend_git_version(self):
        """Write the git sha into the charm."""
        git_sha = self.commit(short=True)
        for artifact in self.artifacts:
            zip = zipfile.ZipFile(artifact.charm_or_bundle, "a")
            zip.writestr("version", git_sha + "\n")

    def _lp_shas_in_sync(self) -> bool:
        """Check that the launchpad repo has the upstream commit of this branch."""
        commit_shas = [
            branch.commit_sha1
            for branch in self._lp_repo.branches_collection
            if branch.path == f"refs/heads/{self._lp_branch}"
        ]
        return commit_shas == [self._lp_git_sha]

    def lp_start(self):
        """Begin a launchpad build without waiting for it to finish.

        Requests the upstream sync only; poll with `lp_poll` until it is ready.
        """
        self.echo(f"Starting a build of {self.name} on launchpad")
        self._lp_started_at = datetime.now()
        self.echo(f"Syncing lp branch from upstream: {self._lp_branch}")
        self._lp_git_sha = self.commit()
        self._lp_repo = self._lp.git_repositories.getDefaultRepository(
            target=self._lp_project
        )
        if not self._lp_shas_in_sync():
            self._lp_repo.code_import.requestImport()

    def lp_poll(self) -> bool:
        """Advance this charm's launchpad build one step without blocking.

        Returns True when all builds succeeded and can be downloaded.
        Raises BuildException when the build cannot succeed.
        """
        if datetime.now() - self._lp_started_at > self.TOTAL_TIMEOUT:
            self.lp_cancel()
            err_msg = f"Timed out waiting on launchpad build {self.entity}, aborting"
            raise BuildException(err_msg)
        try:
            done = self._lp_advance()
        except BuildException:
            raise
        except Exception as ex:
            self._lp_poll_errors += 1
            if self._lp_poll_errors >= self.MAX_POLL_ERRORS:
                self.lp_cancel()
                raise
            self.echo(f"Launchpad poll error, will retry: {ex!r}")
            return False
        self._lp_poll_errors = 0
        return done

    def _lp_advance(self) -> bool:
        """Perform the next launchpad step of this charm."""
        if self._lp_build_request is None:
            if not self._lp_shas_in_sync():
                dt = datetime.now() - self._lp_started_at
                self._lp_log_wait(
                    "sync",
                    f"Waiting for {self._lp_branch} sha256='{self._lp_git_sha}' elapsed={dt}",
                )
                return False
            self._lp_build_request = self._lp_recipe.requestBuilds(
                channels=self._lp_channels
            )
            self._lp_request_started_at = datetime.now()
            self.echo("Waiting for charm recipe request")
        if not self._lp_builds and not self._lp_poll_build_request():
            return False
        return self._lp_poll_builds()

    def _lp_log_wait(self, key: str, message: str):
        """Log a waiting message at most once per status interval."""
        now = datetime.now()
        last_state, last_logged = self._lp_status_logged.get(key, (None, None))
        if last_logged is None or now - last_logged >= self.STATUS_LOG_INTERVAL:
            self.echo(message)
            self._lp_status_logged[key] = (key, now)

    def lp_finish(self):
        """Download the artifacts of the successful launchpad builds."""
        download_path = Path(self.src_path)
        self.artifacts = [
            self._lp_build_download(build, download_path) for build in self._lp_builds
        ]
        self._lp_amend_git_version()

    def charm_build(self):
        """Perform a build using a launchpad charm recipe and wait for it."""
        self.lp_start()
        while not self.lp_poll():
            time.sleep(self.POLL_SECONDS)
        self.lp_finish()
