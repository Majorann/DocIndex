#!/usr/bin/env python3
"""Run one DocIndex parser in a resource-bounded subprocess.

The public entry point is :func:`parse_document_isolated`.  The same file is
also the child-process executable; keeping the protocol here avoids adding a
package or another runtime dependency.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import traceback
from pathlib import Path
from typing import Any


class ParserWorkerError(Exception):
    """The isolated parser failed or its process could not be controlled."""


class UnsupportedWorkerError(ParserWorkerError):
    """The isolated parser reported an unsupported document type."""


def _create_windows_job(memory_limit_bytes: int | None) -> Any:
    """Create a parent-owned kill-on-close Job with an optional memory limit."""
    import ctypes
    from ctypes import wintypes

    class IO_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_ulonglong),
            ("WriteOperationCount", ctypes.c_ulonglong),
            ("OtherOperationCount", ctypes.c_ulonglong),
            ("ReadTransferCount", ctypes.c_ulonglong),
            ("WriteTransferCount", ctypes.c_ulonglong),
            ("OtherTransferCount", ctypes.c_ulonglong),
        ]

    class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_longlong),
            ("PerJobUserTimeLimit", ctypes.c_longlong),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
            ("IoInfo", IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    kernel32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    kernel32.SetInformationJobObject.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    job = kernel32.CreateJobObjectW(None, None)
    if not job:
        raise OSError(ctypes.get_last_error(), "CreateJobObjectW failed")
    limits = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
    limits.BasicLimitInformation.LimitFlags = 0x00002000  # KILL_ON_JOB_CLOSE
    if memory_limit_bytes is not None:
        limits.BasicLimitInformation.LimitFlags |= 0x00000100 | 0x00000200  # PROCESS_MEMORY | JOB_MEMORY
        limits.ProcessMemoryLimit = memory_limit_bytes
        limits.JobMemoryLimit = memory_limit_bytes
    if not kernel32.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
        error = ctypes.get_last_error()
        kernel32.CloseHandle(job)
        raise OSError(error, "SetInformationJobObject failed")
    return job


def _assign_windows_job(job: Any, process_id: int) -> None:
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    process_handle = kernel32.OpenProcess(0x0100 | 0x0001, False, process_id)  # SET_QUOTA | TERMINATE
    if not process_handle:
        raise OSError(ctypes.get_last_error(), "OpenProcess failed")
    try:
        if not kernel32.AssignProcessToJobObject(job, process_handle):
            raise OSError(ctypes.get_last_error(), "AssignProcessToJobObject failed")
    finally:
        kernel32.CloseHandle(process_handle)


def _close_windows_handle(handle: Any) -> None:
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.CloseHandle(handle)


def _apply_resource_limits(memory_limit_bytes: int | None) -> Any:
    if os.name != "nt" and memory_limit_bytes is not None:
        import resource

        soft, hard = resource.getrlimit(resource.RLIMIT_AS)
        requested = memory_limit_bytes if hard == resource.RLIM_INFINITY else min(memory_limit_bytes, hard)
        resource.setrlimit(resource.RLIMIT_AS, (requested, requested))
    return None


def _terminate_process_tree(process: subprocess.Popen[bytes]) -> None:
    if os.name == "nt":
        if process.poll() is None:
            try:
                process.terminate()
                process.wait(timeout=2)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    process.kill()
                except OSError:
                    pass
    else:
        # Signal the process group even if the leader has already exited: parser
        # libraries may leave descendants behind.
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except OSError:
            pass
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except OSError:
            pass
    try:
        if process.poll() is None:
            process.kill()
        process.wait(timeout=2)
    except (OSError, subprocess.TimeoutExpired):
        pass


def parse_document_isolated(
    path: Path,
    extension: str,
    config: dict[str, Any],
    *,
    timeout_seconds: float,
    memory_limit_bytes: int | None = None,
    review: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Parse a document in a subprocess and return its serialized fields."""
    if timeout_seconds <= 0:
        raise ValueError("timeout_seconds must be positive")
    if memory_limit_bytes is not None and memory_limit_bytes <= 0:
        raise ValueError("memory_limit_bytes must be positive")

    with tempfile.TemporaryDirectory(prefix="doc-index-parser-") as temp_dir:
        temp = Path(temp_dir)
        request_path = temp / "request.json"
        result_path = temp / "result.json"
        request_path.write_text(
            json.dumps(
                {"path": str(Path(path).resolve()), "extension": extension, "config": config, "review": review},
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        ready_path = temp / "ready"
        command = [
            sys.executable,
            "-B",
            str(Path(__file__).resolve()),
            "--worker",
            str(request_path),
            str(result_path),
            "--ready-file",
            str(ready_path),
        ]
        if memory_limit_bytes is not None:
            command.extend(["--memory-limit-bytes", str(memory_limit_bytes)])
        creationflags = (
            subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        )
        job = _create_windows_job(memory_limit_bytes) if os.name == "nt" else None
        try:
            try:
                process = subprocess.Popen(
                    command,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=creationflags,
                    start_new_session=os.name != "nt",
                )
                if job is not None:
                    _assign_windows_job(job, process.pid)
                ready_path.write_bytes(b"")
            except BaseException:
                if "process" in locals():
                    _terminate_process_tree(process)
                raise
            try:
                process.wait(timeout=timeout_seconds)
            except subprocess.TimeoutExpired as exc:
                _terminate_process_tree(process)
                raise ParserWorkerError(f"parser timed out after {timeout_seconds:g} seconds") from exc
            except BaseException:
                _terminate_process_tree(process)
                raise
            finally:
                if os.name != "nt":
                    _terminate_process_tree(process)

            if not result_path.exists():
                raise ParserWorkerError(f"parser worker exited with code {process.returncode} without a result")
            max_result_bytes = max(1_048_576, 3 * int(config.get("max_text_bytes", 100_000_000)) + 16_777_216)
            try:
                with result_path.open("rb") as result_file:
                    payload = result_file.read(max_result_bytes + 1)
                if len(payload) > max_result_bytes:
                    raise ParserWorkerError("parser worker result exceeds the protocol size limit")
                result = json.loads(payload)
            except (OSError, json.JSONDecodeError) as exc:
                raise ParserWorkerError("parser worker returned an invalid result") from exc
            if not result.get("ok"):
                message = str(result.get("message", "parser worker failed"))
                if result.get("error_type") == "UnsupportedParser":
                    raise UnsupportedWorkerError(message)
                raise ParserWorkerError(message)
            return result
        finally:
            if job is not None:
                _close_windows_handle(job)


def _write_result(path: Path, value: dict[str, Any]) -> None:
    pending = path.with_suffix(".pending")
    pending.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
    os.replace(pending, path)


def _worker(request_path: Path, result_path: Path, ready_path: Path, memory_limit_bytes: int | None) -> int:
    try:
        deadline = time.monotonic() + 10
        while not ready_path.exists():
            if time.monotonic() >= deadline:
                raise TimeoutError("parser worker setup handshake timed out")
            time.sleep(0.02)
        _apply_resource_limits(memory_limit_bytes)
        request = json.loads(request_path.read_text(encoding="utf-8"))
        if request["extension"] == ".zip":
            # Parent cleans this directory even if the worker hits its timeout.
            tempfile.tempdir = str(request_path.parent)
        import doc_index

        if request.get("review") is not None:
            if request["extension"] != ".pdf":
                raise doc_index.ParserError("Page review requires a PDF")
            import pdf_review
            result = pdf_review.review(Path(request["path"]), request["config"], **request["review"])
            _write_result(result_path, {"ok": True, "review": result})
            return 0

        document = doc_index.parse_document_in_process(
            Path(request["path"]), request["extension"], request["config"]
        )
        _write_result(
            result_path,
            {
                "ok": True,
                "markdown": document.markdown,
                "blocks": [
                    {"title": block.title, "text": block.text, "locator": block.locator} for block in document.blocks
                ],
                "page_count": document.page_count,
                "sheet_count": document.sheet_count,
            },
        )
        return 0
    except BaseException as exc:
        error_type = type(exc).__name__
        try:
            _write_result(
                result_path,
                {
                    "ok": False,
                    "error_type": error_type,
                    "message": str(exc)[:4000],
                    "traceback": traceback.format_exc(limit=20)[-8000:],
                },
            )
        except BaseException:
            traceback.print_exc()
        return 1


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--worker", action="store_true")
    parser.add_argument("request", type=Path)
    parser.add_argument("result", type=Path)
    parser.add_argument("--ready-file", required=True, type=Path)
    parser.add_argument("--memory-limit-bytes", type=int)
    args = parser.parse_args()
    if not args.worker:
        parser.error("this module is an internal parser worker")
    return _worker(args.request, args.result, args.ready_file, args.memory_limit_bytes)


if __name__ == "__main__":
    raise SystemExit(main())
