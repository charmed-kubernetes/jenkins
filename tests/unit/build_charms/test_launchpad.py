"""Tests to verify the non-blocking launchpad charm builds."""

from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner


class FakeBuild:
    """A launchpad charm build which moves through the scripted states."""

    def __init__(self, name, states):
        self.self_link = f"https://lp/builds/{name}"
        self.title = name
        self.states = list(states)
        self.buildstate = self.states[0]
        self.can_be_cancelled = True
        self.cancel = MagicMock()

    def lp_refresh(self):
        if len(self.states) > 1:
            self.states.pop(0)
        self.buildstate = self.states[0]


class FakeRequest:
    def __init__(self, builds, statuses=("Completed",)):
        self.builds = builds
        self.statuses = list(statuses)
        self.status = self.statuses[0]

    def lp_refresh(self):
        if len(self.statuses) > 1:
            self.statuses.pop(0)
        self.status = self.statuses[0]


class FakeRepo:
    """A launchpad git repository whose branch syncs after an import request."""

    def __init__(self, branch, sha, synced=True):
        self.branch = branch
        self.sha = sha
        self.synced = synced
        self.code_import = MagicMock()
        self.code_import.requestImport.side_effect = self._import

    def _import(self):
        self.synced = True

    @property
    def branches_collection(self):
        sha = self.sha if self.synced else "stale"
        return [MagicMock(path=f"refs/heads/{self.branch}", commit_sha1=sha)]


@pytest.fixture()
def make_entity(builder_launchpad, builder_local):
    """Create LPBuildEntity objects wired to fake launchpad objects."""

    def base_init(self, build_env, name, opts):
        self.name, self.opts, self.entity = name, opts, name
        self.branch, self.type = "main", "Charm"
        self.src_path, self.artifacts = "/tmp/src", []

    def _make(name="charm-a", repo=None, builds=None, request=None):
        repo = repo or FakeRepo("main", "abc123")
        builds = (
            builds
            if builds is not None
            else [FakeBuild(f"{name}-amd64", ["Needs building"])]
        )
        recipe = MagicMock()
        recipe.requestBuilds.return_value = request or FakeRequest(builds)
        with patch.object(builder_local.BuildEntity, "__init__", base_init):
            entity = builder_launchpad.LPBuildEntity(
                None, name, {"bugs": f"https://bugs.launchpad.net/{name}"}
            )
        entity.commit = MagicMock(return_value="abc123")
        entity.echo = MagicMock()
        lp = MagicMock()
        lp.git_repositories.getDefaultRepository.return_value = repo
        entity.__dict__.update(_lp=lp, _lp_project=MagicMock(), _lp_recipe=recipe)
        entity.__dict__["_lp_channels"] = {"charmcraft": "2.x/stable"}
        entity.fake = MagicMock(repo=repo, builds=builds, recipe=recipe)
        return entity

    return _make


def test_lp_start_does_not_wait_for_sync(make_entity):
    repo = FakeRepo("main", "abc123", synced=False)
    entity = make_entity(repo=repo)
    entity.lp_start()
    repo.code_import.requestImport.assert_called_once_with()
    entity.fake.recipe.requestBuilds.assert_not_called()


def test_lp_poll_waits_for_sync_before_requesting_builds(make_entity):
    repo = FakeRepo("main", "abc123", synced=True)
    entity = make_entity(repo=repo)
    entity.lp_start()
    repo.synced = False
    assert entity.lp_poll() is False
    entity.fake.recipe.requestBuilds.assert_not_called()
    repo.synced = True
    assert entity.lp_poll() is False
    entity.fake.recipe.requestBuilds.assert_called_once_with(
        channels={"charmcraft": "2.x/stable"}
    )


def test_lp_poll_true_once_all_builds_succeed(make_entity):
    builds = [
        FakeBuild(
            "amd64",
            [
                "Needs building",
                "Currently building",
                "Gathering build output",
                "Successfully built",
            ],
        ),
        FakeBuild("arm64", ["Needs building", "Successfully built"]),
    ]
    entity = make_entity(builds=builds)
    entity.lp_start()
    results = [entity.lp_poll() for _ in range(3)]
    assert results == [False, False, True]
    builds[0].cancel.assert_not_called()


def test_lp_poll_failure_cancels_the_other_builds(builder_local, make_entity):
    builds = [
        FakeBuild("amd64", ["Needs building", "Needs building", "Failed to build"]),
        FakeBuild("arm64", ["Needs building"]),
    ]
    entity = make_entity(builds=builds)
    entity._lp_build_log = MagicMock(return_value="log")
    entity.lp_start()
    assert entity.lp_poll() is False
    with pytest.raises(builder_local.BuildException, match="Failed launchpad build"):
        entity.lp_poll()
    builds[1].cancel.assert_called_once_with()
    builds[0].cancel.assert_not_called()


def test_lp_poll_raises_when_request_fails(builder_local, make_entity):
    entity = make_entity(request=FakeRequest([], statuses=["Failed"]))
    entity.lp_start()
    with pytest.raises(builder_local.BuildException, match="Failed requesting"):
        entity.lp_poll()


def test_lp_poll_raises_when_no_builds_were_created(builder_local, make_entity):
    entity = make_entity(builds=[])
    entity.lp_start()
    with pytest.raises(builder_local.BuildException, match="no builds"):
        entity.lp_poll()


def test_lp_poll_raises_when_request_times_out(builder_local, make_entity):
    entity = make_entity(request=FakeRequest([], statuses=["Pending"]))
    entity.lp_start()
    assert entity.lp_poll() is False
    entity._lp_request_started_at -= entity.REQUEST_TIMEOUT * 2
    with pytest.raises(builder_local.BuildException, match="Timed out"):
        entity.lp_poll()


def test_lp_channels_are_not_shared_between_charms(builder_launchpad, tmp_path):
    """The charmcraft channel of one charm must not leak into another."""
    cls = builder_launchpad.LPBuildEntity
    pinned, unpinned = tmp_path / "pinned", tmp_path / "unpinned"
    pinned.mkdir(), unpinned.mkdir()
    (pinned / ".charmcraft-channel").write_text("3.x/stable\n")

    def channels(src_path):
        entity = object.__new__(cls)
        entity.src_path, entity.echo = str(src_path), MagicMock()
        return cls._lp_channels.func(entity)

    first = channels(pinned)
    second = channels(unpinned)
    assert first == {"charmcraft": "3.x/stable"}
    assert second == {"charmcraft": "2.x/stable"}
    assert cls.SNAP_CHANNEL == {"charmcraft": "2.x/stable"}


def test_lp_charm_build_blocks_until_builds_finish(make_entity):
    builds = [
        FakeBuild(
            "amd64", ["Needs building", "Currently building", "Successfully built"]
        )
    ]
    entity = make_entity(builds=builds)
    entity.lp_finish = MagicMock()
    with patch("builder_launchpad.time.sleep") as sleep:
        entity.charm_build()
    assert sleep.called
    entity.lp_finish.assert_called_once_with()


def test_lp_finish_downloads_every_build(make_entity):
    builds = [
        FakeBuild("amd64", ["Successfully built"]),
        FakeBuild("arm64", ["Successfully built"]),
    ]
    entity = make_entity(builds=builds)
    entity.lp_start()
    entity.lp_poll()
    entity._lp_build_download = MagicMock(side_effect=lambda build, path: build.title)
    entity._lp_amend_git_version = MagicMock()
    entity.lp_finish()
    assert entity.artifacts == ["amd64", "arm64"]
    entity._lp_amend_git_version.assert_called_once_with()


#   --------------------------------------------------
#  test the build command queues every launchpad build first


class FakeLPEntity:
    """Records the order of operations performed by the build command."""

    events = []
    polls_needed = {}
    fail_finish = set()

    def __init__(self, build_env, name, opts):
        self.name, self.entity, self.opts = name, name, opts
        self.artifacts = [MagicMock()]
        self.charm_changes = True
        self.polls = 0

    def echo(self, msg):
        pass

    def within_channel_bounds(self, to_channels):
        return True

    def setup(self):
        pass

    def lp_start(self):
        self.events.append(f"start {self.name}")

    def lp_poll(self):
        self.polls += 1
        done = self.polls >= self.polls_needed[self.name]
        self.events.append(f"poll {self.name} {'done' if done else 'pending'}")
        if self.name == "broken" and done:
            raise RuntimeError("build failed")
        return done

    def lp_cancel(self):
        self.events.append(f"cancel {self.name}")

    def lp_finish(self):
        self.events.append(f"finish {self.name}")
        if self.name in self.fail_finish:
            raise RuntimeError("download failed")

    def resource_build(self):
        self.events.append(f"resources {self.name}")

    def push(self, artifact):
        self.events.append(f"push {self.name}")

    def assemble_resources(self, artifact, to_channels):
        pass

    def release(self, artifact, to_channels):
        self.events.append(f"release {self.name}")


class FakeLocalEntity:
    """A locally built charm; deliberately not a FakeLPEntity."""

    def __init__(self, build_env, name, opts):
        self.name, self.entity, self.opts = name, name, opts
        self.artifacts = [MagicMock()]
        self.charm_changes = True

    def echo(self, msg):
        pass

    def within_channel_bounds(self, to_channels):
        return True

    def setup(self):
        pass

    def charm_build(self):
        FakeLPEntity.events.append(f"build {self.name}")

    def resource_build(self):
        pass

    def push(self, artifact):
        pass

    def assemble_resources(self, artifact, to_channels):
        pass

    def release(self, artifact, to_channels):
        FakeLPEntity.events.append(f"release {self.name}")


def run_build(main, charms, polls_needed, local=(), fail_finish=(), sleep=None):
    FakeLPEntity.events, FakeLPEntity.polls_needed = [], polls_needed
    FakeLPEntity.fail_finish = set(fail_finish)
    FakeLPEntity.POLL_SECONDS = 0
    with patch("main.BuildEnv") as env, patch(
        "main.LPBuildEntity", FakeLPEntity
    ), patch("main.BuildEntity", FakeLocalEntity), patch(
        "main.time.sleep", side_effect=sleep
    ):
        env = env.return_value
        env.db, env.force, env.track = {}, True, "latest"
        env.to_channels, env.filter_by_tag = ["edge"], ["k8s"]
        env.job_list = [
            {
                name: dict(
                    tags=["k8s"], **({} if name in local else {"builder": "launchpad"})
                )
            }
            for name in charms
        ]
        result = CliRunner().invoke(
            main.build,
            [
                "--charm-list=tests/data/ci-testing-charms.inc",
                "--resource-spec=jobs/build-charms/resource-spec.yaml",
                "--filter-by-tag=k8s",
                "--layer-index=https://charmed-kubernetes.github.io/layer-index/",
                "--layer-list=jobs/includes/charm-layer-list.inc",
            ],
        )
    return result, FakeLPEntity.events


def test_build_command_starts_all_launchpad_builds_before_waiting(main):
    result, events = run_build(
        main, ["canal", "cilium", "flannel"], {"canal": 3, "cilium": 1, "flannel": 2}
    )
    assert result.exit_code == 0, result.output
    starts = [i for i, e in enumerate(events) if e.startswith("start")]
    first_poll = min(i for i, e in enumerate(events) if e.startswith("poll"))
    assert starts == [0, 1, 2] and first_poll == 3
    releases = [e for e in events if e.startswith("release")]
    # charms are published in the order they finish, not the order they were queued
    assert releases == ["release cilium", "release flannel", "release canal"]


def test_build_command_reports_failed_launchpad_builds(main):
    result, events = run_build(main, ["broken", "fine"], {"broken": 1, "fine": 2})
    assert "release fine" in events
    assert "release broken" not in events
    assert isinstance(result.exception, SystemExit)
    assert "Encountered 1 Charm Build Failure" in str(result.exception)


def test_build_command_isolates_failures_across_launchpad_charms(main):
    result, events = run_build(
        main,
        ["broken", "late-fail", "fine"],
        {"broken": 1, "late-fail": 2, "fine": 3},
        fail_finish={"late-fail"},
    )
    releases = [e for e in events if e.startswith("release")]
    assert releases == ["release fine"]
    assert "cancel broken" in events
    assert "Encountered 2 Charm Build Failures" in str(result.exception)


def test_build_command_requests_launchpad_before_building_local_charms(main):
    result, events = run_build(
        main, ["local-a", "canal"], {"canal": 1, "local-a": 1}, local={"local-a"}
    )
    assert result.exit_code == 0, result.output
    assert events.index("start canal") < events.index("build local-a")
    assert events.index("build local-a") < events.index("release local-a")


def test_build_command_cancels_queued_builds_when_aborted(main):
    def interrupt(_seconds):
        raise KeyboardInterrupt

    result, events = run_build(
        main, ["canal", "cilium"], {"canal": 5, "cilium": 5}, sleep=interrupt
    )
    assert "cancel canal" in events and "cancel cilium" in events


def test_lp_poll_tolerates_transient_errors(make_entity):
    builds = [FakeBuild("amd64", ["Needs building", "Successfully built"])]
    entity = make_entity(builds=builds)
    entity.lp_start()
    real_refresh = builds[0].lp_refresh
    errors = [RuntimeError("blip"), RuntimeError("blip")]

    def flaky():
        if errors:
            raise errors.pop()
        real_refresh()

    builds[0].lp_refresh = flaky
    assert [entity.lp_poll() for _ in range(6)][-1] is True


def test_lp_poll_gives_up_after_repeated_errors_and_cancels(make_entity):
    builds = [FakeBuild("amd64", ["Needs building"])]
    entity = make_entity(builds=builds)
    entity.lp_start()
    assert entity.lp_poll() is False
    builds[0].lp_refresh = MagicMock(side_effect=RuntimeError("down"))
    entity.lp_poll()
    entity.lp_poll()
    with pytest.raises(RuntimeError):
        entity.lp_poll()
    builds[0].cancel.assert_called_once_with()


def test_lp_poll_times_out_and_cancels(builder_local, make_entity):
    builds = [FakeBuild("amd64", ["Needs building"])]
    entity = make_entity(builds=builds)
    entity.lp_start()
    assert entity.lp_poll() is False
    entity._lp_started_at -= entity.TOTAL_TIMEOUT * 2
    with pytest.raises(builder_local.BuildException, match="Timed out waiting"):
        entity.lp_poll()
    builds[0].cancel.assert_called_once_with()


def test_lp_failed_build_is_reported_not_a_cancelled_sibling(
    builder_local, make_entity
):
    builds = [
        FakeBuild("amd64", ["Needs building", "Needs building"]),
        FakeBuild("arm64", ["Needs building", "Needs building", "Failed to build"]),
    ]
    entity = make_entity(builds=builds)
    entity._lp_build_log = MagicMock(return_value="arm64 log")
    entity.lp_start()
    entity.lp_poll()
    with pytest.raises(builder_local.BuildException, match="Failed to build"):
        entity.lp_poll()
    entity._lp_build_log.assert_called_once_with(builds[1])
    builds[0].cancel.assert_called_once_with()
