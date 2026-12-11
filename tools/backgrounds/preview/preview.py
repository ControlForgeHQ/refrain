"""Watch the current directory and export Refrain previews for raw PNG backgrounds.

Run with Python 3.13+ in an environment with refrain-viewer on PATH:
    python /path/to/tools/backgrounds/preview/preview.py

Existing, new and modified PNGs are processed nonrecursively. Each source is
copied into a temporary single-layer background package using centered cover.
The completed folder retains background.yaml and the original PNG filename,
alongside <stem>-preview-default/reduced/spectra6.png exports.
The background ID is the exact filename stem, which must be a valid Refrain
identifier (ASCII letters/digits/hyphens/underscores, starting with a letter or
digit; 'none' is reserved). Invalid stems are reported as per-file failures.
The viewer performs all image validation, composition and color conversion.
No application configuration or resident Refrain process is needed.
The YAML and viewer commands are printed before rendering. With --show, close
the Spectra 6 preview window to finish that file and resume watching.

Copies settle for one second before processing. This is a polling heuristic,
not proof that a writer has closed the file. A failed version is reported once;
modify/replace the file or restart the watcher to retry it. Source deletions
leave previews intact. Ctrl+C stops the watcher and its active viewer process.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import shlex
import shutil
import stat
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

LOGGER = logging.getLogger(__name__)
POLL_INTERVAL_SECONDS = 0.5
STABILITY_SECONDS = 1.0
PROFILES = {
    "default": ("--render-as", "@default"),
    "reduced": ("--aspect", "4:3", "--resolution", "1600", "1200"),
    "spectra6": ("--render-as", "@spectra6"),
}
FileState = tuple[int, int, int, int]


class SourceChanged(Exception):
    """The source needs another settling interval before it can be previewed."""


@dataclass
class Observation:
    """Track one source version and whether it has already been attempted."""

    state: FileState
    stable_since: float
    attempted: bool = False


def redirected(info: os.stat_result) -> bool:
    """Recognize links and Windows reparse points without following them."""
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    )


def file_state(path: Path) -> FileState:
    """Read a regular source's identity and change indicators."""
    info = path.lstat()
    if redirected(info) or not stat.S_ISREG(info.st_mode):
        raise OSError(f"Expected a regular file without redirection: {path}")
    return info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_ino


def scan_pngs(directory: Path) -> dict[Path, FileState]:
    """Enumerate only immediate regular PNG files; isolate disappearing entries."""
    result = {}
    for path in sorted(directory.iterdir()):
        if path.suffix.lower() != ".png":
            continue
        try:
            info = path.lstat()
            if redirected(info) or not stat.S_ISREG(info.st_mode):
                continue
            result[path] = file_state(path)
        except FileNotFoundError:
            continue
        except OSError as error:
            LOGGER.warning("Cannot inspect %s: %s", path.name, error)
    return result


def run_viewer(command: list[str]) -> None:
    """Run one export, reaping the child even when Ctrl+C interrupts a render."""
    # Only the watcher handles terminal Ctrl+C; it then stops and reaps the
    # viewer, avoiding an unrelated child traceback or an orphaned export.
    with subprocess.Popen(
        command,
        creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
        start_new_session=os.name != "nt",
    ) as process:
        try:
            status = process.wait()
        except KeyboardInterrupt:
            if process.poll() is None:
                process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
            raise
    if status:
        raise RuntimeError(f"refrain-viewer exited with status {status}: {subprocess.list2cmdline(command)}")


def preview_directory(source: Path) -> Path:
    """Create the source's output directory without following redirected objects."""
    if source.stem in ("", ".", ".."):
        raise ValueError(f"Cannot use {source.name!r} as a preview directory name")
    directory = source.parent / source.stem
    directory.mkdir(exist_ok=True)
    info = directory.lstat()
    if redirected(info) or not stat.S_ISDIR(info.st_mode):
        raise OSError(f"Expected an output directory without redirection: {directory}")
    return directory


def background_manifest(image_name: str) -> str:
    """Use the exact filename stem as a valid, string-valued background ID."""
    identifier = Path(image_name).stem
    if identifier == "none" or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", identifier) is None:
        raise ValueError(
            f"Filename stem {identifier!r} is not a valid Refrain background ID. "
            "Rename the PNG using ASCII letters, digits, hyphens and underscores, "
            "starting with a letter or digit; 'none' is reserved"
        )
    image = json.dumps(image_name, ensure_ascii=False)
    # YAML treats these Unicode characters as line breaks even inside quotes.
    for character in ("\u0085", "\u2028", "\u2029"):
        image = image.replace(character, f"\\u{ord(character):04x}")
    return f"format: 1\nid: {json.dumps(identifier)}\nlayers:\n  - image: {image}\n    method: cover\n"


def generate_previews(source: Path, expected: FileState, viewer: str, *, show: bool = False) -> None:
    """Render a stable snapshot and replace each output only after all exports succeed."""
    if file_state(source) != expected:
        raise SourceChanged
    manifest_text = background_manifest(source.name)
    directory = preview_directory(source)
    # Staging beneath the output directory keeps replacements on one filesystem.
    with TemporaryDirectory(prefix=".refrain-preview-", dir=directory) as temporary:
        package = Path(temporary)
        staged_source = package / source.name
        shutil.copyfile(source, staged_source)
        if file_state(source) != expected or staged_source.stat().st_size != expected[0]:
            raise SourceChanged
        manifest = package / "background.yaml"
        manifest.write_text(manifest_text, encoding="utf-8")
        print(f"\n{source.name}: background.yaml\n{manifest_text}", end="", flush=True)
        outputs = [(staged_source, directory / source.name), (manifest, directory / "background.yaml")]
        for profile, arguments in PROFILES.items():
            output = directory / f"{source.stem}-preview-{profile}.png"
            staged_output = package / output.name
            LOGGER.info("Rendering %s (%s)", source.name, profile)
            command = [viewer, "--background-file", str(manifest), *arguments, "--output", str(staged_output)]
            if show and profile == "spectra6":
                command.append("--window")
            command_line = subprocess.list2cmdline(command) if os.name == "nt" else shlex.join(command)
            print(f"$ {command_line}", flush=True)
            run_viewer(command)
            if not staged_output.is_file() or staged_output.stat().st_size == 0:
                raise RuntimeError(f"refrain-viewer did not create a nonempty {profile} preview")
            outputs.append((staged_output, output))
        if file_state(source) != expected:
            raise SourceChanged
        # Validate all targets before replacing any. The five replacements are
        # individually atomic; an OS failure mid-install can leave mixed versions.
        for _, output in outputs:
            if output.exists(follow_symlinks=False):
                info = output.lstat()
                if redirected(info) or not stat.S_ISREG(info.st_mode):
                    raise OSError(f"Expected a regular output file without redirection: {output}")
        for staged_output, output in outputs:
            staged_output.replace(output)
            LOGGER.info("Created %s", output)


def watch(directory: Path, viewer: str, *, show: bool = False) -> None:
    """Poll sources, debounce changes and attempt each stable version once."""
    observed: dict[Path, Observation] = {}
    blocked: set[Path] = set()
    LOGGER.info("Watching %s (PNG files only, nonrecursive). Press Ctrl+C to stop.", directory)
    while True:
        current = scan_pngs(directory)
        now = time.monotonic()
        for path in observed.keys() - current.keys():
            del observed[path]
        # Names differing only in extension case can share a stem on Linux.
        # Refuse both rather than letting enumeration order choose their output.
        owners: dict[Path, list[Path]] = {}
        for path in current:
            owners.setdefault(path.parent / path.stem, []).append(path)
        conflicts = {path for paths in owners.values() if len(paths) > 1 for path in paths}
        for path in conflicts - blocked:
            LOGGER.error("Conflicting PNG filenames share the output directory for %s; rename one.", path.name)
        for path in blocked - conflicts:
            observed.pop(path, None)
        blocked = conflicts
        for path, state in current.items():
            if path in blocked:
                continue
            previous = observed.get(path)
            if previous is None or previous.state != state:
                observed[path] = Observation(state, now)
                continue
            if previous.attempted or now - previous.stable_since < STABILITY_SECONDS:
                continue
            previous.attempted = True
            try:
                generate_previews(path, state, viewer, show=show)
            except SourceChanged:
                observed.pop(path, None)
                LOGGER.info("%s changed during processing; waiting for it to settle.", path.name)
            except (OSError, RuntimeError, ValueError) as error:
                LOGGER.error("Preview failed for %s: %s. Modify/replace it or restart to retry.", path.name, error)
        time.sleep(POLL_INTERVAL_SECONDS)


def main() -> int:
    """Resolve the installed viewer and watch the launch directory until interrupted."""
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--show", action="store_true", help="open the Spectra 6 preview window; close it to continue")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    viewer = shutil.which("refrain-viewer")
    if viewer is None:
        LOGGER.error("Cannot find refrain-viewer on PATH. Install Refrain or activate its environment.")
        return 1
    try:
        watch(Path.cwd().resolve(), viewer, show=args.show)
    except KeyboardInterrupt:
        LOGGER.info("Stopped.")
        return 0
    except OSError as error:
        LOGGER.error("Cannot watch the current directory: %s", error)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
