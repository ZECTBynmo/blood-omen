"""Import the public library from a disposable local Git tag in a separate project."""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile


ROOT = Path(__file__).resolve().parents[1]
CAPS = "Clock,Fs,Net,Process,Random,Scheduler"


def main():
    blood = shutil.which(os.environ.get("BLOOD", "blood"))
    if not blood:
        raise SystemExit("Blood compiler not found")
    with tempfile.TemporaryDirectory(prefix="omen-package-") as folder:
        repo = Path(folder) / "origin"
        app = Path(folder) / "consumer"
        repo.mkdir()
        for name in ("omen", "relay"):
            shutil.copytree(ROOT / name, repo / name)
        for name in ("workspace.blood", "package.lock", "LICENSE"):
            shutil.copyfile(ROOT / name, repo / name)
        shutil.copytree(ROOT / "tests/consumer", app)

        def git(*args):
            subprocess.run(["git", "-c", "user.name=Fixture", "-c", "user.email=test@example.invalid",
                            "-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false",
                            "-c", "core.hooksPath=/dev/null", *args], cwd=repo, check=True)

        git("init", "-q")
        git("add", ".")
        git("commit", "-qm", "Package fixture")
        git("tag", "v0.1.0")
        subprocess.run([blood, "pkg", "add", repo.as_uri(), "--tag=v0.1.0", "--path=omen",
                        f"--caps={CAPS}"], cwd=app, check=True)
        subprocess.run([blood, "pkg", "fetch", "--frozen"], cwd=app, check=True)
        subprocess.run([blood, "build", "consumer.main", "--opt", "3", "-o", "demo"],
                       cwd=app, check=True)
        subprocess.run([app / "demo"], cwd=app, check=True, timeout=15)


if __name__ == "__main__":
    main()
