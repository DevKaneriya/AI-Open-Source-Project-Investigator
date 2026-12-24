import re
from pathlib import Path
from shutil import rmtree
from tempfile import mkdtemp

from git import Repo


class GitHubService:

    @staticmethod
    def normalize_url(url: str) -> str:
        match = re.fullmatch(
            r"https://(?:www\.)?github\.com/([\w-]+)/([\w.-]+)/?", url.strip(), re.I | re.ASCII,
        )
        if not match:
            raise ValueError("Use a public GitHub URL: https://github.com/owner/repository")
        owner, name = match.groups()
        name = re.sub(r"\.git$", "", name, flags=re.I)
        if not name.strip(".") or len(name) > 100 or len(owner) > 39:
            raise ValueError("Invalid GitHub owner or repository name.")
        return f"https://github.com/{owner}/{name}"

    def clone_repository(self, repository_url: str) -> str:
        """
        Clone a public GitHub repository into a temporary directory.

        Returns:
            str: Path to the cloned repository.
        """

        repository_url = self.normalize_url(repository_url)
        workspace = Path(mkdtemp(prefix="repo_"))
        repository_path = workspace / "repository"

        # Only the latest files are analysed, so skip the history.
        try:
            with Repo.clone_from(
                repository_url, repository_path, depth=1,
                env={"GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never",
                     "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "credential.helper",
                     "GIT_CONFIG_VALUE_0": ""},
            ):
                pass
        except Exception:
            rmtree(workspace, ignore_errors=True)
            raise
        return str(repository_path)
