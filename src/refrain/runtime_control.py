"""Authenticated, local-only transport for resident publication control."""

from __future__ import annotations

import ctypes
import hmac
import io
import json
import logging
import os
import re
import secrets
import shutil
import socket
import stat
import struct
import sys
import time
from collections.abc import Callable, Iterable, Mapping
from contextlib import closing
from datetime import date
from multiprocessing.connection import Client, Connection, Listener
from pathlib import Path
from threading import BoundedSemaphore, Event, Lock, Thread
from typing import Protocol

from PIL import Image, UnidentifiedImageError

from .config import PreparedImageVariantKey
from .display.coordinator import (
    DisplayPublicationCoordinator,
    PublicationOperation,
    PublicationResult,
    PublicationStatus,
    StagedTransientImages,
)
from .geometry import PresentationGeometryError, ResolvedOutputSpecification

_LOG = logging.getLogger(__name__)
_VERSION = 1
_MAX_METADATA = 65536
_MAX_IMAGE_BYTES = 32 * 1024 * 1024
_MAX_TOTAL_BYTES = 192 * 1024 * 1024
_MAX_DESTINATIONS = 64
_MAX_IMAGES = 64
_MAX_WIDTH = 3840
_MAX_HEIGHT = 2400
_MAX_PIXELS = 9_216_000
_MAX_ERROR_CHARS = 1024
_MAX_CONNECTIONS = 2
_AUTH_TIMEOUT = 3.0
_IO_TIMEOUT = 10.0
_MAX_REQUEST_TIME = 60.0


class RuntimeControlError(Exception):
    """Base class for application-facing control errors."""


class RuntimeUnavailable(RuntimeControlError):
    """The resident endpoint is unavailable."""


class RuntimeAuthenticationError(RuntimeControlError):
    """The runtime rejected the credential."""


class RuntimeProtocolError(RuntimeControlError):
    """The peer or request did not satisfy the control protocol."""


class RuntimeUnsupportedProtocol(RuntimeProtocolError):
    """The runtime does not support the requested protocol version."""


class RuntimeUnconfirmed(RuntimeControlError):
    """A submitted publication may have completed but its result was lost."""


class RuntimeAdmissionRejected(RuntimeControlError):
    """An admission guard rejected the request and released its images."""


class _TransientUnsupported(RuntimeControlError):
    pass


class _TransientInvalid(RuntimeControlError):
    pass


class _TransientTargetRejected(RuntimeControlError):
    def __init__(self, status: PublicationStatus) -> None:
        self.status = status


class AdmissionGuard(Protocol):
    def __call__(
        self,
        identity: tuple[int, int],
        images: Mapping[ResolvedOutputSpecification | PreparedImageVariantKey, Image.Image],
        metadata: Mapping[ResolvedOutputSpecification | PreparedImageVariantKey, dict[str, object]] | None = None,
        destination_keys: Mapping[str, ResolvedOutputSpecification | PreparedImageVariantKey] | None = None,
        *,
        expected_date: date | None = None,
        admission_check: Callable[[], bool] | None = None,
    ) -> PublicationOperation: ...


TransientAdmissionGuard = Callable[
    [
        Iterable[str] | str,
        Mapping[str, ResolvedOutputSpecification],
        StagedTransientImages,
    ],
    PublicationOperation,
]
TransientAdmission = Callable[
    [
        Iterable[str] | str,
        Mapping[str, ResolvedOutputSpecification],
        StagedTransientImages,
        TransientAdmissionGuard,
    ],
    PublicationOperation,
]


def _encode(value: object) -> bytes:
    data = json.dumps(value, separators=(",", ":"), ensure_ascii=True).encode("ascii")
    if len(data) > _MAX_METADATA:
        raise RuntimeProtocolError("control metadata exceeds the size limit")
    return data


def _decode(data: bytes) -> dict:
    if len(data) > _MAX_METADATA:
        raise RuntimeProtocolError("control metadata exceeds the size limit")

    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate key")
            result[key] = value
        return result

    try:
        value = json.loads(data.decode("utf-8"), object_pairs_hook=unique)
    except (UnicodeError, ValueError, RecursionError) as error:
        raise RuntimeProtocolError("invalid control metadata") from error
    if not isinstance(value, dict):
        raise RuntimeProtocolError("control metadata must be an object")
    return value


def _spec_to_wire(specification: ResolvedOutputSpecification) -> dict:
    return {"aspect_ratio": specification.aspect_ratio, "size": list(specification.requested_output_size)}


def _spec_from_wire(value: object) -> ResolvedOutputSpecification:
    if not isinstance(value, dict) or set(value) != {"aspect_ratio", "size"}:
        raise RuntimeProtocolError("invalid output specification")
    size = value["size"]
    if not isinstance(size, list) or len(size) != 2 or any(type(n) is not int or n <= 0 for n in size):
        raise RuntimeProtocolError("invalid output dimensions")
    try:
        return ResolvedOutputSpecification(value["aspect_ratio"], tuple(size))
    except (PresentationGeometryError, TypeError) as error:
        raise RuntimeProtocolError("invalid output specification") from error


def _supports_transient_spec(specification: ResolvedOutputSpecification) -> bool:
    width, height = specification.requested_output_size
    return width <= _MAX_WIDTH and height <= _MAX_HEIGHT and width * height <= _MAX_PIXELS


def _send(connection: Connection, value: object) -> None:
    connection.send_bytes(_encode(value))


def _set_socket_timeouts(connection: Connection, seconds: int = int(_IO_TIMEOUT)) -> None:
    if os.name != "nt":
        with socket.fromfd(connection.fileno(), socket.AF_UNIX, socket.SOCK_STREAM) as peer:
            timeout = struct.pack("@ll", seconds, 0)
            peer.setsockopt(socket.SOL_SOCKET, socket.SO_RCVTIMEO, timeout)
            peer.setsockopt(socket.SOL_SOCKET, socket.SO_SNDTIMEO, timeout)


def _receive(
    connection: Connection,
    stop: Event | None = None,
    deadline: float | None = None,
    *,
    wait_timeout: float | None = None,
) -> bytes:
    timeout = _IO_TIMEOUT if wait_timeout is None else wait_timeout
    end = min(time.monotonic() + timeout, deadline or float("inf"))
    while not connection.poll(min(0.1, max(0.0, end - time.monotonic()))):
        if stop is not None and stop.is_set():
            raise RuntimeProtocolError("runtime is stopping")
        if time.monotonic() >= end:
            raise RuntimeProtocolError("control request timed out")
    return connection.recv_bytes(_MAX_METADATA)


def _ensure_connected(connection: Connection) -> None:
    if connection.poll(0):
        # A request has no messages after commit; EOF or extra input forbids admission.
        raise RuntimeProtocolError("unexpected data after request")


class _RequestDeadline:
    """Interrupt incomplete I/O without depending on a peer's message framing."""

    def __init__(self, connection: Connection, *, timeout: float = _MAX_REQUEST_TIME) -> None:
        self._connection = connection
        self._lock = Lock()
        self._finished = Event()
        self._aborted = Event()
        self._authenticated = Event()
        self._deadline = time.monotonic() + timeout
        self._thread = Thread(target=self._watch, name="refrain-control-deadline", daemon=True)
        self._thread.start()

    def authenticated(self) -> None:
        self._authenticated.set()

    def progress(self, timeout: float = _MAX_REQUEST_TIME) -> None:
        with self._lock:
            self._deadline = time.monotonic() + timeout

    def is_set(self) -> bool:
        return self._aborted.is_set()

    def finish(self) -> None:
        with self._lock:
            self._finished.set()
            self._authenticated.set()

    def abort(self, *, expired_only: bool = False) -> None:
        with self._lock:
            if self._finished.is_set() or (expired_only and time.monotonic() < self._deadline):
                return
            self._aborted.set()
            try:
                if os.name == "nt":
                    from ctypes import wintypes

                    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
                    cancel = kernel.CancelIoEx
                    cancel.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
                    cancel.restype = wintypes.BOOL
                    cancel(self._connection.fileno(), None)
                else:
                    with socket.fromfd(self._connection.fileno(), socket.AF_UNIX, socket.SOCK_STREAM) as peer:
                        peer.shutdown(socket.SHUT_RDWR)
            except (OSError, ValueError):
                pass

    def _watch(self) -> None:
        if not self._authenticated.wait(_AUTH_TIMEOUT):
            while not self._finished.is_set():
                self.abort()
                self._finished.wait(0.1)
            return
        while not self._finished.is_set():
            with self._lock:
                remaining = self._deadline - time.monotonic()
            if remaining <= 0:
                self.abort(expired_only=True)
                self._finished.wait(0.1)
            else:
                self._finished.wait(min(remaining, 0.1))


def _validated_address(metadata_path: Path, family: str, address: object) -> str:
    if not isinstance(address, str):
        raise RuntimeProtocolError("invalid runtime endpoint")
    if family == "AF_PIPE":
        valid = re.fullmatch(r"\\\\\.\\pipe\\refrain-[0-9a-f]{32}", address) is not None
    elif address.startswith("\0"):
        valid = sys.platform.startswith("linux") and re.fullmatch("\0refrain-[0-9a-f]{32}", address) is not None
    else:
        path = Path(address)
        valid = (
            path.parent == metadata_path.parent and re.fullmatch(r"refrain-[0-9a-f]{16}\.sock", path.name) is not None
        )
    if not valid:
        raise RuntimeProtocolError("invalid runtime endpoint")
    if family == "AF_UNIX" and not address.startswith("\0"):
        details = os.lstat(address)
        if not stat.S_ISSOCK(details.st_mode) or details.st_uid != os.geteuid():
            raise RuntimeProtocolError("invalid runtime socket")
    return address


def _validate_metadata_directory(path: Path) -> None:
    if os.name == "nt":
        return
    details = path.lstat()
    if not stat.S_ISDIR(details.st_mode) or details.st_uid != os.geteuid() or details.st_mode & 0o022:
        raise RuntimeProtocolError("runtime metadata directory must be owned and not writable by others")


def _wake_listener(address: str) -> None:
    if os.name == "nt":
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        create = kernel.CreateFileW
        create.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            ctypes.c_void_p,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.HANDLE,
        ]
        create.restype = wintypes.HANDLE
        handle = create(address, 0xC0000000, 0, None, 3, 0x40000000, None)
        if handle == wintypes.HANDLE(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel.CloseHandle(handle)
    else:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as wake:
            wake.settimeout(0.2)
            wake.connect(address)


def _private_file(path: Path, data: bytes) -> None:
    """Create metadata atomically with a private DACL on Windows or mode 0600 on Unix."""
    temporary = path.with_name(path.name + "." + secrets.token_hex(8))
    fd = None
    try:
        if os.name == "nt":
            import msvcrt
            from ctypes import wintypes

            class SecurityAttributes(ctypes.Structure):
                _fields_ = [("length", wintypes.DWORD), ("descriptor", ctypes.c_void_p), ("inherit", wintypes.BOOL)]

            advapi = ctypes.WinDLL("advapi32", use_last_error=True)
            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            convert = advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW
            convert.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p]
            convert.restype = wintypes.BOOL
            create = kernel.CreateFileW
            create.argtypes = [
                wintypes.LPCWSTR,
                wintypes.DWORD,
                wintypes.DWORD,
                ctypes.POINTER(SecurityAttributes),
                wintypes.DWORD,
                wintypes.DWORD,
                wintypes.HANDLE,
            ]
            create.restype = wintypes.HANDLE
            descriptor = ctypes.c_void_p()
            if not convert("D:P(A;;FA;;;OW)", 1, ctypes.byref(descriptor), None):
                raise ctypes.WinError(ctypes.get_last_error())
            try:
                attributes = SecurityAttributes(ctypes.sizeof(SecurityAttributes), descriptor, False)
                handle = create(str(temporary), 0x40000000, 0, ctypes.byref(attributes), 1, 0x80, None)
                if handle == wintypes.HANDLE(-1).value:
                    raise ctypes.WinError(ctypes.get_last_error())
                try:
                    fd = msvcrt.open_osfhandle(handle, os.O_WRONLY | os.O_BINARY)
                except BaseException:
                    kernel.CloseHandle(handle)
                    raise
            finally:
                kernel.LocalFree.argtypes = [ctypes.c_void_p]
                kernel.LocalFree(descriptor)
        else:
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(fd, "wb") as file:
            fd = None
            file.write(data)
        os.replace(temporary, path)
    finally:
        if fd is not None:
            os.close(fd)
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


def _bounded_outcome(outcome: tuple[bool | None, str | None]) -> tuple[bool | None, str | None]:
    success, error = outcome
    if error is not None and len(error) > _MAX_ERROR_CHARS:
        suffix = " [truncated]"
        error = error[: _MAX_ERROR_CHARS - len(suffix)] + suffix
    return success, error


def _result_wire(result: PublicationResult) -> dict:
    return {
        "version": _VERSION,
        "status": result.status.value,
        "destinations": {key: _bounded_outcome(value) for key, value in result.destinations.items()},
    }


def _result_from_wire(value: dict) -> PublicationResult:
    try:
        if value.get("version") != _VERSION:
            raise RuntimeUnsupportedProtocol("unsupported runtime-control protocol")
        status = PublicationStatus(value["status"])
        outcomes = value["destinations"]
        if not isinstance(outcomes, dict) or len(outcomes) > _MAX_DESTINATIONS:
            raise ValueError("invalid destinations")
        for key, pair in outcomes.items():
            if (
                not isinstance(key, str)
                or not 1 <= len(key) <= 255
                or not isinstance(pair, list)
                or len(pair) != 2
                or (pair[0] is not None and type(pair[0]) is not bool)
                or (pair[1] is not None and not isinstance(pair[1], str))
            ):
                raise ValueError("invalid outcome")
        return PublicationResult(status, {key: tuple(pair) for key, pair in outcomes.items()})
    except (KeyError, ValueError, TypeError) as error:
        raise RuntimeProtocolError("invalid publication response") from error


def _receive_result(
    connection: Connection, *, terminal: bool = False, initial_response: dict | None = None
) -> PublicationResult:
    def receive() -> dict:
        data = (
            connection.recv_bytes(_MAX_METADATA) if terminal else _receive(connection, wait_timeout=_MAX_REQUEST_TIME)
        )
        return _decode(data)

    response = receive() if initial_response is None else initial_response
    if response.get("status") != "result-stream":
        if response.get("status") == "unsupported-protocol":
            raise RuntimeUnsupportedProtocol("unsupported runtime-control protocol")
        if response.get("status") == "invalid" and "destinations" not in response:
            raise RuntimeProtocolError(response.get("message", "invalid request"))
        return _result_from_wire(response)
    if set(response) != {"version", "status", "result_status"} or response["version"] != _VERSION:
        raise RuntimeProtocolError("invalid publication response")
    try:
        status = PublicationStatus(response["result_status"])
    except (ValueError, TypeError) as error:
        raise RuntimeProtocolError("invalid publication response") from error
    outcomes = {}
    while True:
        record = receive()
        if record == {"version": _VERSION, "status": "result-end"}:
            return PublicationResult(status, outcomes)
        if (
            set(record) != {"version", "status", "identifier", "outcome"}
            or record["version"] != _VERSION
            or record["status"] != "result-destination"
        ):
            raise RuntimeProtocolError("invalid publication response")
        identifier = record["identifier"]
        if not isinstance(identifier, str) or not 1 <= len(identifier) <= 255 or identifier in outcomes:
            raise RuntimeProtocolError("invalid publication response")
        part = _result_from_wire(
            {"version": _VERSION, "status": status.value, "destinations": {identifier: record["outcome"]}}
        )
        outcomes[identifier] = part.destinations[identifier]


class _BoundedImageBuffer(io.BytesIO):
    def write(self, data: bytes) -> int:
        if self.tell() + len(data) > _MAX_IMAGE_BYTES:
            raise RuntimeProtocolError("image exceeds transport limit")
        return super().write(data)


class RuntimeControlServer:
    """Resident listener. The caller must hold installation ownership until close."""

    def __init__(
        self,
        coordinator: DisplayPublicationCoordinator,
        metadata_path: Path,
        refresh: Callable[[AdmissionGuard], PublicationOperation],
        *,
        shutdown_event: Event | None = None,
        transient_admission: TransientAdmission | None = None,
    ) -> None:
        self._coordinator = coordinator
        self._metadata_path = Path(metadata_path)
        self._refresh = refresh
        self._transient_admission = transient_admission
        self._shutdown_event = shutdown_event if shutdown_event is not None else Event()
        self._credential = secrets.token_hex(32)
        self._stop = Event()
        self._slots = BoundedSemaphore(_MAX_CONNECTIONS)
        self._transient_slot = Lock()
        self._staging_path = self._metadata_path.with_name(self._metadata_path.name + ".transient")
        self._lock = Lock()
        self._handlers: set[Thread] = set()
        self._deadlines: set[_RequestDeadline] = set()
        self._listener: Listener | None = None
        self._thread: Thread | None = None
        self._address: str | None = None
        self._metadata: bytes | None = None

    def start(self) -> None:
        if self._listener is not None or self._stop.is_set():
            raise RuntimeControlError("runtime-control listener already started or stopped")
        family = "AF_PIPE" if os.name == "nt" else "AF_UNIX"
        address = (
            rf"\\.\pipe\refrain-{secrets.token_hex(16)}"
            if os.name == "nt"
            else str(self._metadata_path.parent / ("refrain-" + secrets.token_hex(8) + ".sock"))
        )
        if sys.platform.startswith("linux") and len(os.fsencode(address)) >= 104:
            address = "\0refrain-" + secrets.token_hex(16)
        self._address = address
        try:
            self._metadata_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            _validate_metadata_directory(self._metadata_path.parent)
            if self._staging_path.is_symlink():
                self._staging_path.unlink()
            elif self._staging_path.exists():
                shutil.rmtree(self._staging_path)
            self._listener = Listener(address, family=family)
            if os.name != "nt":
                if not address.startswith("\0"):
                    os.chmod(address, 0o600)
                self._remove_stale_socket()
            self._metadata = _encode(
                {"version": _VERSION, "family": family, "address": address, "credential": self._credential}
            )
            _private_file(self._metadata_path, self._metadata)
            self._thread = Thread(target=self._serve, name="refrain-control-listener", daemon=True)
            self._thread.start()
        except (OSError, RuntimeError, ValueError) as error:
            self.close()
            raise RuntimeControlError(f"cannot start runtime-control listener: {error}") from error
        except BaseException:
            self.close()
            raise

    def _remove_stale_socket(self) -> None:
        try:
            with self._metadata_path.open("rb") as file:
                old = _decode(file.read(_MAX_METADATA + 1))
            address = old.get("address")
            if old.get("family") != "AF_UNIX" or not isinstance(address, str):
                return
            path = Path(address)
            if (
                path.parent == self._metadata_path.parent
                and re.fullmatch(r"refrain-[0-9a-f]{16}\.sock", path.name) is not None
                and stat.S_ISSOCK(path.lstat().st_mode)
                and path.lstat().st_uid == os.geteuid()
            ):
                path.unlink()
        except (OSError, ValueError, RuntimeProtocolError):
            pass

    def _serve(self) -> None:
        listener = self._listener
        assert listener is not None
        while not self._stop.is_set():
            try:
                connection = listener.accept()
            except (OSError, EOFError, RuntimeProtocolError):
                if not self._stop.is_set():
                    _LOG.exception("Runtime-control listener failed")
                return
            if self._stop.is_set() or not self._slots.acquire(blocking=False):
                connection.close()
                continue
            try:
                _set_socket_timeouts(connection)
            except OSError:
                connection.close()
                self._slots.release()
                continue
            thread = Thread(target=self._handle, args=(connection,), name="refrain-control-request", daemon=True)
            try:
                with self._lock:
                    if self._stop.is_set():
                        connection.close()
                        self._slots.release()
                        continue
                    self._handlers.add(thread)
                    thread.start()
            except RuntimeError:
                with self._lock:
                    self._handlers.discard(thread)
                self._slots.release()
                connection.close()
                _LOG.exception("Cannot start runtime-control request handler")

    def _handle(self, connection: Connection) -> None:
        from threading import current_thread

        images: StagedTransientImages | None = None
        transient_owned = False
        publication = None
        admitted = None
        deadline = time.monotonic() + _MAX_REQUEST_TIME
        guard = None
        try:
            guard = _RequestDeadline(connection)
            with self._lock:
                self._deadlines.add(guard)
                if self._stop.is_set():
                    return
            auth = _decode(_receive(connection, guard, deadline))
            credential = auth.get("credential")
            if (
                set(auth) != {"credential"}
                or not isinstance(credential, str)
                or not hmac.compare_digest(credential, self._credential)
            ):
                _send(connection, {"version": _VERSION, "status": "authentication-failed"})
                return
            guard.authenticated()
            _send(connection, {"version": _VERSION, "status": "authenticated"})
            request = _decode(_receive(connection, guard, deadline))
            if self._stop.is_set() or guard.is_set():
                raise RuntimeAdmissionRejected("runtime is stopping or request expired")
            if type(request.get("version")) is not int or request["version"] != _VERSION:
                _send(connection, {"version": _VERSION, "status": "unsupported-protocol"})
                return
            operation = request.get("operation")
            if operation == "discover" and set(request) == {"version", "operation"}:

                def send_discovery(message):
                    _send(connection, message)
                    guard.progress()

                for record in self._coordinator.iter_destination_statuses():
                    specification = record["output_specification"]
                    wire_record = {
                        **record,
                        "supports_transient": record["supports_transient"] and _supports_transient_spec(specification),
                        "output_specification": _spec_to_wire(specification),
                    }
                    send_discovery({"version": _VERSION, "status": "destination", "destination": wire_record})
                send_discovery({"version": _VERSION, "status": "succeeded"})
                return
            if operation == "refresh" and set(request) == {"version", "operation"}:
                if self._stop.is_set() or self._shutdown_event.is_set() or guard.is_set():
                    raise RuntimeAdmissionRejected("runtime is stopping or request expired")
                _ensure_connected(connection)

                def admit_refresh(
                    identity: tuple[int, int],
                    images: Mapping[ResolvedOutputSpecification | PreparedImageVariantKey, Image.Image],
                    metadata: (
                        Mapping[ResolvedOutputSpecification | PreparedImageVariantKey, dict[str, object]] | None
                    ) = None,
                    destination_keys: Mapping[str, ResolvedOutputSpecification | PreparedImageVariantKey] | None = None,
                    *,
                    expected_date: date | None = None,
                    admission_check: Callable[[], bool] | None = None,
                ) -> PublicationOperation:
                    with self._lock:
                        if self._stop.is_set() or self._shutdown_event.is_set() or guard.is_set():
                            DisplayPublicationCoordinator._close_images(images)
                            raise RuntimeAdmissionRejected("runtime is stopping or request expired")
                        try:
                            _ensure_connected(connection)
                        except (OSError, EOFError, RuntimeProtocolError) as error:
                            DisplayPublicationCoordinator._close_images(images)
                            raise RuntimeAdmissionRejected("control client disconnected before admission") from error
                        admission_kwargs = {}
                        if expected_date is not None:
                            admission_kwargs["expected_date"] = expected_date
                        if admission_check is not None:
                            admission_kwargs["admission_check"] = admission_check
                        if metadata is not None:
                            if destination_keys is None:
                                return self._coordinator.force_scheduled_publication_with_metadata(
                                    identity,
                                    images,
                                    metadata,
                                    **admission_kwargs,
                                )
                            return self._coordinator.force_scheduled_publication_with_metadata(
                                identity,
                                images,
                                metadata,
                                destination_keys=destination_keys,
                                **admission_kwargs,
                            )
                        if destination_keys is None:
                            return self._coordinator.force_scheduled_publication(
                                identity,
                                images,
                                **admission_kwargs,
                            )
                        return self._coordinator.force_scheduled_publication(
                            identity,
                            images,
                            destination_keys=destination_keys,
                            **admission_kwargs,
                        )

                publication = self._refresh(admit_refresh)
            elif operation == "publish":
                if self._stop.is_set() or self._shutdown_event.is_set() or guard.is_set():
                    raise RuntimeAdmissionRejected("runtime is stopping or request expired")
                if not self._transient_slot.acquire(blocking=False):
                    self._send_publication_response(connection, PublicationResult(PublicationStatus.BUSY, {}))
                    return
                transient_owned = True
                self._staging_path.mkdir(mode=0o700)
                images = StagedTransientImages(self._staging_path)
                target, specifications = self._read_publication(connection, request, deadline, guard, images)
                if self._stop.is_set() or self._shutdown_event.is_set() or guard.is_set():
                    raise RuntimeAdmissionRejected("runtime is stopping or request expired")
                _ensure_connected(connection)

                def admit_transient(
                    selected: Iterable[str] | str,
                    output_specifications: Mapping[str, ResolvedOutputSpecification],
                    supplied_images: StagedTransientImages,
                ) -> PublicationOperation:
                    nonlocal admitted
                    with self._lock:
                        if self._stop.is_set() or self._shutdown_event.is_set() or guard.is_set():
                            DisplayPublicationCoordinator._close_images(supplied_images)
                            raise RuntimeAdmissionRejected("runtime is stopping or request expired")
                        try:
                            _ensure_connected(connection)
                        except (OSError, EOFError, RuntimeProtocolError) as error:
                            DisplayPublicationCoordinator._close_images(supplied_images)
                            raise RuntimeAdmissionRejected("control client disconnected before admission") from error
                        if request.get("all_day", False):
                            admitted = self._coordinator.publish_transient(
                                selected, output_specifications, supplied_images, all_day=True
                            )
                        else:
                            admitted = self._coordinator.publish_transient(
                                selected, output_specifications, supplied_images
                            )
                        return admitted

                if self._transient_admission is None:
                    publication = admit_transient(target, specifications, images)
                else:
                    try:
                        publication = self._transient_admission(target, specifications, images, admit_transient)
                    except Exception:
                        if admitted is None or admitted.result.status not in (
                            PublicationStatus.ACCEPTED,
                            PublicationStatus.SUCCEEDED,
                            PublicationStatus.FAILED,
                            PublicationStatus.UNCONFIRMED,
                        ):
                            raise
                        _LOG.exception("Transient admission callback failed after publication was admitted")
                        publication = admitted
            else:
                raise RuntimeProtocolError("invalid control operation")
            guard.finish()
            initial = publication.result
            if initial.status is PublicationStatus.ACCEPTED:
                try:
                    self._send_publication_response(connection, initial)
                    can_respond = True
                except (OSError, EOFError, RuntimeProtocolError):
                    can_respond = False
                # The coordinator owns admitted work even when this connection closes.
                while True:
                    result = publication.wait(0.1)
                    if result.status is not PublicationStatus.ACCEPTED:
                        if can_respond:
                            self._send_publication_response(connection, result)
                        return
            else:
                self._send_publication_response(connection, initial)
        except _TransientUnsupported:
            try:
                _send(connection, _result_wire(PublicationResult(PublicationStatus.UNSUPPORTED, {})))
            except (OSError, EOFError, RuntimeProtocolError):
                pass
        except _TransientInvalid:
            try:
                _send(connection, _result_wire(PublicationResult(PublicationStatus.INVALID, {})))
            except (OSError, EOFError, RuntimeProtocolError):
                pass
        except _TransientTargetRejected as error:
            try:
                _send(connection, _result_wire(PublicationResult(error.status, {})))
            except (OSError, EOFError, RuntimeProtocolError):
                pass
        except RuntimeAdmissionRejected:
            try:
                _send(connection, _result_wire(PublicationResult(PublicationStatus.STOPPING, {})))
            except (OSError, EOFError, RuntimeProtocolError):
                pass
        except (
            RuntimeProtocolError,
            OSError,
            EOFError,
            ValueError,
            TypeError,
            SyntaxError,
            UnidentifiedImageError,
            Image.DecompressionBombError,
        ) as error:
            try:
                _send(connection, {"version": _VERSION, "status": "invalid", "message": str(error)[:512]})
            except (OSError, EOFError, RuntimeProtocolError):
                pass
        except Exception:
            _LOG.exception("Runtime-control request failed")
            try:
                _send(connection, {"version": _VERSION, "status": "failed", "destinations": {}})
            except (OSError, EOFError, RuntimeProtocolError):
                pass
        finally:
            if guard is not None:
                guard.finish()
                with self._lock:
                    self._deadlines.discard(guard)
            if images is not None:
                # Even a lost acknowledgement must not release files needed by workers.
                pending = admitted if admitted is not None else publication
                if pending is not None:
                    pending.wait_for_release()
                cleanup_reported = False
                while True:
                    try:
                        images.close()
                        break
                    except FileNotFoundError:
                        if not images.directory.exists():
                            break
                        if not cleanup_reported:
                            _LOG.warning("Transient staging changed during cleanup; retrying", exc_info=True)
                    except Exception:
                        if not cleanup_reported:
                            _LOG.warning("Cannot remove transient staging; retrying", exc_info=True)
                    cleanup_reported = True
                    time.sleep(0.25)
            if transient_owned:
                self._transient_slot.release()
            connection.close()
            with self._lock:
                self._handlers.discard(current_thread())
            self._slots.release()

    @staticmethod
    def _send_publication_response(connection: Connection, result: PublicationResult) -> None:
        deadline = _RequestDeadline(connection, timeout=_IO_TIMEOUT)
        deadline.authenticated()
        try:
            if deadline.is_set():
                raise RuntimeProtocolError("control response timed out")
            estimated_size = sum(
                len(key) * 12 + (min(len(value[1]), _MAX_ERROR_CHARS) * 12 if value[1] else 0) + 32
                for key, value in result.destinations.items()
            )
            if len(result.destinations) <= _MAX_DESTINATIONS and estimated_size < _MAX_METADATA - 128:
                _send(connection, _result_wire(result))
            else:
                _send(
                    connection, {"version": _VERSION, "status": "result-stream", "result_status": result.status.value}
                )
                deadline.progress(_IO_TIMEOUT)
                for identifier, outcome in result.destinations.items():
                    _send(
                        connection,
                        {
                            "version": _VERSION,
                            "status": "result-destination",
                            "identifier": identifier,
                            "outcome": _bounded_outcome(outcome),
                        },
                    )
                    deadline.progress(_IO_TIMEOUT)
                _send(connection, {"version": _VERSION, "status": "result-end"})
        finally:
            deadline.finish()

    def _read_publication(
        self,
        connection: Connection,
        request: dict,
        deadline: float,
        guard: _RequestDeadline,
        images: StagedTransientImages,
    ):
        fields = {"version", "operation", "target", "specifications", "images", "associations"}
        preflight = request.get("preflight", False)
        if "associations" not in request:
            raise _TransientInvalid()
        if (
            set(request) - {"preflight", "all_day"} != fields
            or ("preflight" in request and preflight is not True)
            or ("all_day" in request and type(request["all_day"]) is not bool)
        ):
            raise RuntimeProtocolError("invalid publication request")
        target = request["target"]
        if target != "@all" and (
            not isinstance(target, list)
            or not 1 <= len(target) <= _MAX_DESTINATIONS
            or any(not isinstance(item, str) or not item or len(item) > 255 for item in target)
            or len(set(target)) != len(target)
        ):
            raise RuntimeProtocolError("invalid target")
        specifications = request["specifications"]
        if (
            not isinstance(specifications, dict)
            or len(specifications) > _MAX_DESTINATIONS
            or any(not isinstance(k, str) or not k or len(k) > 255 for k in specifications)
        ):
            raise RuntimeProtocolError("invalid destination specifications")
        specifications = {key: _spec_from_wire(value) for key, value in specifications.items()}
        associations = request["associations"]
        if (
            not isinstance(associations, dict)
            or set(associations) != set(specifications)
            or any(
                not isinstance(value, dict)
                or set(value) != {"audience", "image"}
                or value["audience"] not in ("external", "internal")
                or type(value["image"]) is not int
                or value["image"] < 0
                for value in associations.values()
            )
        ):
            raise RuntimeProtocolError("invalid destination image associations")
        selected = None if target == "@all" else set(target)
        current = {}
        for record in self._coordinator.iter_destination_statuses():
            identifier = record["identifier"]
            if (selected is None and record["participating"]) or (selected is not None and identifier in selected):
                current[identifier] = record
                if len(current) > _MAX_DESTINATIONS:
                    raise _TransientInvalid()
        if selected is None:
            selected = set(current)
        if not selected:
            raise _TransientInvalid()
        if selected - current.keys():
            raise _TransientTargetRejected(PublicationStatus.DESTINATION_NOT_FOUND)
        if any(record["withdrawn"] for record in current.values()):
            raise _TransientTargetRejected(PublicationStatus.WITHDRAWN)
        if any(
            not record["supports_transient"] or not _supports_transient_spec(record["output_specification"])
            for record in current.values()
        ):
            raise _TransientUnsupported()
        if set(current) != set(specifications) or any(
            record["audience"] != associations[identifier]["audience"]
            or record["output_specification"] != specifications[identifier]
            for identifier, record in current.items()
        ):
            raise _TransientInvalid()
        if any(not _supports_transient_spec(spec) for spec in specifications.values()):
            raise _TransientUnsupported()
        descriptors = request["images"]
        if not isinstance(descriptors, list) or not 1 <= len(descriptors) <= _MAX_IMAGES:
            raise RuntimeProtocolError("invalid image count")
        parsed = []
        total_bytes = 0
        for descriptor in descriptors:
            if not isinstance(descriptor, dict) or set(descriptor) != {"specification", "encoding", "length"}:
                raise RuntimeProtocolError("invalid image descriptor")
            spec = _spec_from_wire(descriptor["specification"])
            if not _supports_transient_spec(spec):
                raise _TransientUnsupported()
            length = descriptor["length"]
            if descriptor["encoding"] != "png" or type(length) is not int or not 0 < length <= _MAX_IMAGE_BYTES:
                raise RuntimeProtocolError("invalid image encoding or size")
            total_bytes += length
            parsed.append((spec, length))
        if total_bytes > _MAX_TOTAL_BYTES:
            raise RuntimeProtocolError("publication exceeds resource limits")
        if any(
            association["image"] >= len(parsed) or parsed[association["image"]][0] != specifications[identifier]
            for identifier, association in associations.items()
        ) or {association["image"] for association in associations.values()} != set(range(len(parsed))):
            raise RuntimeProtocolError("inconsistent image associations")
        if target != "@all" and set(target) != set(specifications):
            raise RuntimeProtocolError("inconsistent destinations")
        if preflight:
            _send(connection, {"version": _VERSION, "status": "ready"})
        paths = []
        for index, (spec, length) in enumerate(parsed):
            if self._stop.is_set() or self._shutdown_event.is_set() or guard.is_set():
                raise RuntimeAdmissionRejected("runtime is stopping or request expired")
            end = min(time.monotonic() + _IO_TIMEOUT, deadline)
            while not connection.poll(max(0, min(0.1, end - time.monotonic()))):
                if self._stop.is_set() or self._shutdown_event.is_set() or guard.is_set():
                    raise RuntimeAdmissionRejected("runtime is stopping or request expired")
                if time.monotonic() >= end:
                    raise RuntimeProtocolError("image transfer timed out")
            data = connection.recv_bytes(length)
            if len(data) != length:
                raise RuntimeProtocolError("incomplete image payload")
            path = images.directory / f"{index}.png"
            path.write_bytes(data)
            del data
            if self._stop.is_set() or self._shutdown_event.is_set() or guard.is_set():
                raise RuntimeAdmissionRejected("runtime is stopping or request expired")
            with closing(Image.open(path, formats=["PNG"])) as source:
                if (
                    source.format != "PNG"
                    or getattr(source, "n_frames", 1) != 1
                    or source.size != spec.requested_output_size
                    or source.mode != "RGB"
                ):
                    raise RuntimeProtocolError("image must be a single-frame RGB PNG matching the specification")
                with path.open("rb") as encoded:
                    encoded.seek(8)
                    while True:
                        header = encoded.read(8)
                        if len(header) != 8:
                            raise RuntimeProtocolError("PNG has no complete end chunk")
                        length = int.from_bytes(header[:4], "big")
                        if header[4:] == b"IEND":
                            if length != 0 or encoded.read(4) != b"\xaeB`\x82" or encoded.read(1):
                                raise RuntimeProtocolError("PNG has an invalid or incomplete end chunk")
                            break
                        encoded.seek(length + 4, 1)
                source.verify()
            with closing(Image.open(path, formats=["PNG"])) as source:
                source.load()
            if self._stop.is_set() or self._shutdown_event.is_set() or guard.is_set():
                raise RuntimeAdmissionRejected("runtime is stopping or request expired")
            images[spec] = path
            paths.append(path)
        if _decode(_receive(connection, guard, deadline)) != {"commit": True}:
            raise RuntimeProtocolError("incomplete publication request")
        images.destination_paths = {key: paths[value["image"]] for key, value in associations.items()}
        images.audiences = {key: value["audience"] for key, value in associations.items()}
        return target, specifications

    def close(self, *, deadline: float | None = None) -> tuple[Thread, ...]:
        with self._lock:
            self._stop.set()
            deadlines = tuple(self._deadlines)
        for guard in deadlines:
            guard.abort()
        listener = self._listener
        if listener is not None:
            # Wake the blocking accept before closing, including on Windows named pipes.
            try:
                if self._address is not None:
                    _wake_listener(self._address)
            except OSError:
                pass
            try:
                listener.close()
            except OSError:
                _LOG.exception("Cannot close runtime-control listener")
            self._listener = None
        if self._thread is not None and self._thread.ident is not None:
            timeout = 2.0 if deadline is None else max(0.0, min(2.0, deadline - time.monotonic()))
            self._thread.join(timeout=timeout)
        if self._metadata is not None:
            try:
                with self._metadata_path.open("rb") as file:
                    same = file.read(_MAX_METADATA + 1) == self._metadata
                if same:
                    self._metadata_path.unlink()
            except FileNotFoundError:
                pass
            except OSError:
                _LOG.exception("Cannot remove runtime-control metadata")
        if self._address is not None and os.name != "nt" and not self._address.startswith("\0"):
            try:
                Path(self._address).unlink()
            except FileNotFoundError:
                pass
            except OSError:
                _LOG.exception("Cannot remove runtime-control socket")
        with self._lock:
            pending = [thread for thread in self._handlers if thread.is_alive()]
        if self._thread is not None and self._thread.is_alive():
            pending.append(self._thread)
        return tuple(pending)


class RuntimeControlClient:
    """One-shot local client; publication results are never automatically replayed."""

    def __init__(self, metadata_path: Path) -> None:
        self._metadata_path = Path(metadata_path)

    def _connect(self) -> Connection:
        connection = None
        try:
            _validate_metadata_directory(self._metadata_path.parent)
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
            fd = os.open(self._metadata_path, flags)
            with os.fdopen(fd, "rb") as file:
                details = os.fstat(file.fileno())
                if not stat.S_ISREG(details.st_mode) or (
                    os.name != "nt" and (details.st_uid != os.geteuid() or details.st_mode & 0o077)
                ):
                    raise RuntimeProtocolError("runtime metadata is not private")
                metadata = _decode(file.read(_MAX_METADATA + 1))
            if set(metadata) != {"version", "family", "address", "credential"}:
                raise RuntimeProtocolError("invalid runtime metadata")
            if type(metadata["version"]) is not int or metadata["version"] != _VERSION:
                raise RuntimeUnsupportedProtocol("unsupported runtime-control protocol")
            family = "AF_PIPE" if os.name == "nt" else "AF_UNIX"
            if metadata["family"] != family:
                raise RuntimeProtocolError("invalid runtime endpoint")
            address = _validated_address(self._metadata_path, family, metadata["address"])
            if (
                not isinstance(metadata["credential"], str)
                or re.fullmatch(r"[0-9a-f]{64}", metadata["credential"]) is None
            ):
                raise RuntimeProtocolError("invalid runtime credential")
            connection = Client(address, family=family)
            _set_socket_timeouts(connection)
        except (OSError, EOFError, ValueError) as error:
            if connection is not None:
                connection.close()
            raise RuntimeUnavailable("No resident Refrain runtime is available; start Refrain and retry.") from error
        try:
            _send(connection, {"credential": metadata["credential"]})
            response = _decode(_receive(connection))
            if response.get("status") == "authentication-failed":
                raise RuntimeAuthenticationError("runtime-control authentication failed")
            if response != {"version": _VERSION, "status": "authenticated"}:
                raise RuntimeProtocolError("invalid authentication response")
            return connection
        except (OSError, EOFError) as error:
            connection.close()
            raise RuntimeUnavailable("resident runtime connection lost") from error
        except BaseException:
            connection.close()
            raise

    def discover(self) -> tuple[dict[str, object], ...]:
        result = []
        try:
            with self._connect() as connection:
                _send(connection, {"version": _VERSION, "operation": "discover"})
                while True:
                    response = _decode(_receive(connection))
                    if response.get("version") != _VERSION:
                        raise RuntimeUnsupportedProtocol("unsupported runtime-control protocol")
                    if response == {"version": _VERSION, "status": "succeeded"}:
                        break
                    if set(response) != {"version", "status", "destination"} or response["status"] != "destination":
                        raise RuntimeProtocolError("invalid discovery response")
                    record = response["destination"]
                    if (
                        not isinstance(record, dict)
                        or set(record)
                        != {
                            "identifier",
                            "audience",
                            "output_specification",
                            "supports_transient",
                            "participating",
                            "withdrawn",
                            "available",
                            "publication_accepted",
                        }
                        or not isinstance(record["identifier"], str)
                        or not 1 <= len(record["identifier"]) <= 255
                        or record["audience"] not in ("external", "internal")
                        or not (type(record["available"]) is bool or record["available"] == "unknown")
                        or any(
                            type(record[key]) is not bool
                            for key in (
                                "supports_transient",
                                "participating",
                                "withdrawn",
                                "publication_accepted",
                            )
                        )
                    ):
                        raise RuntimeProtocolError("invalid destination record")
                    result.append({**record, "output_specification": _spec_from_wire(record["output_specification"])})
        except (OSError, EOFError) as error:
            raise RuntimeUnavailable("resident runtime connection lost") from error
        return tuple(result)

    def refresh(self, on_accepted: Callable[[], object] | None = None) -> PublicationResult:
        return self._publish({"version": _VERSION, "operation": "refresh"}, (), on_accepted)

    def publish_transient(
        self,
        destinations: str | list[str] | tuple[str, ...],
        specifications: Mapping[str, ResolvedOutputSpecification],
        images: Mapping[ResolvedOutputSpecification | str, Image.Image],
        on_accepted: Callable[[], object] | None = None,
        *,
        audiences: Mapping[str, str] | None = None,
        all_day: bool = False,
    ) -> PublicationResult:
        if type(all_day) is not bool:
            raise RuntimeProtocolError("all_day must be a boolean")
        target = (
            destinations
            if destinations == "@all"
            else [destinations] if isinstance(destinations, str) else list(destinations)
        )
        if any(not _supports_transient_spec(spec) for spec in specifications.values()):
            return PublicationResult(PublicationStatus.UNSUPPORTED, {})
        if (
            not isinstance(audiences, Mapping)
            or set(audiences) != set(specifications)
            or any(audience not in ("external", "internal") for audience in audiences.values())
        ):
            raise RuntimeProtocolError("destination audiences are required for transient publication")
        by_destination = set(images) == set(specifications)
        if not by_destination and set(images) != set(specifications.values()):
            raise RuntimeProtocolError("invalid destination image associations")
        associations = {}
        variants = []
        seen = {}
        for identifier, specification in specifications.items():
            image = images[identifier if by_destination else specification]
            variant = (id(image), specification)
            if variant not in seen:
                seen[variant] = len(variants)
                variants.append((specification, image))
            associations[identifier] = {"audience": audiences[identifier], "image": seen[variant]}
        payloads = []
        descriptors = []
        total_bytes = 0
        if len(variants) > _MAX_IMAGES:
            raise RuntimeProtocolError("too many images")
        for spec, image in variants:
            _spec_from_wire(_spec_to_wire(spec))
            if not isinstance(image, Image.Image) or image.mode != "RGB" or image.size != spec.requested_output_size:
                raise RuntimeProtocolError("image must be RGB and match the specification")
            with _BoundedImageBuffer() as buffer:
                image.save(buffer, format="PNG")
                data = buffer.getvalue()
            if len(data) > _MAX_IMAGE_BYTES:
                raise RuntimeProtocolError("image exceeds transport limit")
            total_bytes += len(data)
            if total_bytes > _MAX_TOTAL_BYTES:
                raise RuntimeProtocolError("images exceed transport limit")
            payloads.append(data)
            descriptors.append({"specification": _spec_to_wire(spec), "encoding": "png", "length": len(data)})
        request = {
            "version": _VERSION,
            "operation": "publish",
            "preflight": True,
            "target": target,
            "specifications": {key: _spec_to_wire(spec) for key, spec in specifications.items()},
            "images": descriptors,
            "associations": associations,
            "all_day": all_day,
        }
        return self._publish(request, payloads, on_accepted)

    def _publish(self, request: dict, payloads, on_accepted) -> PublicationResult:
        connection = self._connect()
        submitted = False
        try:
            if request["operation"] == "refresh":
                submitted = True
            _send(connection, request)
            if request["operation"] == "publish":
                response = _decode(_receive(connection, wait_timeout=_MAX_REQUEST_TIME))
                if response != {"version": _VERSION, "status": "ready"}:
                    result = _receive_result(connection, initial_response=response)
                    if result.status is PublicationStatus.ACCEPTED:
                        raise RuntimeProtocolError("publication accepted before image transfer")
                    return result
            for payload in payloads:
                connection.send_bytes(payload)
            # After this point, loss cannot establish whether admission occurred.
            submitted = True
            if request["operation"] == "publish":
                _send(connection, {"commit": True})
            result = _receive_result(connection)
            if result.status is not PublicationStatus.ACCEPTED:
                return result
            if on_accepted is not None:
                on_accepted()
            # Publication may take arbitrarily long; do not time out an accepted operation.
            _set_socket_timeouts(connection, 0)
            try:
                terminal = _receive_result(connection, terminal=True)
                if terminal.status is PublicationStatus.ACCEPTED:
                    raise RuntimeProtocolError("nonterminal publication response")
            except RuntimeProtocolError as error:
                raise RuntimeUnconfirmed("publication outcome is unconfirmed; do not automatically retry") from error
            return terminal
        except (OSError, EOFError) as error:
            if submitted:
                raise RuntimeUnconfirmed("publication outcome is unconfirmed; do not automatically retry") from error
            raise RuntimeUnavailable("resident runtime connection lost before submission") from error
        except RuntimeProtocolError as error:
            if submitted and str(error) == "control request timed out":
                raise RuntimeUnconfirmed("publication outcome is unconfirmed; do not automatically retry") from error
            raise
        finally:
            connection.close()
