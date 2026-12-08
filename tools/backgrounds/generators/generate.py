"""Run a background generator and preview its background package."""

import argparse
import itertools
import shutil
import subprocess
import sys
from pathlib import Path

PROFILES = {
    "default": ("--render-as", "@default"),
    "reduced": ("--aspect", "4:3", "--resolution", "1600", "1200"),
    "spectra6": ("--render-as", "@spectra6"),
}


def reserve_preview_path(background_dir: Path, profile: str) -> Path:
    """Claim the first free preview filename without overwriting an existing entry."""
    stem = f"preview_{profile}"
    for number in itertools.count():
        suffix = f"({number})" if number else ""
        path = background_dir / f"{stem}{suffix}.png"
        try:
            path.touch(exist_ok=False)
        except PermissionError:
            # Windows can report an existing directory as access denied.
            if not path.exists(follow_symlinks=False):
                raise
            continue
        except FileExistsError:
            continue
        return path


def run_command(command: list[str], label: str, launch_hint: str, *, cwd: Path | None = None) -> None:
    """Run one command and report which step failed."""
    try:
        subprocess.run(command, cwd=cwd, check=True)
    except subprocess.CalledProcessError as error:
        raise RuntimeError(f"{label} exited with status {error.returncode}.") from error
    except OSError as error:
        raise RuntimeError(f"Could not launch {label}. {launch_hint} ({error})") from error


def render_preview(viewer: str, manifest: Path, profile: str, *, export: bool, show: bool) -> None:
    """Export or display a single render of the requested profile."""
    command = [viewer, "--background-file", str(manifest), *PROFILES[profile]]
    output = reserve_preview_path(manifest.parent, profile) if export else None
    if output is not None:
        command.extend(("--output", str(output)))
    if show:
        command.append("--window")

    try:
        run_command(command, f"refrain-viewer ({profile})", "Check that Refrain is installed and available on PATH.")
    finally:
        # Discard only our empty reservation. The viewer may export successfully before window display fails.
        if output is not None:
            try:
                if output.stat().st_size == 0:
                    output.unlink()
            except FileNotFoundError:
                pass


def main() -> int:
    """Generate and preview the requested background."""
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("background_name", metavar="background-name", help="background directory name")
    generation = parser.add_mutually_exclusive_group()
    generation.add_argument("--yaml", action="store_true", help="ask the background generator to write background.yaml")
    generation.add_argument("--no-generate", action="store_true", help="use the existing background package")
    parser.add_argument("--preview", action="store_true", help="export PNG previews for all profiles")
    parser.add_argument("--show", choices=PROFILES, help="open a preview window")
    args = parser.parse_args()

    root = Path(__file__).resolve().parent
    name = args.background_name
    if name in ("", ".", "..") or any(character in name for character in "/\\:"):
        parser.error("background-name must be the name of an immediate child directory.")

    try:
        background_dir = root / name
        if not background_dir.is_dir() or background_dir.resolve().parent != root:
            raise RuntimeError(f"No immediate background directory named {name!r} under {root}.")

        if not args.no_generate:
            child = background_dir / "generate.py"
            if not child.is_file():
                raise RuntimeError(
                    f"Missing {child}. Add the background generator or use --no-generate "
                    "with an existing background.yaml."
                )
            command = [sys.executable, str(child)]
            if args.yaml:
                command.append("--yaml")
            run_command(
                command,
                f"background generator for {name!r}",
                "Check the Python executable and generator.",
                cwd=background_dir,
            )

        manifest = background_dir / "background.yaml"
        if not manifest.is_file():
            raise RuntimeError(f"Missing {manifest}. Run with --yaml (without --no-generate) to create it.")

        viewer = shutil.which("refrain-viewer")
        if viewer is None:
            raise RuntimeError("Could not find refrain-viewer on PATH. Install Refrain or activate its environment.")

        show = args.show
        if args.preview:
            for profile in PROFILES:
                if profile != show:
                    render_preview(viewer, manifest, profile, export=True, show=False)
        else:
            show = show or "default"

        if show is not None:
            render_preview(viewer, manifest, show, export=args.preview, show=True)
    except (OSError, RuntimeError) as error:
        print(f"{parser.prog}: error: {error}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    sys.exit(main())
