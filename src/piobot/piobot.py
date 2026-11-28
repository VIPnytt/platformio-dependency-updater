import datetime
import fileinput
import os
import pathlib
import re
import sys
import typing

import git as gitpython
import github as pygithub

from . import models
from .providers import arduino, bitbucket, espressif, github, gitlab, platformio, sourceforge


class Piobot:
    cooldown: datetime.timedelta
    dependencies: list[models.Dependency]
    ini: pathlib.Path
    labels: set[str]
    ref: str
    repository: str
    _git: gitpython.Repo
    _github: pygithub.Github
    _token: str

    def __init__(self) -> None:
        """
        Initialize repository access and parse supported dependency entries from the configured PlatformIO file.

        Initialization stops after loading configuration if the latest commit is more than 90 days old. Otherwise, Git and GitHub access are configured and dependencies are loaded from the file.
        """
        self.cooldown = datetime.timedelta(days=int(os.getenv(models.Inputs.COOLDOWN, models.Defaults.COOLDOWN)))
        self.dependencies = []
        self.ini = (
            (pathlib.Path(os.getenv(models.Inputs.PROJECT_DIR, models.Defaults.PROJECT_DIR)) / "platformio.ini")
            .resolve(True)
            .relative_to(pathlib.Path.cwd())
        )
        self.labels = {label.strip() for label in os.getenv(models.Inputs.LABELS, models.Defaults.LABELS).split(",")}
        self.ref = os.getenv("GITHUB_REF_NAME", "")
        self.repository = os.getenv("GITHUB_REPOSITORY", "")
        self._token = os.getenv("GITHUB_TOKEN", "")
        self._git = gitpython.Repo()
        if datetime.datetime.now(
            self._git.head.commit.committed_datetime.tzinfo
        ) - self._git.head.commit.committed_datetime > datetime.timedelta(days=90):
            return
        self._git.config_writer().set_value("user", "name", "github-actions[bot]").release()
        self._git.config_writer().set_value(
            "user", "email", "41898282+github-actions[bot]@users.noreply.github.com"
        ).release()
        self._git.remote().set_url(f"https://x-access-token:{self._token}@github.com/{self.repository}.git")
        self._github = pygithub.Github(auth=pygithub.Auth.Token(self._token))
        _variable = re.compile(r"^\${\S+\.(?:lib_deps|platform|platform_packages)}(?:\s*;.*)?$")
        i = 0
        option: models.Option | None = None
        with self.ini.open(encoding="utf-8") as file:
            for line in file:
                i += 1
                if line.startswith((";", "#")) or len(line.strip()) == 0:
                    continue
                elif line.startswith(("\t", "  ")):
                    _line = line.strip()
                    if (
                        option is not None
                        and len(_line) > 0
                        and not _line.startswith(";")
                        and not _line.startswith("#")
                        and _variable.fullmatch(_line) is None
                    ):
                        self.dependencies.append(models.Dependency(line=i, option=option, value=_line))
                    continue
                key, _, value = line.partition("=")
                _key = key.rstrip()
                if _key in models.Option:
                    _value = value.strip()
                    if len(_value) > 0 and _variable.fullmatch(_value) is None:
                        self.dependencies.append(
                            models.Dependency(
                                line=i,
                                option=typing.cast(models.Option, _key),
                                value=_value,
                            )
                        )
                    if _key != models.Option.PLATFORM:
                        option = typing.cast(models.Option, _key)
                        continue
                option = None

    def check(self) -> None:
        """Resolve dependencies using the configured provider integrations."""
        for provider in (
            self.arduino,
            self.bitbucket,
            self.espressif,
            self.github,
            self.gitlab,
            self.platformio,
            self.sourceforge,
        ):
            provider()
            if len(self.dependencies) == 0:
                break

    def arduino(self) -> None:
        """Resolve Arduino library dependencies and handle available updates."""
        resolve = arduino.Resolve()
        for dependency in self.dependencies.copy():
            try:
                self._handle("arduino", dependency, resolve.library(dependency))
            except Exception as e:  # ruff:ignore[BLE001]
                print(f"::warning Arduino::{e}")

    def bitbucket(self) -> None:
        """
        Resolves unresolved dependencies using Bitbucket repository references.

        """
        resolve = bitbucket.Resolve(self.cooldown)
        for description, handler in {
            "uuid commit": resolve.uuid_commit,
            "uuid tag": resolve.uuid_tag,
            "name commit": resolve.name_commit,
            "name tag": resolve.name_tag,
        }.items():
            for dependency in self.dependencies.copy():
                try:
                    self._handle("bitbucket", dependency, handler(dependency))
                except Exception as e:  # ruff:ignore[BLE001]
                    print(f"::warning Bitbucket {description}::{e}")
            if len(self.dependencies) == 0:
                break

    def espressif(self) -> None:
        """Resolve dependencies using the Espressif component registry."""
        resolve = espressif.Resolve(self.cooldown)
        for description, handler in {
            "file": resolve.component,
            "download": resolve.component_id,
        }.items():
            for dependency in self.dependencies.copy():
                try:
                    self._handle("espressif", dependency, handler(dependency))
                except Exception as e:  # ruff:ignore[BLE001]
                    print(f"::warning Espressif Registry {description}::{e}")
            if len(self.dependencies) == 0:
                break

    def github(self) -> None:
        """
        Resolve GitHub dependencies and process any available updates.

        Unresolved dependencies remain available for subsequent resolution methods. Exceptions from individual resolution attempts are reported as warnings.
        """
        resolve = github.Resolve(self.cooldown)
        for description, handler in {
            "release tag commit api": resolve.release_tag_commit_api,
            "release tag commit archive": resolve.release_tag_commit_archive,
            "release tag commit ball": resolve.release_tag_commit_ball,
            "release tag commit git": resolve.release_commit_git,
            "tag commit api": resolve.tag_commit_api,
            "tag commit archive": resolve.tag_commit_archive,
            "tag commit ball": resolve.tag_commit_ball,
            "tag commit git": resolve.tag_commit_git,
            "release tag api": resolve.release_tag_api,
            "release tag asset": resolve.release_tag_asset,
            "release tag archive": resolve.release_tag_archive,
            "release tag ball": resolve.release_tag_ball,
            "release tag git": resolve.release_tag_git,
            "tag api": resolve.tag_api,
            "tag archive": resolve.tag_archive,
            "tag ball": resolve.tag_ball,
            "tag git": resolve.tag_git,
            "commit": resolve.commit,
        }.items():
            for dependency in self.dependencies.copy():
                try:
                    self._handle("github", dependency, handler(dependency))
                except Exception as e:  # ruff:ignore[BLE001]
                    print(f"::warning GitHub {description}::{e}")
            if len(self.dependencies) == 0:
                break

    def gitlab(self) -> None:
        """
        Resolve dependencies using GitLab release and tag information.

        Process archive and Git URLs, publishing dependency updates when applicable and removing handled dependencies
        from tracking. Exceptions from individual resolution or update attempts are caught so processing can continue.
        """
        resolve = gitlab.Resolve(self.cooldown)
        for description, handler in {
            "release tag commit archive": resolve.release_tag_commit_archive,
            "release tag commit git": resolve.release_tag_commit_git,
            "tag commit archive": resolve.tag_commit_archive,
            "tag commit git": resolve.tag_commit_git,
            "release tag archive": resolve.release_tag_archive,
            "release tag git": resolve.release_tag_git,
            "tag archive": resolve.tag_archive,
            "tag git": resolve.tag_git,
        }.items():
            for dependency in self.dependencies.copy():
                try:
                    self._handle("gitlab", dependency, handler(dependency))
                except Exception as e:  # ruff:ignore[BLE001]
                    print(f"::warning GitLab {description}::{e}")
            if len(self.dependencies) == 0:
                break

    def platformio(self) -> None:
        """
        Resolve dependencies using PlatformIO Registry providers.

        Unresolved dependencies remain available for subsequent resolver methods, while resolution errors are reported as warnings.
        """
        resolve = platformio.Resolve(self.cooldown)
        for description, handler in {
            "download": resolve.download,
            "api": resolve.api,
            "package": resolve.package,
            "name": resolve.name,
        }.items():
            for dependency in self.dependencies.copy():
                try:
                    self._handle("registry", dependency, handler(dependency))
                except Exception as e:  # ruff:ignore[BLE001]
                    print(f"::warning PlatformIO Registry {description}::{e}")
            if len(self.dependencies) == 0:
                break

    def sourceforge(self) -> None:
        """
        Resolve SourceForge dependencies and publish available updates through the dependency handler.

        Handled dependencies are removed from tracking. Exceptions from individual resolution or update
        attempts are caught so remaining attempts can continue.
        """
        resolve = sourceforge.Resolve()
        for description, handler in {
            "tag commit ball": resolve.tag_commit_ball,
            "tag commit git": resolve.tag_commit_git,
            "tag commit tree": resolve.tag_commit_tree,
            "tag ball": resolve.tag_ball,
            "tag git": resolve.tag_git,
            "tag tree": resolve.tag_tree,
        }.items():
            for dependency in self.dependencies.copy():
                try:
                    self._handle("sourceforge", dependency, handler(dependency))
                except Exception as e:  # ruff:ignore[BLE001]
                    print(f"::warning SourceForge {description}::{e}")
            if len(self.dependencies) == 0:
                break

    def _handle(self, provider: str, dependency: models.Dependency, result: models.Result | str | None) -> None:
        """
        Process a dependency resolution result and remove handled dependencies from tracking.

        Parameters:
            dependency (models.Dependency): The dependency associated with the result.
            result (models.Result | str | None): An update result, diagnostic message, or no result.
        """
        if isinstance(result, str):
            print(f"::debug::{result}")
        elif isinstance(result, models.Result):
            print(f"::notice file={self.ini!s},line={dependency.line},title=Update available::{result.value}")
            self._bump(provider, dependency, result)
        else:
            return
        self.dependencies.remove(dependency)

    def _bump(self, provider: str, dependency: models.Dependency, result: models.Result) -> None:
        """
        Create and publish a dependency update branch and pull request.

        Parameters:
            dependency (models.Dependency): Dependency entry to update.
            result (models.Result): Update details, including package, versions, replacement value, and pull request body.

        The branch name is lowercased and normalized from the project directory, package, and target version. Characters outside letters, digits, and `/._+-` become hyphens; `.lock` suffixes on path components become `-lock`, case-insensitively.

        The update is skipped when a local branch already uses the generated head or a pull request in any state uses it for the configured base. The open pull request limit counts only `github-actions[bot]` pull requests for that base whose heads start with `dependabot/platformio/`. At or above the limit, an update requires an open bot-authored pull request whose head starts with the normalized directory/package prefix.

        Publishing switches to the new branch, resets the index and working tree to the configured base, and replaces every occurrence of `dependency.value` throughout the configuration file with `result.value`. It commits and pushes the change, creates a pull request, and applies configured labels that exist in the repository. All previously open pull requests for that base with the matching head prefix receive a superseded comment; only those authored by `github-actions[bot]` are closed and have their branches deleted.

        Git, GitHub API, and file operation errors also propagate to the caller.

        Raises:
            ValueError: If the open pull request limit is not an integer when checked.
        """
        root = "dependabot/platformio/"
        path = str(self.ini.parent)
        if path == ".":
            path = ""
        prefix = f"{root}{'' if len(path) == 0 else f'{path}/'}{result.package}"
        version = result.version_to
        for pattern, replacement in [
            (re.compile(r"[^a-zA-Z0-9/._+-]"), "-"),
            (re.compile(r"(?i)\.lock(?=/|$)"), "-lock"),
            (re.compile(r"-+"), "-"),
            (re.compile(r"\.{2,}"), "."),
            (re.compile(r"/\.+"), "/"),
            (re.compile(r"\.+/"), "/"),
            (re.compile(r"/{2,}"), "/"),
        ]:
            prefix = pattern.sub(replacement, prefix)
            version = pattern.sub(replacement, version)
        prefix = f"{prefix.strip('/.-')}-".lower()
        head = f"{prefix}{version.strip('/.-').lower()}"
        if head in self._git.heads:
            return
        repo = self._github.get_repo(self.repository)
        if repo.get_pulls(base=self.ref, head=f"{repo.owner.login}:{head}", state="all").totalCount != 0:
            return
        pulls = repo.get_pulls(base=self.ref, state="open")
        matching = [pr for pr in pulls if pr.head.ref.startswith(prefix)]
        if sum(1 for pr in matching if pr.user.login == "github-actions[bot]") == 0 and sum(
            1 for pr in pulls if pr.head.ref.startswith(root) and pr.user.login == "github-actions[bot]"
        ) >= int(os.getenv(models.Inputs.OPEN_PULL_REQUESTS_LIMIT, models.Defaults.OPEN_PULL_REQUESTS_LIMIT)):
            return
        self._git.head.set_reference(self._git.create_head(head, self.ref))
        self._git.head.reset(index=True, working_tree=True)
        with fileinput.FileInput(self.ini, True, encoding="utf-8") as file:
            for line in file:
                sys.stdout.write(line.replace(dependency.value, result.value))
        self._git.index.add(self.ini)
        self._git.index.commit(f"Bump {result.package} from {result.version_from} to {result.version_to} in /{path}")
        self._git.remote().push(head).raise_if_error()
        pr = repo.create_pull(
            base=self.ref,
            body=f"{result.body}\n\n---\n<sub>Close this PR to ignore this release. [PlatformIO Dependency Updater](https://github.com/VIPnytt/platformio-dependency-updater) will retain this choice.</sub>",
            head=head,
            title=f"Bump {result.package} from {result.version_from} to {result.version_to}{'' if len(path) == 0 else f' in /{path}'}",
        )
        for label in repo.get_labels():
            if label.name in self.labels or label.name == f"platformio:{provider}":
                pr.add_to_labels(label)
        for _pr in matching:
            _pr.create_issue_comment(f"Superseded by #{pr.number}.")
            if _pr.user.login == "github-actions[bot]":
                _pr.edit(state="closed")
                _pr.delete_branch()

    def __del__(self) -> None:
        """Report unresolved dependencies using GitHub Actions error annotations."""
        for dependency in self.dependencies:
            print(
                f"::error file={self.ini!s},line={dependency.line},title=Indeterminate::{dependency.option} = {dependency.value.split(';', 1)[0].rstrip()}"
            )
