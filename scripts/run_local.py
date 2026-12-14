import argparse
import os
import subprocess
import sys
from pathlib import Path


def prepare_environment(project: Path) -> Path:
    environment = project / ".venv"
    python = environment / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    if not python.is_file():
        print("Creating the project virtual environment.", flush=True)
        subprocess.run([sys.executable, "-m", "venv", str(environment)], check=True)

    version = subprocess.run(
        [str(python), "-c", "import sys; sys.exit(sys.version_info < (3, 12))"],
        check=False,
    )
    if version.returncode:
        raise RuntimeError("The project .venv needs Python 3.12 or newer. Move it aside and rerun the launcher.")

    requirements = project / "requirements.txt"
    installed = environment / ".telemetry-requirements.txt"
    contents = requirements.read_bytes()
    if installed.is_file() and installed.read_bytes() == contents:
        dependencies = subprocess.run(
            [str(python), "-c", "import fastapi, pydantic, uvicorn"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
        )
        if dependencies.returncode == 0:
            return python

    print("Installing backend dependencies.", flush=True)
    subprocess.run(
        [str(python), "-m", "pip", "--disable-pip-version-check", "install", "-r", str(requirements)],
        check=True,
    )
    installed.write_bytes(contents)
    return python


def main() -> int:
    parser = argparse.ArgumentParser(description="Set up and run the local Satellite Telemetry API.")
    parser.add_argument("--port", type=int, default=8000, help="localhost port (default: 8000)")
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535")
    if sys.version_info < (3, 12):
        parser.exit(1, "Python 3.12 or newer is required. Run this script with a newer Python interpreter.\n")

    project = Path(__file__).resolve().parents[1]
    try:
        python = prepare_environment(project)
    except (OSError, RuntimeError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"Could not set up the backend. {error}\n")

    print(f"Swagger UI will be at http://127.0.0.1:{args.port}/docs. Press Ctrl+C to stop.", flush=True)
    command = [
        str(python), "-m", "uvicorn", "telemetry.main:app",
        "--host", "127.0.0.1", "--port", str(args.port), "--workers", "1",
    ]
    os.chdir(project)
    if os.name != "nt":
        # Keep the launcher's PID so Ctrl+C and SIGTERM reach Uvicorn directly.
        os.execv(command[0], command)
    with subprocess.Popen(command) as server:
        try:
            return server.wait()
        except KeyboardInterrupt:
            return server.wait()


if __name__ == "__main__":
    raise SystemExit(main())
