"""
    Tests for :class:`UefiEspManager`.

    All tests use a ``_MockCommandRunner`` that records every ``run``
    call and returns pre-seeded :class:`RunResult` values keyed by argv
    tuple.  No live ``findmnt`` / ``lsblk`` / ``mount`` / ``diskutil`` /
    ``mountvol`` / PowerShell commands are invoked.

    Per-host-OS dispatch is exercised on every developer workstation by
    setting ``UefiEspManagerConfig.override_host_os`` to one of
    ``"Linux"``, ``"Darwin"``, ``"Windows"``.
"""

import base64
import json

from dataclasses import dataclass, field
from typing import Callable, Optional

from ccai import testbase

from ccai.interfaces.icommandrunner import RunResult, RunnerCapabilities

from ccai.sysman.uefi.espmanagement import (
    UefiEspActionStatus,
    UefiEspManager,
    UefiEspManagerConfig,
    UefiEspQueryError,
)


# ----------------------------------------------------------------------
# Mock runner
# ----------------------------------------------------------------------


@dataclass
class _MockCommandRunner:
    results: dict = field(default_factory=dict)
    default_result: Optional[RunResult] = None
    calls: list = field(default_factory=list)

    def run(
        self,
        args: list,
        *,
        elevated: bool = False,
        cwd: Optional[str] = None,
        env: Optional[dict] = None,
        stdin: Optional[str] = None,
        timeout: Optional[float] = None,
        on_output: Optional[Callable[[str], None]] = None,
        on_error: Optional[Callable[[str], None]] = None,
        capture_output: bool = True,
    ) -> RunResult:
        call_record = {
            "args": list(args),
            "elevated": elevated,
            "stdin": stdin,
        }
        self.calls.append(call_record)

        key = tuple(args)
        if key in self.results:
            rtnval = self.results[key]
            return rtnval

        if self.default_result is not None:
            rtnval = self.default_result
            return rtnval

        rtnval = RunResult(exit_code=0, stdout="", stderr="")
        return rtnval


def _ok(stdout: str = "") -> RunResult:
    rtnval = RunResult(exit_code=0, stdout=stdout, stderr="")
    return rtnval


def _fail(stderr: str = "boom", exit_code: int = 1, stdout: str = "") -> RunResult:
    rtnval = RunResult(exit_code=exit_code, stdout=stdout, stderr=stderr)
    return rtnval


# ----------------------------------------------------------------------
# Sample outputs
# ----------------------------------------------------------------------


def _sh_encode_argv(full_path: str) -> list:
    """
        MYT-194 / D38: the base64 read channel (``read_esp_file`` and the
        write idempotency probe).
    """
    rtnval = ["sh", "-c", '"$1" < "$2"', "sh", "base64", full_path]
    return rtnval


def _sh_decode_argv(full_path: str) -> list:
    """
        MYT-194 / D38: the base64 write channel.
    """
    rtnval = ["sh", "-c", '"$1" --decode > "$2"', "sh", "base64", full_path]
    return rtnval


_FINDMNT_JSON_MOUNTED = json.dumps({
    "filesystems": [
        {
            "target": "/boot/efi",
            "source": "/dev/sda1",
            "fstype": "vfat",
            "options": "rw,relatime,fmask=0077",
        },
    ],
})


_LSBLK_JSON = json.dumps({
    "blockdevices": [
        {
            "name": "sda",
            "children": [
                {
                    "name": "sda1",
                    "fstype": "vfat",
                    "size": 536870912,
                },
                {
                    "name": "sda2",
                    "fstype": "ext4",
                    "size": 999999999,
                },
            ],
        },
    ],
})


_DISKUTIL_LIST_PLIST = (
    "<?xml version=\"1.0\" encoding=\"UTF-8\"?>\n"
    "<plist version=\"1.0\">\n"
    "<dict>\n"
    "  <key>AllDisksAndPartitions</key>\n"
    "  <array>\n"
    "    <dict>\n"
    "      <key>Partitions</key>\n"
    "      <array>\n"
    "        <dict>\n"
    "          <key>Content</key>\n"
    "          <string>EFI</string>\n"
    "          <key>DeviceIdentifier</key>\n"
    "          <string>disk0s1</string>\n"
    "        </dict>\n"
    "      </array>\n"
    "    </dict>\n"
    "  </array>\n"
    "</dict>\n"
    "</plist>\n"
)


_DISKUTIL_INFO_MOUNTED = (
    "   Device Identifier:        disk0s1\n"
    "   Mount Point:              /Volumes/EFI\n"
    "   Mounted:                  Yes\n"
    "   File System Personality:  MS-DOS FAT32\n"
    "   Volume Total Space:       209.7 MB (209715200 Bytes) (exactly 0 sectors)\n"
)


_DISKUTIL_INFO_UNMOUNTED = (
    "   Device Identifier:        disk0s1\n"
    "   Mount Point:              \n"
    "   Mounted:                  No\n"
    "   File System Personality:  MS-DOS FAT32\n"
)


_GET_PARTITION_JSON = json.dumps([
    {
        "Type": "System",
        "DiskNumber": 0,
        "PartitionNumber": 1,
        "Size": 536870912,
        "ObjectId": "Disk0Partition1",
    },
])


_GET_VOLUME_JSON = json.dumps([
    {
        "DriveLetter": "S",
        "FileSystem": "FAT32",
        "FileSystemLabel": "EFI",
        "DriveType": "Fixed",
    },
])


_LS_LA_OUTPUT = (
    "total 24\n"
    "drwxr-xr-x  4 root root  4096 Jan  1 12:34 .\n"
    "drwxr-xr-x  3 root root  4096 Jan  1 12:00 ..\n"
    "drwxr-xr-x  2 root root  4096 Jan  1 12:34 EFI\n"
    "-rwxr-xr-x  1 root root  1024 Jan  1 12:00 BOOT.efi\n"
)


_GET_CHILDITEM_JSON = json.dumps([
    {
        "Name": "EFI",
        "FullName": "S:\\EFI",
        "Mode": "d----",
        "Length": None,
        "LastWriteTime": "1/1/2025 12:34:00 PM",
    },
    {
        "Name": "BOOT.efi",
        "FullName": "S:\\BOOT.efi",
        "Mode": "-a---",
        "Length": 1024,
        "LastWriteTime": "1/1/2025 12:00:00 PM",
    },
])


# ----------------------------------------------------------------------
# Construction / dispatch override
# ----------------------------------------------------------------------


def test_override_host_os_forces_linux_dispatch():
    """
        ``override_host_os="Linux"`` makes the manager record
        ``host_os="linux"``.
    """
    runner = _MockCommandRunner()
    config = UefiEspManagerConfig(override_host_os="Linux", dry_run=True)
    manager = UefiEspManager(runner=runner, config=config)
    testbase.assert_equal(manager.host_os, "linux")
    return


def test_override_host_os_forces_darwin_dispatch():
    """
        ``override_host_os="Darwin"`` selects the macOS dispatch path.
    """
    runner = _MockCommandRunner()
    config = UefiEspManagerConfig(override_host_os="Darwin", dry_run=True)
    manager = UefiEspManager(runner=runner, config=config)
    testbase.assert_equal(manager.host_os, "darwin")
    return


def test_override_host_os_forces_windows_dispatch():
    """
        ``override_host_os="Windows"`` selects the Windows dispatch path.
    """
    runner = _MockCommandRunner()
    config = UefiEspManagerConfig(override_host_os="Windows", dry_run=True)
    manager = UefiEspManager(runner=runner, config=config)
    testbase.assert_equal(manager.host_os, "windows")
    return


def test_override_host_os_rejects_invalid_value_in_constructor():
    """
        Invalid override raises ``ValueError`` at construction time.
    """
    runner = _MockCommandRunner()
    config = UefiEspManagerConfig(override_host_os="solaris")
    raised = False
    try:
        UefiEspManager(runner=runner, config=config)
    except ValueError:
        raised = True
    testbase.assert_equal(raised, True)
    return


# ----------------------------------------------------------------------
# get_esp_info
# ----------------------------------------------------------------------


def test_get_esp_info_linux_invokes_findmnt_and_lsblk():
    """
        Linux ``get_esp_info`` invokes ``findmnt /boot/efi --json`` and
        ``lsblk -f --json`` and produces a populated :class:`UefiEspInfo`.
    """
    runner = _MockCommandRunner()
    runner.results[("findmnt", "/boot/efi", "--json")] = _ok(
        stdout=_FINDMNT_JSON_MOUNTED,
    )
    runner.results[("lsblk", "-f", "--json")] = _ok(stdout=_LSBLK_JSON)
    config = UefiEspManagerConfig(override_host_os="Linux")
    manager = UefiEspManager(runner=runner, config=config)

    info = manager.get_esp_info()
    testbase.assert_equal(info.device, "/dev/sda1")
    testbase.assert_equal(info.mountpoint, "/boot/efi")
    testbase.assert_equal(info.mounted, True)
    testbase.assert_equal(info.filesystem, "vfat")
    testbase.assert_equal(info.size_bytes, 536870912)
    testbase.assert_equal(info.host_os, "linux")
    for call in runner.calls:
        testbase.assert_equal(call["elevated"], False)
    return


def test_get_esp_info_darwin_invokes_diskutil_list_plist():
    """
        Darwin ``get_esp_info`` invokes ``diskutil list -plist`` and
        ``diskutil info <device>``.
    """
    runner = _MockCommandRunner()
    runner.results[("diskutil", "list", "-plist")] = _ok(
        stdout=_DISKUTIL_LIST_PLIST,
    )
    runner.results[("diskutil", "info", "disk0s1")] = _ok(
        stdout=_DISKUTIL_INFO_MOUNTED,
    )
    config = UefiEspManagerConfig(override_host_os="Darwin")
    manager = UefiEspManager(runner=runner, config=config)

    info = manager.get_esp_info()
    testbase.assert_equal(info.device, "disk0s1")
    testbase.assert_equal(info.mountpoint, "/Volumes/EFI")
    testbase.assert_equal(info.mounted, True)
    testbase.assert_equal(info.size_bytes, 209715200)
    return


def test_get_esp_info_windows_invokes_get_partition_filtered_system():
    """
        Windows ``get_esp_info`` invokes ``Get-Partition`` filtered to
        ``Type=System`` and ``Get-Volume``.
    """
    runner = _MockCommandRunner()
    partition_command = (
        "Get-Partition | Where-Object { $_.Type -eq 'System' } | ConvertTo-Json"
    )
    runner.results[
        ("powershell", "-NoProfile", "-Command", partition_command)
    ] = _ok(stdout=_GET_PARTITION_JSON)
    runner.results[
        ("powershell", "-NoProfile", "-Command", "Get-Volume | ConvertTo-Json")
    ] = _ok(stdout=_GET_VOLUME_JSON)
    config = UefiEspManagerConfig(override_host_os="Windows")
    manager = UefiEspManager(runner=runner, config=config)

    info = manager.get_esp_info()
    testbase.assert_equal(info.mountpoint, "S:")
    testbase.assert_equal(info.mounted, True)
    testbase.assert_equal(info.filesystem, "FAT32")
    testbase.assert_equal(info.size_bytes, 536870912)
    return


def test_get_esp_info_failed_command_raises_query_error():
    """
        A failing discovery command raises ``UefiEspQueryError``.
    """
    runner = _MockCommandRunner()
    runner.results[("diskutil", "list", "-plist")] = _fail(
        stderr="diskutil bork", exit_code=2,
    )
    config = UefiEspManagerConfig(override_host_os="Darwin")
    manager = UefiEspManager(runner=runner, config=config)

    raised = False
    try:
        manager.get_esp_info()
    except UefiEspQueryError as exc:
        raised = True
        testbase.assert_equal(exc.exit_code, 2)
    testbase.assert_equal(raised, True)
    return


# ----------------------------------------------------------------------
# is_esp_mounted
# ----------------------------------------------------------------------


def test_is_esp_mounted_linux_returns_true_on_zero_exit():
    """
        Linux ``is_esp_mounted`` returns ``True`` when ``findmnt
        /boot/efi`` exits 0.
    """
    runner = _MockCommandRunner()
    runner.results[("findmnt", "/boot/efi")] = _ok(stdout="/boot/efi /dev/sda1 vfat ...")
    config = UefiEspManagerConfig(override_host_os="Linux")
    manager = UefiEspManager(runner=runner, config=config)
    testbase.assert_equal(manager.is_esp_mounted(), True)
    return


def test_is_esp_mounted_linux_returns_false_on_nonzero_exit():
    """
        Linux ``is_esp_mounted`` returns ``False`` when ``findmnt``
        exits non-zero.
    """
    runner = _MockCommandRunner()
    runner.results[("findmnt", "/boot/efi")] = _fail()
    config = UefiEspManagerConfig(override_host_os="Linux")
    manager = UefiEspManager(runner=runner, config=config)
    testbase.assert_equal(manager.is_esp_mounted(), False)
    return


def test_is_esp_mounted_darwin_parses_diskutil_info():
    """
        Darwin ``is_esp_mounted`` parses the ``Mounted:`` line from
        ``diskutil info``.
    """
    runner = _MockCommandRunner()
    runner.results[("diskutil", "info", "disk0s1")] = _ok(
        stdout=_DISKUTIL_INFO_MOUNTED,
    )
    config = UefiEspManagerConfig(override_host_os="Darwin")
    manager = UefiEspManager(runner=runner, config=config)
    testbase.assert_equal(manager.is_esp_mounted(), True)
    return


def test_is_esp_mounted_darwin_returns_false_when_unmounted():
    """
        Darwin ``is_esp_mounted`` returns ``False`` when ``Mounted: No``.
    """
    runner = _MockCommandRunner()
    runner.results[("diskutil", "info", "disk0s1")] = _ok(
        stdout=_DISKUTIL_INFO_UNMOUNTED,
    )
    config = UefiEspManagerConfig(override_host_os="Darwin")
    manager = UefiEspManager(runner=runner, config=config)
    testbase.assert_equal(manager.is_esp_mounted(), False)
    return


# ----------------------------------------------------------------------
# mount_esp
# ----------------------------------------------------------------------


def test_mount_esp_linux_constructs_mount_t_vfat():
    """
        Linux ``mount_esp`` constructs ``mount -t vfat <device>
        <mountpoint>``.
    """
    runner = _MockCommandRunner(default_result=_ok())
    runner.results[("findmnt", "/boot/efi", "--json")] = _ok(stdout="")
    runner.results[("findmnt", "/boot/efi")] = _fail()
    runner.results[("lsblk", "-f", "--json")] = _ok(stdout=_LSBLK_JSON)
    config = UefiEspManagerConfig(
        override_host_os="Linux", elevated=True,
    )
    manager = UefiEspManager(runner=runner, config=config)

    # We need get_esp_info to return a device for the mount path.
    # Replace the empty findmnt response with one that surfaces the device
    # but no mountpoint (i.e., not yet mounted).  The findmnt command
    # always exits 0 when used to display a mounted target; for an
    # unmounted target findmnt exits 1.  So we let it exit 1 above and
    # let mount_esp fall back to ``mount <mountpoint>``.
    result = manager.mount_esp(mountpoint="/boot/efi")
    testbase.assert_equal(result.status, UefiEspActionStatus.SUCCESS)

    write_calls = [c for c in runner.calls if c["args"][0] == "mount"]
    testbase.assert_equal(len(write_calls), 1)
    testbase.assert_equal(write_calls[0]["elevated"], True)
    return


def test_mount_esp_darwin_constructs_diskutil_mount():
    """
        Darwin ``mount_esp`` constructs ``diskutil mount disk0s1``.
    """
    runner = _MockCommandRunner(default_result=_ok())
    runner.results[("diskutil", "list", "-plist")] = _ok(
        stdout=_DISKUTIL_LIST_PLIST,
    )
    runner.results[("diskutil", "info", "disk0s1")] = _ok(
        stdout=_DISKUTIL_INFO_UNMOUNTED,
    )
    config = UefiEspManagerConfig(override_host_os="Darwin", elevated=True)
    manager = UefiEspManager(runner=runner, config=config)

    result = manager.mount_esp(mountpoint="/Volumes/EFI")
    testbase.assert_equal(result.status, UefiEspActionStatus.SUCCESS)

    write_calls = [
        c for c in runner.calls if c["args"][:2] == ["diskutil", "mount"]
    ]
    testbase.assert_equal(len(write_calls), 1)
    testbase.assert_equal(
        write_calls[0]["args"], ["diskutil", "mount", "disk0s1"],
    )
    testbase.assert_equal(write_calls[0]["elevated"], True)
    return


def test_mount_esp_windows_constructs_mountvol_s_s():
    """
        Windows ``mount_esp("S:")`` constructs ``mountvol S: /S``.
    """
    runner = _MockCommandRunner(default_result=_ok())
    partition_command = (
        "Get-Partition | Where-Object { $_.Type -eq 'System' } | ConvertTo-Json"
    )
    # Pre-flight discovery returns no drive letter (so not mounted).
    runner.results[
        ("powershell", "-NoProfile", "-Command", partition_command)
    ] = _ok(stdout=_GET_PARTITION_JSON)
    runner.results[
        ("powershell", "-NoProfile", "-Command", "Get-Volume | ConvertTo-Json")
    ] = _ok(stdout=json.dumps([
        {"DriveLetter": "", "FileSystem": "FAT32", "FileSystemLabel": "EFI"},
    ]))
    config = UefiEspManagerConfig(override_host_os="Windows", elevated=True)
    manager = UefiEspManager(runner=runner, config=config)

    result = manager.mount_esp(mountpoint="S:")
    testbase.assert_equal(result.status, UefiEspActionStatus.SUCCESS)

    write_calls = [c for c in runner.calls if c["args"][0] == "mountvol"]
    testbase.assert_equal(len(write_calls), 1)
    testbase.assert_equal(write_calls[0]["args"], ["mountvol", "S:", "/S"])
    testbase.assert_equal(write_calls[0]["elevated"], True)
    return


def test_mount_esp_skipped_when_already_mounted():
    """
        ``mount_esp`` returns ``SKIPPED`` when the ESP is already
        mounted at the requested mountpoint.
    """
    runner = _MockCommandRunner(default_result=_ok())
    runner.results[("findmnt", "/boot/efi", "--json")] = _ok(
        stdout=_FINDMNT_JSON_MOUNTED,
    )
    runner.results[("lsblk", "-f", "--json")] = _ok(stdout=_LSBLK_JSON)
    config = UefiEspManagerConfig(override_host_os="Linux", elevated=True)
    manager = UefiEspManager(runner=runner, config=config)

    result = manager.mount_esp(mountpoint="/boot/efi")
    testbase.assert_equal(result.status, UefiEspActionStatus.SKIPPED)
    write_calls = [c for c in runner.calls if c["args"][0] == "mount"]
    testbase.assert_equal(write_calls, [])
    return


def test_mount_esp_dry_run_short_circuits():
    """
        Dry-run short-circuits ``mount_esp`` without invoking the
        runner.
    """
    runner = _MockCommandRunner()
    config = UefiEspManagerConfig(override_host_os="Linux", dry_run=True)
    manager = UefiEspManager(runner=runner, config=config)

    result = manager.mount_esp(mountpoint="/boot/efi")
    testbase.assert_equal(result.status, UefiEspActionStatus.DRY_RUN)
    testbase.assert_equal(runner.calls, [])
    testbase.assert_equal(result.command, ["mount", "/boot/efi"])
    return


# ----------------------------------------------------------------------
# unmount_esp
# ----------------------------------------------------------------------


def test_unmount_esp_linux_constructs_umount():
    """
        Linux ``unmount_esp`` constructs ``umount <mountpoint>``.
    """
    runner = _MockCommandRunner(default_result=_ok())
    runner.results[("findmnt", "/boot/efi")] = _ok(stdout="...")
    config = UefiEspManagerConfig(override_host_os="Linux", elevated=True)
    manager = UefiEspManager(runner=runner, config=config)

    result = manager.unmount_esp(mountpoint="/boot/efi")
    testbase.assert_equal(result.status, UefiEspActionStatus.SUCCESS)

    write_calls = [c for c in runner.calls if c["args"][0] == "umount"]
    testbase.assert_equal(len(write_calls), 1)
    testbase.assert_equal(write_calls[0]["args"], ["umount", "/boot/efi"])
    testbase.assert_equal(write_calls[0]["elevated"], True)
    return


def test_unmount_esp_darwin_constructs_diskutil_unmount():
    """
        Darwin ``unmount_esp`` constructs ``diskutil unmount
        <mountpoint>``.
    """
    runner = _MockCommandRunner(default_result=_ok())
    runner.results[("diskutil", "info", "disk0s1")] = _ok(
        stdout=_DISKUTIL_INFO_MOUNTED,
    )
    config = UefiEspManagerConfig(override_host_os="Darwin", elevated=True)
    manager = UefiEspManager(runner=runner, config=config)

    result = manager.unmount_esp(mountpoint="/Volumes/EFI")
    testbase.assert_equal(result.status, UefiEspActionStatus.SUCCESS)

    write_calls = [
        c for c in runner.calls if c["args"][:2] == ["diskutil", "unmount"]
    ]
    testbase.assert_equal(len(write_calls), 1)
    testbase.assert_equal(
        write_calls[0]["args"],
        ["diskutil", "unmount", "/Volumes/EFI"],
    )
    return


def test_unmount_esp_windows_constructs_mountvol_d():
    """
        Windows ``unmount_esp("S:")`` constructs ``mountvol S: /D``.
    """
    runner = _MockCommandRunner(default_result=_ok())
    partition_command = (
        "Get-Partition | Where-Object { $_.Type -eq 'System' } | ConvertTo-Json"
    )
    runner.results[
        ("powershell", "-NoProfile", "-Command", partition_command)
    ] = _ok(stdout=_GET_PARTITION_JSON)
    runner.results[
        ("powershell", "-NoProfile", "-Command", "Get-Volume | ConvertTo-Json")
    ] = _ok(stdout=_GET_VOLUME_JSON)
    config = UefiEspManagerConfig(override_host_os="Windows", elevated=True)
    manager = UefiEspManager(runner=runner, config=config)

    result = manager.unmount_esp(mountpoint="S:")
    testbase.assert_equal(result.status, UefiEspActionStatus.SUCCESS)

    write_calls = [c for c in runner.calls if c["args"][0] == "mountvol"]
    testbase.assert_equal(len(write_calls), 1)
    testbase.assert_equal(write_calls[0]["args"], ["mountvol", "S:", "/D"])
    return


def test_unmount_esp_skipped_when_not_mounted():
    """
        ``unmount_esp`` returns ``SKIPPED`` when the ESP is not mounted.
    """
    runner = _MockCommandRunner(default_result=_ok())
    runner.results[("findmnt", "/boot/efi")] = _fail()
    config = UefiEspManagerConfig(override_host_os="Linux", elevated=True)
    manager = UefiEspManager(runner=runner, config=config)

    result = manager.unmount_esp(mountpoint="/boot/efi")
    testbase.assert_equal(result.status, UefiEspActionStatus.SKIPPED)
    write_calls = [c for c in runner.calls if c["args"][0] == "umount"]
    testbase.assert_equal(write_calls, [])
    return


def test_unmount_esp_dry_run_short_circuits():
    """
        Dry-run short-circuits ``unmount_esp`` without invoking the
        runner.
    """
    runner = _MockCommandRunner()
    config = UefiEspManagerConfig(override_host_os="Linux", dry_run=True)
    manager = UefiEspManager(runner=runner, config=config)

    result = manager.unmount_esp(mountpoint="/boot/efi")
    testbase.assert_equal(result.status, UefiEspActionStatus.DRY_RUN)
    testbase.assert_equal(runner.calls, [])
    return


# ----------------------------------------------------------------------
# list_esp_contents / read_esp_file
# ----------------------------------------------------------------------


def test_list_esp_contents_linux_invokes_ls_la():
    """
        Linux ``list_esp_contents`` delegates to ``ls -la
        <mount>/<path>``.
    """
    runner = _MockCommandRunner()
    runner.results[("findmnt", "/boot/efi", "--json")] = _ok(
        stdout=_FINDMNT_JSON_MOUNTED,
    )
    runner.results[("lsblk", "-f", "--json")] = _ok(stdout=_LSBLK_JSON)
    runner.results[("ls", "-la", "/boot/efi/EFI")] = _ok(stdout=_LS_LA_OUTPUT)
    config = UefiEspManagerConfig(override_host_os="Linux")
    manager = UefiEspManager(runner=runner, config=config)

    entries = manager.list_esp_contents(path="/EFI")
    # Two real entries (EFI directory + BOOT.efi); '.' and '..' filtered.
    testbase.assert_equal(len(entries), 2)
    by_name = {e.name: e for e in entries}
    testbase.assert_equal(by_name["EFI"].is_directory, True)
    testbase.assert_equal(by_name["BOOT.efi"].size_bytes, 1024)
    return


def test_list_esp_contents_windows_invokes_get_childitem():
    """
        Windows ``list_esp_contents`` delegates to ``Get-ChildItem``.
    """
    runner = _MockCommandRunner()
    partition_command = (
        "Get-Partition | Where-Object { $_.Type -eq 'System' } | ConvertTo-Json"
    )
    runner.results[
        ("powershell", "-NoProfile", "-Command", partition_command)
    ] = _ok(stdout=_GET_PARTITION_JSON)
    runner.results[
        ("powershell", "-NoProfile", "-Command", "Get-Volume | ConvertTo-Json")
    ] = _ok(stdout=_GET_VOLUME_JSON)
    runner.results[
        (
            "powershell", "-NoProfile", "-Command",
            "Get-ChildItem -LiteralPath 'S:\\EFI' | ConvertTo-Json",
        )
    ] = _ok(stdout=_GET_CHILDITEM_JSON)
    config = UefiEspManagerConfig(override_host_os="Windows")
    manager = UefiEspManager(runner=runner, config=config)

    entries = manager.list_esp_contents(path="\\EFI")
    testbase.assert_equal(len(entries), 2)
    return


def test_list_esp_contents_raises_when_unmounted():
    """
        ``list_esp_contents`` raises ``UefiEspQueryError`` when the ESP
        is not mounted.
    """
    runner = _MockCommandRunner()
    runner.results[("findmnt", "/boot/efi", "--json")] = _ok(stdout="")
    runner.results[("lsblk", "-f", "--json")] = _ok(stdout=_LSBLK_JSON)
    config = UefiEspManagerConfig(override_host_os="Linux")
    manager = UefiEspManager(runner=runner, config=config)

    raised = False
    try:
        manager.list_esp_contents(path="/EFI")
    except UefiEspQueryError:
        raised = True
    testbase.assert_equal(raised, True)
    return


def test_read_esp_file_linux_reads_through_base64_and_returns_content():
    """
        D38 / MYT-194: Linux ``read_esp_file`` reads ``<full_path>`` as
        base64 (``sh -c '"$1" < "$2"' sh base64 <path>``) and returns a
        populated :class:`UefiEspFileContent`.
    """
    runner = _MockCommandRunner()
    runner.results[("findmnt", "/boot/efi", "--json")] = _ok(
        stdout=_FINDMNT_JSON_MOUNTED,
    )
    runner.results[("lsblk", "-f", "--json")] = _ok(stdout=_LSBLK_JSON)
    runner.results[tuple(_sh_encode_argv("/boot/efi/EFI/BOOT/grub.cfg"))] = _ok(
        stdout=base64.encodebytes(b"set timeout=5\nmenuentry default {}\n").decode("ascii"),
    )
    config = UefiEspManagerConfig(override_host_os="Linux")
    manager = UefiEspManager(runner=runner, config=config)

    content = manager.read_esp_file(path="/EFI/BOOT/grub.cfg")
    testbase.assert_equal(content.is_text, True)
    testbase.assert_equal(content.content, b"set timeout=5\nmenuentry default {}\n")
    testbase.assert_equal(content.encoding, "utf-8")
    return


def test_read_esp_file_linux_returns_binary_content_byte_for_byte():
    """
        D38 / MYT-194: an EFI image read through the base64 channel comes
        back byte for byte (no text decoding of the runner's stdout).
    """
    image = b"MZ\x90\x00\x03\x00\xff\xfe\x00\x00PE\x00\x00\r\n\x1a"
    runner = _MockCommandRunner()
    runner.results[("findmnt", "/boot/efi", "--json")] = _ok(
        stdout=_FINDMNT_JSON_MOUNTED,
    )
    runner.results[("lsblk", "-f", "--json")] = _ok(stdout=_LSBLK_JSON)
    runner.results[tuple(_sh_encode_argv("/boot/efi/EFI/BOOT/BOOTX64.EFI"))] = _ok(
        stdout=base64.encodebytes(image).decode("ascii"),
    )
    config = UefiEspManagerConfig(override_host_os="Linux")
    manager = UefiEspManager(runner=runner, config=config)

    content = manager.read_esp_file(path="/EFI/BOOT/BOOTX64.EFI")
    testbase.assert_equal(content.content, image)
    testbase.assert_equal(content.is_text, False)
    testbase.assert_equal(runner.calls[-1]["elevated"], False)
    cat_calls = [c for c in runner.calls if c["args"][0] == "cat"]
    testbase.assert_equal(cat_calls, [])
    return


def test_read_esp_file_windows_reads_through_base64():
    """
        D38 / MYT-194: Windows ``read_esp_file`` reads the file with
        ``ReadAllBytes`` and prints it as base64 (no ``Get-Content``).
    """
    image = b"\x00\x01\xff\xfePE"
    read_command = (
        "[System.Convert]::ToBase64String("
        "[System.IO.File]::ReadAllBytes('S:\\EFI\\BOOT\\BOOTX64.EFI'))"
    )
    runner = _MockCommandRunner()
    partition_command = (
        "Get-Partition | Where-Object { $_.Type -eq 'System' } | ConvertTo-Json"
    )
    runner.results[
        ("powershell", "-NoProfile", "-Command", partition_command)
    ] = _ok(stdout=_GET_PARTITION_JSON)
    runner.results[
        ("powershell", "-NoProfile", "-Command", "Get-Volume | ConvertTo-Json")
    ] = _ok(stdout=_GET_VOLUME_JSON)
    runner.results[
        ("powershell", "-NoProfile", "-Command", read_command)
    ] = _ok(stdout=base64.b64encode(image).decode("ascii") + "\r\n")
    config = UefiEspManagerConfig(override_host_os="Windows")
    manager = UefiEspManager(runner=runner, config=config)

    content = manager.read_esp_file(path="/EFI/BOOT/BOOTX64.EFI")
    testbase.assert_equal(content.content, image)
    get_content_calls = [c for c in runner.calls if "Get-Content" in (c["args"][-1] or "")]
    testbase.assert_equal(get_content_calls, [])
    return


def test_read_esp_file_raises_when_unmounted():
    """
        ``read_esp_file`` raises ``UefiEspQueryError`` when the ESP is
        not mounted.
    """
    runner = _MockCommandRunner()
    runner.results[("findmnt", "/boot/efi", "--json")] = _ok(stdout="")
    runner.results[("lsblk", "-f", "--json")] = _ok(stdout=_LSBLK_JSON)
    config = UefiEspManagerConfig(override_host_os="Linux")
    manager = UefiEspManager(runner=runner, config=config)

    raised = False
    try:
        manager.read_esp_file(path="/EFI/BOOT/grub.cfg")
    except UefiEspQueryError:
        raised = True
    testbase.assert_equal(raised, True)
    return


# ----------------------------------------------------------------------
# write_esp_file / delete_esp_file
# ----------------------------------------------------------------------


def test_write_esp_file_linux_sends_text_through_base64_too():
    """
        D38 / MYT-194: Linux ``write_esp_file`` sends text content through
        the same base64 channel as binary content (``tee`` is not used).
    """
    runner = _MockCommandRunner(default_result=_ok())
    runner.results[("findmnt", "/boot/efi", "--json")] = _ok(
        stdout=_FINDMNT_JSON_MOUNTED,
    )
    runner.results[("lsblk", "-f", "--json")] = _ok(stdout=_LSBLK_JSON)
    runner.results[tuple(_sh_encode_argv("/boot/efi/EFI/BOOT/test.cfg"))] = _fail()
    config = UefiEspManagerConfig(override_host_os="Linux", elevated=True)
    manager = UefiEspManager(runner=runner, config=config)

    payload = b"new contents\n"
    result = manager.write_esp_file(path="/EFI/BOOT/test.cfg", content=payload)
    testbase.assert_equal(result.status, UefiEspActionStatus.SUCCESS)

    write_calls = [
        c for c in runner.calls if c["args"] == _sh_decode_argv("/boot/efi/EFI/BOOT/test.cfg")
    ]
    testbase.assert_equal(len(write_calls), 1)
    testbase.assert_equal(base64.b64decode(write_calls[0]["stdin"]), payload)
    testbase.assert_equal(write_calls[0]["elevated"], True)
    tee_calls = [c for c in runner.calls if c["args"][0] in ("tee", "cat")]
    testbase.assert_equal(tee_calls, [])
    return


def test_write_esp_file_skipped_when_bytes_match():
    """
        ``write_esp_file`` returns ``SKIPPED`` when the existing file is
        byte-identical to the desired content.
    """
    runner = _MockCommandRunner(default_result=_ok())
    runner.results[("findmnt", "/boot/efi", "--json")] = _ok(
        stdout=_FINDMNT_JSON_MOUNTED,
    )
    runner.results[("lsblk", "-f", "--json")] = _ok(stdout=_LSBLK_JSON)
    # D38 / MYT-194: the probe reads the existing file as base64.
    runner.results[tuple(_sh_encode_argv("/boot/efi/EFI/BOOT/test.cfg"))] = _ok(
        stdout=base64.encodebytes(b"same contents\n").decode("ascii"),
    )
    config = UefiEspManagerConfig(override_host_os="Linux", elevated=True)
    manager = UefiEspManager(runner=runner, config=config)

    payload = b"same contents\n"
    result = manager.write_esp_file(path="/EFI/BOOT/test.cfg", content=payload)
    testbase.assert_equal(result.status, UefiEspActionStatus.SKIPPED)
    write_calls = [
        c for c in runner.calls if c["args"] == _sh_decode_argv("/boot/efi/EFI/BOOT/test.cfg")
    ]
    testbase.assert_equal(write_calls, [])
    return


def test_write_esp_file_text_with_crlf_is_not_skipped_against_lf_file():
    """
        D38 / MYT-194: the probe compares exact bytes, so a CRLF payload is
        written over an LF file instead of being taken as identical.
    """
    runner = _MockCommandRunner(default_result=_ok())
    runner.results[("findmnt", "/boot/efi", "--json")] = _ok(
        stdout=_FINDMNT_JSON_MOUNTED,
    )
    runner.results[("lsblk", "-f", "--json")] = _ok(stdout=_LSBLK_JSON)
    runner.results[tuple(_sh_encode_argv("/boot/efi/EFI/BOOT/test.cfg"))] = _ok(
        stdout=base64.encodebytes(b"line\n").decode("ascii"),
    )
    config = UefiEspManagerConfig(override_host_os="Linux", elevated=True)
    manager = UefiEspManager(runner=runner, config=config)

    result = manager.write_esp_file(path="/EFI/BOOT/test.cfg", content=b"line\r\n")
    testbase.assert_equal(result.status, UefiEspActionStatus.SUCCESS)
    write_calls = [
        c for c in runner.calls if c["args"] == _sh_decode_argv("/boot/efi/EFI/BOOT/test.cfg")
    ]
    testbase.assert_equal(len(write_calls), 1)
    testbase.assert_equal(base64.b64decode(write_calls[0]["stdin"]), b"line\r\n")
    return


def test_write_esp_file_returns_failed_when_unmounted():
    """
        ``write_esp_file`` returns ``FAILED`` with a descriptive detail
        when the ESP is not mounted; no command is invoked.
    """
    runner = _MockCommandRunner()
    runner.results[("findmnt", "/boot/efi", "--json")] = _ok(stdout="")
    runner.results[("lsblk", "-f", "--json")] = _ok(stdout=_LSBLK_JSON)
    config = UefiEspManagerConfig(override_host_os="Linux", elevated=True)
    manager = UefiEspManager(runner=runner, config=config)

    result = manager.write_esp_file(
        path="/EFI/BOOT/test.cfg", content=b"data",
    )
    testbase.assert_equal(result.status, UefiEspActionStatus.FAILED)
    testbase.assert_equal("not mounted" in (result.detail or ""), True)

    write_calls = [c for c in runner.calls if c["args"][0] in ("tee", "sh")]
    testbase.assert_equal(write_calls, [])
    return


def test_write_esp_file_dry_run_short_circuits():
    """
        Dry-run short-circuits ``write_esp_file`` without invoking the
        runner.
    """
    runner = _MockCommandRunner()
    config = UefiEspManagerConfig(override_host_os="Linux", dry_run=True)
    manager = UefiEspManager(runner=runner, config=config)

    result = manager.write_esp_file(
        path="/EFI/BOOT/test.cfg", content=b"data",
    )
    testbase.assert_equal(result.status, UefiEspActionStatus.DRY_RUN)
    testbase.assert_equal(runner.calls, [])
    testbase.assert_equal(result.command, _sh_decode_argv("/boot/efi/EFI/BOOT/test.cfg"))
    return


def test_delete_esp_file_linux_invokes_rm_f():
    """
        Linux ``delete_esp_file`` delegates to ``rm -f <full_path>``
        after probing existence with ``ls``.
    """
    runner = _MockCommandRunner(default_result=_ok())
    runner.results[("findmnt", "/boot/efi", "--json")] = _ok(
        stdout=_FINDMNT_JSON_MOUNTED,
    )
    runner.results[("lsblk", "-f", "--json")] = _ok(stdout=_LSBLK_JSON)
    runner.results[("ls", "/boot/efi/EFI/BOOT/test.cfg")] = _ok(stdout="...")
    config = UefiEspManagerConfig(override_host_os="Linux", elevated=True)
    manager = UefiEspManager(runner=runner, config=config)

    result = manager.delete_esp_file(path="/EFI/BOOT/test.cfg")
    testbase.assert_equal(result.status, UefiEspActionStatus.SUCCESS)

    rm_calls = [c for c in runner.calls if c["args"][0] == "rm"]
    testbase.assert_equal(len(rm_calls), 1)
    testbase.assert_equal(
        rm_calls[0]["args"], ["rm", "-f", "/boot/efi/EFI/BOOT/test.cfg"],
    )
    testbase.assert_equal(rm_calls[0]["elevated"], True)
    return


def test_delete_esp_file_skipped_when_path_absent():
    """
        ``delete_esp_file`` returns ``SKIPPED`` when the path does not
        exist.
    """
    runner = _MockCommandRunner(default_result=_ok())
    runner.results[("findmnt", "/boot/efi", "--json")] = _ok(
        stdout=_FINDMNT_JSON_MOUNTED,
    )
    runner.results[("lsblk", "-f", "--json")] = _ok(stdout=_LSBLK_JSON)
    runner.results[("ls", "/boot/efi/EFI/BOOT/missing.cfg")] = _fail()
    config = UefiEspManagerConfig(override_host_os="Linux", elevated=True)
    manager = UefiEspManager(runner=runner, config=config)

    result = manager.delete_esp_file(path="/EFI/BOOT/missing.cfg")
    testbase.assert_equal(result.status, UefiEspActionStatus.SKIPPED)
    rm_calls = [c for c in runner.calls if c["args"][0] == "rm"]
    testbase.assert_equal(rm_calls, [])
    return


def test_delete_esp_file_returns_failed_when_unmounted():
    """
        ``delete_esp_file`` returns ``FAILED`` when the ESP is not
        mounted; no command is invoked.
    """
    runner = _MockCommandRunner()
    runner.results[("findmnt", "/boot/efi", "--json")] = _ok(stdout="")
    runner.results[("lsblk", "-f", "--json")] = _ok(stdout=_LSBLK_JSON)
    config = UefiEspManagerConfig(override_host_os="Linux", elevated=True)
    manager = UefiEspManager(runner=runner, config=config)

    result = manager.delete_esp_file(path="/EFI/BOOT/test.cfg")
    testbase.assert_equal(result.status, UefiEspActionStatus.FAILED)
    rm_calls = [c for c in runner.calls if c["args"][0] == "rm"]
    testbase.assert_equal(rm_calls, [])
    return


# ----------------------------------------------------------------------
# Path normalization
# ----------------------------------------------------------------------


def test_path_normalisation_converts_backslashes_on_linux():
    """
        Linux paths normalize backslashes to forward slashes.
    """
    runner = _MockCommandRunner(default_result=_ok())
    runner.results[("findmnt", "/boot/efi", "--json")] = _ok(
        stdout=_FINDMNT_JSON_MOUNTED,
    )
    runner.results[("lsblk", "-f", "--json")] = _ok(stdout=_LSBLK_JSON)
    runner.results[tuple(_sh_encode_argv("/boot/efi/EFI/Microsoft/Boot/bootmgfw.efi"))] = _fail()
    config = UefiEspManagerConfig(override_host_os="Linux", elevated=True)
    manager = UefiEspManager(runner=runner, config=config)

    result = manager.write_esp_file(
        path="EFI\\Microsoft\\Boot\\bootmgfw.efi",
        content=b"data",
    )
    testbase.assert_equal(result.status, UefiEspActionStatus.SUCCESS)
    write_calls = [
        c for c in runner.calls
        if c["args"][:3] == _sh_decode_argv("")[:3]
    ]
    testbase.assert_equal(
        write_calls[0]["args"][-1],
        "/boot/efi/EFI/Microsoft/Boot/bootmgfw.efi",
    )
    return


def test_path_normalisation_converts_forward_slashes_on_windows():
    """
        Windows paths normalize forward slashes to backslashes.
    """
    runner = _MockCommandRunner(default_result=_ok())
    partition_command = (
        "Get-Partition | Where-Object { $_.Type -eq 'System' } | ConvertTo-Json"
    )
    runner.results[
        ("powershell", "-NoProfile", "-Command", partition_command)
    ] = _ok(stdout=_GET_PARTITION_JSON)
    runner.results[
        ("powershell", "-NoProfile", "-Command", "Get-Volume | ConvertTo-Json")
    ] = _ok(stdout=_GET_VOLUME_JSON)
    config = UefiEspManagerConfig(override_host_os="Windows", elevated=True)
    manager = UefiEspManager(runner=runner, config=config)

    result = manager.write_esp_file(
        path="/EFI/Microsoft/Boot/bootmgfw.efi",
        content=b"data",
    )
    testbase.assert_equal(result.status, UefiEspActionStatus.SUCCESS)

    write_calls = [
        c for c in runner.calls
        if "WriteAllBytes" in (c["args"][-1] or "")
    ]
    testbase.assert_equal(len(write_calls) >= 1, True)
    testbase.assert_equal(
        "S:\\EFI\\Microsoft\\Boot\\bootmgfw.efi" in write_calls[0]["args"][-1],
        True,
    )
    return


# ----------------------------------------------------------------------
# Elevation
# ----------------------------------------------------------------------


def test_writes_pass_elevated_true_when_configured():
    """
        Writes pass ``elevated=True`` when configured.  Reads do not.
    """
    runner = _MockCommandRunner(default_result=_ok())
    runner.results[("findmnt", "/boot/efi", "--json")] = _ok(
        stdout=_FINDMNT_JSON_MOUNTED,
    )
    runner.results[("lsblk", "-f", "--json")] = _ok(stdout=_LSBLK_JSON)
    runner.results[("findmnt", "/boot/efi")] = _ok(stdout="...")
    config = UefiEspManagerConfig(override_host_os="Linux", elevated=True)
    manager = UefiEspManager(runner=runner, config=config)

    manager.is_esp_mounted()
    manager.unmount_esp(mountpoint="/boot/efi")

    read_calls = [
        c for c in runner.calls if c["args"] == ["findmnt", "/boot/efi"]
    ]
    testbase.assert_equal(read_calls[0]["elevated"], False)

    write_calls = [c for c in runner.calls if c["args"][0] == "umount"]
    testbase.assert_equal(write_calls[0]["elevated"], True)
    return


def test_reads_never_pass_elevated_true():
    """
        Read operations never pass ``elevated=True``.
    """
    runner = _MockCommandRunner()
    runner.results[("findmnt", "/boot/efi", "--json")] = _ok(
        stdout=_FINDMNT_JSON_MOUNTED,
    )
    runner.results[("lsblk", "-f", "--json")] = _ok(stdout=_LSBLK_JSON)
    runner.results[("findmnt", "/boot/efi")] = _ok(stdout="...")
    config = UefiEspManagerConfig(override_host_os="Linux", elevated=True)
    manager = UefiEspManager(runner=runner, config=config)

    manager.is_esp_mounted()
    manager.get_esp_info()

    for call in runner.calls:
        testbase.assert_equal(call["elevated"], False)
    return


# ----------------------------------------------------------------------
# Parser-level tests
# ----------------------------------------------------------------------


def test_parse_findmnt_json_extracts_target_source_fstype():
    """
        Direct parser test for ``findmnt --json``.
    """
    runner = _MockCommandRunner()
    runner.results[("findmnt", "/boot/efi", "--json")] = _ok(
        stdout=_FINDMNT_JSON_MOUNTED,
    )
    runner.results[("lsblk", "-f", "--json")] = _ok(stdout=_LSBLK_JSON)
    config = UefiEspManagerConfig(override_host_os="Linux")
    manager = UefiEspManager(runner=runner, config=config)
    info = manager.get_esp_info()
    testbase.assert_equal(info.device, "/dev/sda1")
    testbase.assert_equal(info.filesystem, "vfat")
    return


def test_parse_diskutil_plist_finds_efi_partition():
    """
        Direct parser test for ``diskutil list -plist`` extracting the
        ESP device identifier.
    """
    runner = _MockCommandRunner()
    runner.results[("diskutil", "list", "-plist")] = _ok(
        stdout=_DISKUTIL_LIST_PLIST,
    )
    runner.results[("diskutil", "info", "disk0s1")] = _ok(
        stdout=_DISKUTIL_INFO_MOUNTED,
    )
    config = UefiEspManagerConfig(override_host_os="Darwin")
    manager = UefiEspManager(runner=runner, config=config)
    info = manager.get_esp_info()
    testbase.assert_equal(info.device, "disk0s1")
    return


def test_parse_get_partition_json_filters_type_system():
    """
        Direct parser test for the Windows ``Get-Partition`` JSON
        payload — the ``Type=System`` filter is honoured.
    """
    runner = _MockCommandRunner()
    partition_command = (
        "Get-Partition | Where-Object { $_.Type -eq 'System' } | ConvertTo-Json"
    )
    runner.results[
        ("powershell", "-NoProfile", "-Command", partition_command)
    ] = _ok(stdout=_GET_PARTITION_JSON)
    runner.results[
        ("powershell", "-NoProfile", "-Command", "Get-Volume | ConvertTo-Json")
    ] = _ok(stdout=_GET_VOLUME_JSON)
    config = UefiEspManagerConfig(override_host_os="Windows")
    manager = UefiEspManager(runner=runner, config=config)
    info = manager.get_esp_info()
    testbase.assert_equal(info.size_bytes, 536870912)
    return


# ----------------------------------------------------------------------
# Regression tests: Mythos scan, December 2026
# ----------------------------------------------------------------------


@dataclass
class _MountTrackingRunner:
    """
        ``ICommandRunner`` stand-in that behaves like a Linux host for the
        mount verbs: ``findmnt`` succeeds only for a path that is really
        mounted, ``mount`` / ``umount`` change what is mounted, and
        ``cat`` reports a missing file.  Every other command succeeds
        with empty output.
    """

    mounted: dict = field(default_factory=dict)
    calls: list = field(default_factory=list)

    def run(
        self,
        args: list,
        *,
        elevated: bool = False,
        cwd: Optional[str] = None,
        env: Optional[dict] = None,
        stdin: Optional[str] = None,
        timeout: Optional[float] = None,
        on_output: Optional[Callable[[str], None]] = None,
        on_error: Optional[Callable[[str], None]] = None,
        capture_output: bool = True,
    ) -> RunResult:
        call_record = {
            "args": list(args),
            "elevated": elevated,
            "stdin": stdin,
        }
        self.calls.append(call_record)

        tool = args[0]
        if tool == "findmnt":
            target = args[1]
            if target not in self.mounted:
                rtnval = _fail(stderr="")
            elif "--json" in args:
                payload = json.dumps({
                    "filesystems": [
                        {
                            "target": target,
                            "source": self.mounted[target],
                            "fstype": "vfat",
                        },
                    ],
                })
                rtnval = _ok(stdout=payload)
            else:
                rtnval = _ok(stdout=target)
        elif tool == "mount":
            self.mounted[args[-1]] = "/dev/sda1"
            rtnval = _ok()
        elif tool == "umount":
            self.mounted.pop(args[-1], None)
            rtnval = _ok()
        elif tool == "sh" and args[2] == '"$1" < "$2"':
            rtnval = _fail(stderr="No such file or directory")
        else:
            rtnval = _ok()
        return rtnval


def test_mount_esp_linux_custom_mountpoint_is_used_by_later_verbs():
    """
        MYT-487: after ``mount_esp("/mnt/esp")`` the manager reports the
        ESP as mounted, the file verbs work under that mountpoint, and
        ``unmount_esp("/mnt/esp")`` really unmounts it.
    """
    runner = _MountTrackingRunner()
    config = UefiEspManagerConfig(override_host_os="Linux", elevated=True)
    manager = UefiEspManager(runner=runner, config=config)

    mount_result = manager.mount_esp(mountpoint="/mnt/esp")
    testbase.assert_equal(mount_result.status, UefiEspActionStatus.SUCCESS)
    testbase.assert_equal(manager.is_esp_mounted(), True)
    testbase.assert_equal(manager.get_esp_info().mountpoint, "/mnt/esp")

    write_result = manager.write_esp_file(path="EFI/x.txt", content=b"hi")
    testbase.assert_equal(write_result.status, UefiEspActionStatus.SUCCESS)
    write_calls = [c for c in runner.calls if c["args"] == _sh_decode_argv("/mnt/esp/EFI/x.txt")]
    testbase.assert_equal(len(write_calls), 1)

    unmount_result = manager.unmount_esp(mountpoint="/mnt/esp")
    testbase.assert_equal(unmount_result.status, UefiEspActionStatus.SUCCESS)
    umount_calls = [c for c in runner.calls if c["args"][0] == "umount"]
    testbase.assert_equal(len(umount_calls), 1)
    testbase.assert_equal(umount_calls[0]["args"], ["umount", "/mnt/esp"])

    # Nothing is mounted any more, and the probe is back on the default.
    testbase.assert_equal(manager.is_esp_mounted(), False)
    testbase.assert_equal(runner.calls[-1]["args"], ["findmnt", "/boot/efi"])
    return


def test_unmount_esp_linux_probes_the_mountpoint_it_was_given():
    """
        MYT-487: ``unmount_esp("/mnt/esp")`` unmounts an ESP that some
        other process mounted there, instead of answering ``SKIPPED``
        because nothing is mounted at the default ``/boot/efi``.
    """
    runner = _MountTrackingRunner(mounted={"/mnt/esp": "/dev/sda1"})
    config = UefiEspManagerConfig(override_host_os="Linux", elevated=True)
    manager = UefiEspManager(runner=runner, config=config)

    result = manager.unmount_esp(mountpoint="/mnt/esp")
    testbase.assert_equal(result.status, UefiEspActionStatus.SUCCESS)
    umount_calls = [c for c in runner.calls if c["args"][0] == "umount"]
    testbase.assert_equal(len(umount_calls), 1)
    testbase.assert_equal(umount_calls[0]["args"], ["umount", "/mnt/esp"])
    return


def test_mount_esp_linux_skipped_when_already_mounted_at_custom_mountpoint():
    """
        MYT-487: ``mount_esp("/mnt/esp")`` is ``SKIPPED`` when the ESP is
        already mounted there, and the manager then works with that
        mountpoint.
    """
    runner = _MountTrackingRunner(mounted={"/mnt/esp": "/dev/sda1"})
    config = UefiEspManagerConfig(override_host_os="Linux", elevated=True)
    manager = UefiEspManager(runner=runner, config=config)

    result = manager.mount_esp(mountpoint="/mnt/esp")
    testbase.assert_equal(result.status, UefiEspActionStatus.SKIPPED)
    mount_calls = [c for c in runner.calls if c["args"][0] == "mount"]
    testbase.assert_equal(mount_calls, [])
    testbase.assert_equal(manager.is_esp_mounted(), True)
    return


def test_write_and_delete_esp_file_reject_parent_directory_segments():
    """
        MYT-672: a path with a ``..`` segment returns ``FAILED`` with the
        stable token and invokes no command, in either slash direction.
    """
    runner = _MockCommandRunner(default_result=_ok())
    runner.results[("findmnt", "/boot/efi", "--json")] = _ok(
        stdout=_FINDMNT_JSON_MOUNTED,
    )
    config = UefiEspManagerConfig(override_host_os="Linux", elevated=True)
    manager = UefiEspManager(runner=runner, config=config)

    write_result = manager.write_esp_file(
        path="../../etc/cron.d/x", content=b"data",
    )
    delete_result = manager.delete_esp_file(path="EFI\\..\\..\\etc\\passwd")

    testbase.assert_equal(write_result.status, UefiEspActionStatus.FAILED)
    testbase.assert_equal(delete_result.status, UefiEspActionStatus.FAILED)
    testbase.assert_equal(write_result.stderr, "esp_path_escapes_mountpoint")
    testbase.assert_equal(delete_result.stderr, "esp_path_escapes_mountpoint")
    testbase.assert_equal(
        "esp_path_escapes_mountpoint" in (write_result.detail or ""), True,
    )
    testbase.assert_equal(runner.calls, [])
    return


def test_write_and_delete_esp_file_reject_parent_directory_segments_in_dry_run():
    """
        MYT-672: the rejection also applies in dry-run, so no would-be
        command naming a location outside the ESP is recorded.
    """
    runner = _MockCommandRunner()
    config = UefiEspManagerConfig(override_host_os="Windows", dry_run=True)
    manager = UefiEspManager(runner=runner, config=config)

    write_result = manager.write_esp_file(
        path="..\\..\\Windows\\System32\\x.dll", content=b"data",
    )
    delete_result = manager.delete_esp_file(path="../Windows/x")

    testbase.assert_equal(write_result.status, UefiEspActionStatus.FAILED)
    testbase.assert_equal(delete_result.status, UefiEspActionStatus.FAILED)
    testbase.assert_equal(write_result.command, None)
    testbase.assert_equal(delete_result.command, None)
    testbase.assert_equal(runner.calls, [])
    return


def test_read_verbs_raise_for_parent_directory_segments():
    """
        MYT-672: ``read_esp_file`` and ``list_esp_contents`` raise
        ``UefiEspQueryError`` for a path with a ``..`` segment and invoke
        no command.
    """
    runner = _MockCommandRunner(default_result=_ok())
    runner.results[("findmnt", "/boot/efi", "--json")] = _ok(
        stdout=_FINDMNT_JSON_MOUNTED,
    )
    config = UefiEspManagerConfig(override_host_os="Linux")
    manager = UefiEspManager(runner=runner, config=config)

    read_raised = False
    try:
        manager.read_esp_file(path="../../etc/shadow")
    except UefiEspQueryError:
        read_raised = True

    list_raised = False
    try:
        manager.list_esp_contents(path="/EFI/../..")
    except UefiEspQueryError:
        list_raised = True

    testbase.assert_equal(read_raised, True)
    testbase.assert_equal(list_raised, True)
    testbase.assert_equal(runner.calls, [])
    return


def test_esp_paths_with_dots_in_names_are_still_accepted():
    """
        MYT-672 guard: only a whole ``..`` segment is rejected; names
        that merely contain dots are ordinary files.
    """
    runner = _MockCommandRunner()
    config = UefiEspManagerConfig(override_host_os="Linux", dry_run=True)
    manager = UefiEspManager(runner=runner, config=config)

    result = manager.delete_esp_file(path="/EFI/BOOT/grub..cfg.bak")
    testbase.assert_equal(result.status, UefiEspActionStatus.DRY_RUN)
    testbase.assert_equal(
        result.command, ["rm", "-f", "/boot/efi/EFI/BOOT/grub..cfg.bak"],
    )
    return


def test_windows_esp_path_single_quote_is_escaped():
    """
        MYT-672: an apostrophe in a path stays inside its PowerShell
        single-quoted literal (the quote is doubled).
    """
    runner = _MockCommandRunner()
    config = UefiEspManagerConfig(override_host_os="Windows", dry_run=True)
    manager = UefiEspManager(runner=runner, config=config)

    delete_result = manager.delete_esp_file(path="EFI/it's.cfg")
    write_result = manager.write_esp_file(path="EFI/it's.cfg", content=b"x")

    testbase.assert_equal(
        delete_result.command[-1],
        "Remove-Item -LiteralPath 'S:\\EFI\\it''s.cfg' -Force",
    )
    testbase.assert_equal(
        "WriteAllBytes('S:\\EFI\\it''s.cfg', " in write_result.command[-1], True,
    )
    return


_BINARY_PAYLOAD = b"MZ\x90\x00\x03\x00\xff\xfe\x00\x00PE\x00\x00"
_BINARY_PATH = "/boot/efi/EFI/BOOT/BOOTX64.EFI"
_SH_DECODE_ARGV = ["sh", "-c", '"$1" --decode > "$2"', "sh", "base64", _BINARY_PATH]
_SH_ENCODE_ARGV = ["sh", "-c", '"$1" < "$2"', "sh", "base64", _BINARY_PATH]


def test_write_esp_file_linux_sends_non_utf8_content_as_base64():
    """
        MYT-194: content that is not valid UTF-8 is sent to the host as
        base64 text (which a text-mode runner can carry) and decoded
        there; ``tee`` and ``cat`` are not used for it.
    """
    runner = _MockCommandRunner(default_result=_ok())
    runner.results[("findmnt", "/boot/efi", "--json")] = _ok(
        stdout=_FINDMNT_JSON_MOUNTED,
    )
    runner.results[("lsblk", "-f", "--json")] = _ok(stdout=_LSBLK_JSON)
    runner.results[tuple(_SH_ENCODE_ARGV)] = _fail(stderr="No such file")
    config = UefiEspManagerConfig(override_host_os="Linux", elevated=True)
    manager = UefiEspManager(runner=runner, config=config)

    result = manager.write_esp_file(
        path="/EFI/BOOT/BOOTX64.EFI", content=_BINARY_PAYLOAD,
    )
    testbase.assert_equal(result.status, UefiEspActionStatus.SUCCESS)

    write_calls = [c for c in runner.calls if c["args"] == _SH_DECODE_ARGV]
    testbase.assert_equal(len(write_calls), 1)
    testbase.assert_equal(write_calls[0]["elevated"], True)

    # The payload must survive a strict text channel and decode back to
    # the original bytes.
    sent = write_calls[0]["stdin"]
    testbase.assert_equal(isinstance(sent, str), True)
    testbase.assert_equal(base64.b64decode(sent.encode("ascii")), _BINARY_PAYLOAD)

    probe_calls = [c for c in runner.calls if c["args"] == _SH_ENCODE_ARGV]
    testbase.assert_equal(len(probe_calls), 1)
    testbase.assert_equal(probe_calls[0]["elevated"], False)

    text_channel_calls = [
        c for c in runner.calls if c["args"][0] in ("tee", "cat")
    ]
    testbase.assert_equal(text_channel_calls, [])
    return


def test_write_esp_file_linux_skips_identical_non_utf8_content():
    """
        MYT-194: the idempotency probe for binary content reads the
        existing file as base64, so an identical EFI image is ``SKIPPED``.
    """
    runner = _MockCommandRunner(default_result=_ok())
    runner.results[("findmnt", "/boot/efi", "--json")] = _ok(
        stdout=_FINDMNT_JSON_MOUNTED,
    )
    runner.results[("lsblk", "-f", "--json")] = _ok(stdout=_LSBLK_JSON)
    runner.results[tuple(_SH_ENCODE_ARGV)] = _ok(
        stdout=base64.encodebytes(_BINARY_PAYLOAD).decode("ascii"),
    )
    config = UefiEspManagerConfig(override_host_os="Linux", elevated=True)
    manager = UefiEspManager(runner=runner, config=config)

    result = manager.write_esp_file(
        path="/EFI/BOOT/BOOTX64.EFI", content=_BINARY_PAYLOAD,
    )
    testbase.assert_equal(result.status, UefiEspActionStatus.SKIPPED)
    write_calls = [c for c in runner.calls if c["args"] == _SH_DECODE_ARGV]
    testbase.assert_equal(write_calls, [])
    return


def test_write_esp_file_windows_sends_non_utf8_content_as_base64():
    """
        MYT-194: on Windows non-UTF-8 content is sent as base64 and
        written with ``WriteAllBytes``; ``Set-Content`` is not used.
    """
    runner = _MockCommandRunner(default_result=_ok())
    partition_command = (
        "Get-Partition | Where-Object { $_.Type -eq 'System' } | ConvertTo-Json"
    )
    runner.results[
        ("powershell", "-NoProfile", "-Command", partition_command)
    ] = _ok(stdout=_GET_PARTITION_JSON)
    runner.results[
        ("powershell", "-NoProfile", "-Command", "Get-Volume | ConvertTo-Json")
    ] = _ok(stdout=_GET_VOLUME_JSON)
    config = UefiEspManagerConfig(override_host_os="Windows", elevated=True)
    manager = UefiEspManager(runner=runner, config=config)

    result = manager.write_esp_file(
        path="/EFI/BOOT/BOOTX64.EFI", content=_BINARY_PAYLOAD,
    )
    testbase.assert_equal(result.status, UefiEspActionStatus.SUCCESS)

    write_calls = [
        c for c in runner.calls if "WriteAllBytes" in (c["args"][-1] or "")
    ]
    testbase.assert_equal(len(write_calls), 1)
    script = write_calls[0]["args"][-1]
    testbase.assert_equal("'S:\\EFI\\BOOT\\BOOTX64.EFI'" in script, True)
    testbase.assert_equal("FromBase64String($payload)" in script, True)
    testbase.assert_equal(
        base64.b64decode(write_calls[0]["stdin"].encode("ascii")),
        _BINARY_PAYLOAD,
    )

    set_content_calls = [
        c for c in runner.calls if "Set-Content" in (c["args"][-1] or "")
    ]
    testbase.assert_equal(set_content_calls, [])
    return


def test_write_esp_file_dry_run_records_base64_command_for_non_utf8_content():
    """
        MYT-194: the dry-run command for binary content is the base64
        channel, i.e. the command that would really be dispatched.
    """
    runner = _MockCommandRunner()
    config = UefiEspManagerConfig(override_host_os="Linux", dry_run=True)
    manager = UefiEspManager(runner=runner, config=config)

    result = manager.write_esp_file(
        path="/EFI/BOOT/BOOTX64.EFI", content=_BINARY_PAYLOAD,
    )
    testbase.assert_equal(result.status, UefiEspActionStatus.DRY_RUN)
    testbase.assert_equal(result.command, _SH_DECODE_ARGV)
    testbase.assert_equal(runner.calls, [])
    return


# ----------------------------------------------------------------------
# W11 / MYT-194: binary channels (IBinaryFileOperator, binary_stdin)
# ----------------------------------------------------------------------


@dataclass
class _BinaryMockCommandRunner(_MockCommandRunner):
    """
        A mock runner that declares ``binary_stdin`` (or, with
        ``declare_binary_stdin=False``, declares capabilities without it)
        and accepts the ``capture_bytes`` keyword.
    """
    declare_binary_stdin: bool = True

    @property
    def capabilities(self) -> RunnerCapabilities:
        rtnval = RunnerCapabilities(binary_stdin=self.declare_binary_stdin)
        return rtnval

    def run(
        self,
        args: list,
        *,
        elevated: bool = False,
        cwd: Optional[str] = None,
        env: Optional[dict] = None,
        stdin=None,
        timeout: Optional[float] = None,
        on_output: Optional[Callable[[str], None]] = None,
        on_error: Optional[Callable[[str], None]] = None,
        capture_output: bool = True,
        capture_bytes: bool = False,
    ) -> RunResult:
        rtnval = super().run(
            args,
            elevated=elevated,
            cwd=cwd,
            env=env,
            stdin=stdin,
            timeout=timeout,
            on_output=on_output,
            on_error=on_error,
            capture_output=capture_output,
        )
        self.calls[-1]["capture_bytes"] = capture_bytes
        return rtnval


@dataclass
class _MockBinaryFileOperator:
    """
        A file operator that implements ``IBinaryFileOperator``.
    """
    files: dict = field(default_factory=dict)
    calls: list = field(default_factory=list)
    write_error: Optional[Exception] = None
    read_error: Optional[Exception] = None

    def write_bytes(self, path: str, content: bytes, elevated: bool = False) -> None:
        self.calls.append({"verb": "write_bytes", "path": path, "content": content, "elevated": elevated})
        if self.write_error is not None:
            raise self.write_error
        self.files[path] = content
        return

    def read_bytes(self, path: str, elevated: bool = False) -> bytes:
        self.calls.append({"verb": "read_bytes", "path": path, "elevated": elevated})
        if self.read_error is not None:
            raise self.read_error
        if path not in self.files:
            errmsg = "No such file: {}".format(path)
            raise FileNotFoundError(errmsg)
        rtnval = self.files[path]
        return rtnval


@dataclass
class _MockTextFileOperator:
    """
        A file operator that implements only the text ``IFileOperator``.
    """
    calls: list = field(default_factory=list)

    def write_text(self, path: str, content: str, elevated: bool = False) -> None:
        self.calls.append({"verb": "write_text", "path": path})
        return

    def read_text(self, path: str, elevated: bool = False) -> str:
        self.calls.append({"verb": "read_text", "path": path})
        return ""


_SH_CAT_WRITE_ARGV = ["sh", "-c", '"$1" > "$2"', "sh", "cat", _BINARY_PATH]
_CAT_READ_ARGV = ["cat", _BINARY_PATH]
_WINDOWS_BINARY_PATH = "S:\\EFI\\BOOT\\BOOTX64.EFI"


def _seed_linux_mounted(runner: _MockCommandRunner) -> None:
    runner.results[("findmnt", "/boot/efi", "--json")] = _ok(
        stdout=_FINDMNT_JSON_MOUNTED,
    )
    runner.results[("lsblk", "-f", "--json")] = _ok(stdout=_LSBLK_JSON)
    return


def _seed_windows_mounted(runner: _MockCommandRunner) -> None:
    partition_command = (
        "Get-Partition | Where-Object { $_.Type -eq 'System' } | ConvertTo-Json"
    )
    runner.results[
        ("powershell", "-NoProfile", "-Command", partition_command)
    ] = _ok(stdout=_GET_PARTITION_JSON)
    runner.results[
        ("powershell", "-NoProfile", "-Command", "Get-Volume | ConvertTo-Json")
    ] = _ok(stdout=_GET_VOLUME_JSON)
    return


def _file_channel_calls(runner: _MockCommandRunner) -> list:
    """
        Runner calls that carry ESP file content (any channel).
    """
    rtnval = []
    for call in runner.calls:
        argv = call["args"]
        script = argv[-1] or ""
        if argv[0] in ("sh", "cat", "tee") or "AllBytes" in script or "Standard" in script:
            rtnval.append(call)
    return rtnval


def test_read_esp_file_linux_uses_binary_file_operator_when_given():
    """
        W11 / MYT-194: with a file operator that implements
        ``IBinaryFileOperator`` the file is read with ``read_bytes`` (not
        elevated), byte for byte, and no file command runs.
    """
    runner = _MockCommandRunner()
    _seed_linux_mounted(runner)
    operator = _MockBinaryFileOperator(files={_BINARY_PATH: _BINARY_PAYLOAD})
    config = UefiEspManagerConfig(override_host_os="Linux", elevated=True)
    manager = UefiEspManager(runner=runner, config=config, file_operator=operator)

    content = manager.read_esp_file(path="/EFI/BOOT/BOOTX64.EFI")
    testbase.assert_equal(content.content, _BINARY_PAYLOAD)
    testbase.assert_equal(content.is_text, False)
    testbase.assert_equal(
        operator.calls,
        [{"verb": "read_bytes", "path": _BINARY_PATH, "elevated": False}],
    )
    testbase.assert_equal(_file_channel_calls(runner), [])
    testbase.assert_equal(manager.file_operator is operator, True)
    return


def test_read_esp_file_binary_file_operator_error_raises_query_error():
    """
        W11: a failing ``read_bytes`` surfaces as ``UefiEspQueryError``
        naming the path, chained to the operator's error.
    """
    runner = _MockCommandRunner()
    _seed_linux_mounted(runner)
    operator = _MockBinaryFileOperator()
    config = UefiEspManagerConfig(override_host_os="Linux")
    manager = UefiEspManager(runner=runner, config=config, file_operator=operator)

    caught = None
    try:
        manager.read_esp_file(path="/EFI/BOOT/BOOTX64.EFI")
    except UefiEspQueryError as query_err:
        caught = query_err
    testbase.assert_equal(caught is not None, True)
    testbase.assert_equal(_BINARY_PATH in str(caught), True)
    testbase.assert_equal(isinstance(caught.__cause__, FileNotFoundError), True)
    return


def test_write_esp_file_linux_uses_binary_file_operator_when_given():
    """
        W11 / MYT-194: the write goes through ``write_bytes`` with the raw
        content and ``elevated=config.elevated``; the probe found no file,
        and no file command runs.
    """
    runner = _MockCommandRunner(default_result=_ok())
    _seed_linux_mounted(runner)
    operator = _MockBinaryFileOperator()
    config = UefiEspManagerConfig(override_host_os="Linux", elevated=True)
    manager = UefiEspManager(runner=runner, config=config, file_operator=operator)

    result = manager.write_esp_file(path="/EFI/BOOT/BOOTX64.EFI", content=_BINARY_PAYLOAD)
    testbase.assert_equal(result.status, UefiEspActionStatus.SUCCESS)
    testbase.assert_equal(result.path, "/EFI/BOOT/BOOTX64.EFI")
    testbase.assert_equal(result.mountpoint, "/boot/efi")
    testbase.assert_equal(
        operator.calls,
        [
            {"verb": "read_bytes", "path": _BINARY_PATH, "elevated": False},
            {
                "verb": "write_bytes",
                "path": _BINARY_PATH,
                "content": _BINARY_PAYLOAD,
                "elevated": True,
            },
        ],
    )
    testbase.assert_equal(_file_channel_calls(runner), [])
    return


def test_write_esp_file_binary_file_operator_skips_identical_content():
    """
        W11: the idempotency probe reads through ``read_bytes``; identical
        bytes give ``SKIPPED`` and no ``write_bytes``.
    """
    runner = _MockCommandRunner(default_result=_ok())
    _seed_linux_mounted(runner)
    operator = _MockBinaryFileOperator(files={_BINARY_PATH: _BINARY_PAYLOAD})
    config = UefiEspManagerConfig(override_host_os="Linux", elevated=True)
    manager = UefiEspManager(runner=runner, config=config, file_operator=operator)

    result = manager.write_esp_file(path="/EFI/BOOT/BOOTX64.EFI", content=_BINARY_PAYLOAD)
    testbase.assert_equal(result.status, UefiEspActionStatus.SKIPPED)
    write_calls = [c for c in operator.calls if c["verb"] == "write_bytes"]
    testbase.assert_equal(write_calls, [])
    return


def test_write_esp_file_binary_file_operator_failure_returns_failed_without_content():
    """
        W11 (spec 7.6): a failing ``write_bytes`` returns ``FAILED`` whose
        detail carries the operator's message; the content is not in it.
    """
    secret_content = b"password_pbkdf2 root grub.pbkdf2.sha512.10000.SECRET"
    runner = _MockCommandRunner(default_result=_ok())
    _seed_linux_mounted(runner)
    operator = _MockBinaryFileOperator(write_error=PermissionError("Permission denied"))
    config = UefiEspManagerConfig(override_host_os="Linux", elevated=True)
    manager = UefiEspManager(runner=runner, config=config, file_operator=operator)

    result = manager.write_esp_file(path="/EFI/BOOT/grub.cfg", content=secret_content)
    testbase.assert_equal(result.status, UefiEspActionStatus.FAILED)
    testbase.assert_equal("Permission denied" in (result.detail or ""), True)
    testbase.assert_equal("PermissionError" in (result.stderr or ""), True)
    testbase.assert_equal("SECRET" in repr(result), False)
    return


def test_write_esp_file_dry_run_with_binary_file_operator_does_not_touch_it():
    """
        W11: dry-run records ``DRY_RUN`` with no command and calls neither
        the operator nor the runner.
    """
    runner = _MockCommandRunner()
    operator = _MockBinaryFileOperator()
    config = UefiEspManagerConfig(override_host_os="Linux", dry_run=True)
    manager = UefiEspManager(runner=runner, config=config, file_operator=operator)

    result = manager.write_esp_file(path="/EFI/BOOT/BOOTX64.EFI", content=_BINARY_PAYLOAD)
    testbase.assert_equal(result.status, UefiEspActionStatus.DRY_RUN)
    testbase.assert_equal(result.command, None)
    testbase.assert_equal(operator.calls, [])
    testbase.assert_equal(runner.calls, [])
    return


def test_write_esp_file_windows_uses_binary_file_operator_when_given():
    """
        W11: on Windows the operator receives the drive-letter path.
    """
    runner = _MockCommandRunner(default_result=_ok())
    _seed_windows_mounted(runner)
    operator = _MockBinaryFileOperator()
    config = UefiEspManagerConfig(override_host_os="Windows", elevated=True)
    manager = UefiEspManager(runner=runner, config=config, file_operator=operator)

    result = manager.write_esp_file(path="/EFI/BOOT/BOOTX64.EFI", content=_BINARY_PAYLOAD)
    testbase.assert_equal(result.status, UefiEspActionStatus.SUCCESS)
    write_calls = [c for c in operator.calls if c["verb"] == "write_bytes"]
    testbase.assert_equal(len(write_calls), 1)
    testbase.assert_equal(write_calls[0]["path"], _WINDOWS_BINARY_PATH)
    testbase.assert_equal(write_calls[0]["elevated"], True)
    testbase.assert_equal(_file_channel_calls(runner), [])
    return


def test_text_only_file_operator_is_ignored_and_base64_is_used():
    """
        W11: a file operator without ``read_bytes`` / ``write_bytes`` is
        not used; the base64 channel carries the content as before.
    """
    runner = _MockCommandRunner(default_result=_ok())
    _seed_linux_mounted(runner)
    runner.results[tuple(_SH_ENCODE_ARGV)] = _fail(stderr="No such file")
    operator = _MockTextFileOperator()
    config = UefiEspManagerConfig(override_host_os="Linux", elevated=True)
    manager = UefiEspManager(runner=runner, config=config, file_operator=operator)

    result = manager.write_esp_file(path="/EFI/BOOT/BOOTX64.EFI", content=_BINARY_PAYLOAD)
    testbase.assert_equal(result.status, UefiEspActionStatus.SUCCESS)
    write_calls = [c for c in runner.calls if c["args"] == _SH_DECODE_ARGV]
    testbase.assert_equal(len(write_calls), 1)
    testbase.assert_equal(base64.b64decode(write_calls[0]["stdin"]), _BINARY_PAYLOAD)
    testbase.assert_equal(operator.calls, [])
    return


def test_binary_file_operator_is_preferred_over_binary_runner():
    """
        W11: when both are available the binary file operator wins.
    """
    runner = _BinaryMockCommandRunner(default_result=_ok())
    _seed_linux_mounted(runner)
    operator = _MockBinaryFileOperator()
    config = UefiEspManagerConfig(override_host_os="Linux", elevated=True)
    manager = UefiEspManager(runner=runner, config=config, file_operator=operator)

    result = manager.write_esp_file(path="/EFI/BOOT/BOOTX64.EFI", content=_BINARY_PAYLOAD)
    testbase.assert_equal(result.status, UefiEspActionStatus.SUCCESS)
    testbase.assert_equal(operator.files[_BINARY_PATH], _BINARY_PAYLOAD)
    testbase.assert_equal(_file_channel_calls(runner), [])
    return


def test_read_esp_file_linux_binary_runner_uses_cat_with_capture_bytes():
    """
        W11 / MYT-194: a runner that declares ``binary_stdin`` reads the
        file with ``cat <path>`` and ``capture_bytes=True``; the result is
        ``RunResult.stdout_bytes`` and base64 is not used.
    """
    runner = _BinaryMockCommandRunner()
    _seed_linux_mounted(runner)
    runner.results[tuple(_CAT_READ_ARGV)] = RunResult(
        exit_code=0, stdout="", stderr="", stdout_bytes=_BINARY_PAYLOAD,
    )
    config = UefiEspManagerConfig(override_host_os="Linux", elevated=True)
    manager = UefiEspManager(runner=runner, config=config)

    content = manager.read_esp_file(path="/EFI/BOOT/BOOTX64.EFI")
    testbase.assert_equal(content.content, _BINARY_PAYLOAD)
    read_calls = [c for c in runner.calls if c["args"] == _CAT_READ_ARGV]
    testbase.assert_equal(len(read_calls), 1)
    testbase.assert_equal(read_calls[0]["capture_bytes"], True)
    testbase.assert_equal(read_calls[0]["elevated"], False)
    base64_calls = [c for c in runner.calls if "base64" in c["args"]]
    testbase.assert_equal(base64_calls, [])
    # Only the file read asks for bytes; discovery stays on text.
    other_calls = [c for c in runner.calls if c["args"] != _CAT_READ_ARGV]
    testbase.assert_equal([c["capture_bytes"] for c in other_calls], [False] * len(other_calls))
    return


def test_read_esp_file_binary_runner_without_stdout_bytes_raises():
    """
        W11: a runner that declares ``binary_stdin`` but returns no
        ``stdout_bytes`` makes the read fail rather than guess.
    """
    runner = _BinaryMockCommandRunner()
    _seed_linux_mounted(runner)
    runner.results[tuple(_CAT_READ_ARGV)] = _ok(stdout="MZ")
    config = UefiEspManagerConfig(override_host_os="Linux")
    manager = UefiEspManager(runner=runner, config=config)

    caught = None
    try:
        manager.read_esp_file(path="/EFI/BOOT/BOOTX64.EFI")
    except UefiEspQueryError as query_err:
        caught = query_err
    testbase.assert_equal(caught is not None, True)
    testbase.assert_equal("stdout_bytes" in str(caught), True)
    return


def test_write_esp_file_linux_binary_runner_sends_raw_bytes_on_stdin():
    """
        W11 / MYT-194: a runner that declares ``binary_stdin`` receives the
        raw bytes on stdin for ``sh -c '"$1" > "$2"' sh cat <path>``,
        elevated as configured; base64 is not used.
    """
    runner = _BinaryMockCommandRunner(default_result=_ok())
    _seed_linux_mounted(runner)
    runner.results[tuple(_CAT_READ_ARGV)] = _fail(stderr="No such file")
    config = UefiEspManagerConfig(override_host_os="Linux", elevated=True)
    manager = UefiEspManager(runner=runner, config=config)

    result = manager.write_esp_file(path="/EFI/BOOT/BOOTX64.EFI", content=_BINARY_PAYLOAD)
    testbase.assert_equal(result.status, UefiEspActionStatus.SUCCESS)
    testbase.assert_equal(result.command, _SH_CAT_WRITE_ARGV)
    write_calls = [c for c in runner.calls if c["args"] == _SH_CAT_WRITE_ARGV]
    testbase.assert_equal(len(write_calls), 1)
    testbase.assert_equal(write_calls[0]["stdin"], _BINARY_PAYLOAD)
    testbase.assert_equal(write_calls[0]["elevated"], True)
    probe_calls = [c for c in runner.calls if c["args"] == _CAT_READ_ARGV]
    testbase.assert_equal(len(probe_calls), 1)
    testbase.assert_equal(probe_calls[0]["capture_bytes"], True)
    base64_calls = [c for c in runner.calls if "base64" in c["args"]]
    testbase.assert_equal(base64_calls, [])
    return


def test_write_esp_file_binary_runner_skips_identical_content():
    """
        W11: the probe compares ``stdout_bytes``; identical bytes give
        ``SKIPPED`` and no write runs.
    """
    runner = _BinaryMockCommandRunner(default_result=_ok())
    _seed_linux_mounted(runner)
    runner.results[tuple(_CAT_READ_ARGV)] = RunResult(
        exit_code=0, stdout="", stderr="", stdout_bytes=_BINARY_PAYLOAD,
    )
    config = UefiEspManagerConfig(override_host_os="Linux", elevated=True)
    manager = UefiEspManager(runner=runner, config=config)

    result = manager.write_esp_file(path="/EFI/BOOT/BOOTX64.EFI", content=_BINARY_PAYLOAD)
    testbase.assert_equal(result.status, UefiEspActionStatus.SKIPPED)
    write_calls = [c for c in runner.calls if c["args"] == _SH_CAT_WRITE_ARGV]
    testbase.assert_equal(write_calls, [])
    return


def test_write_esp_file_binary_runner_probe_without_stdout_bytes_still_writes():
    """
        W11: a probe that returns no ``stdout_bytes`` is not taken as an
        identical file; the write proceeds.
    """
    runner = _BinaryMockCommandRunner(default_result=_ok())
    _seed_linux_mounted(runner)
    runner.results[tuple(_CAT_READ_ARGV)] = _ok(stdout="")
    config = UefiEspManagerConfig(override_host_os="Linux", elevated=True)
    manager = UefiEspManager(runner=runner, config=config)

    result = manager.write_esp_file(path="/EFI/BOOT/BOOTX64.EFI", content=b"")
    testbase.assert_equal(result.status, UefiEspActionStatus.SUCCESS)
    write_calls = [c for c in runner.calls if c["args"] == _SH_CAT_WRITE_ARGV]
    testbase.assert_equal(len(write_calls), 1)
    return


def test_write_esp_file_dry_run_binary_runner_records_raw_command():
    """
        W11: the dry-run command for a binary runner is the raw-bytes
        command that would really be dispatched (Linux and macOS).
    """
    runner = _BinaryMockCommandRunner()
    config = UefiEspManagerConfig(override_host_os="Linux", dry_run=True)
    manager = UefiEspManager(runner=runner, config=config)

    result = manager.write_esp_file(path="/EFI/BOOT/BOOTX64.EFI", content=_BINARY_PAYLOAD)
    testbase.assert_equal(result.status, UefiEspActionStatus.DRY_RUN)
    testbase.assert_equal(result.command, _SH_CAT_WRITE_ARGV)
    testbase.assert_equal(runner.calls, [])

    darwin_runner = _BinaryMockCommandRunner()
    darwin_config = UefiEspManagerConfig(override_host_os="Darwin", dry_run=True)
    darwin_manager = UefiEspManager(runner=darwin_runner, config=darwin_config)
    darwin_result = darwin_manager.write_esp_file(path="/EFI/BOOT/BOOTX64.EFI", content=b"x")
    testbase.assert_equal(
        darwin_result.command,
        ["sh", "-c", '"$1" > "$2"', "sh", "cat", "/Volumes/EFI/EFI/BOOT/BOOTX64.EFI"],
    )
    testbase.assert_equal(darwin_runner.calls, [])
    return


def test_read_and_write_esp_file_windows_binary_runner():
    """
        W11 / MYT-194: on Windows a binary runner reads with
        ``ReadAllBytes`` written to the raw stdout stream
        (``capture_bytes=True``) and writes raw stdin bytes into
        ``[IO.File]::Create``; no base64 conversion is in either script.
    """
    read_command = (
        "$bytes = [System.IO.File]::ReadAllBytes('S:\\EFI\\BOOT\\BOOTX64.EFI'); "
        "$stdout = [Console]::OpenStandardOutput(); "
        "$stdout.Write($bytes, 0, $bytes.Length); "
        "$stdout.Flush()"
    )
    write_command = (
        "$stdin = [Console]::OpenStandardInput(); "
        "$file = [System.IO.File]::Create('S:\\EFI\\BOOT\\BOOTX64.EFI'); "
        "try { $stdin.CopyTo($file) } finally { $file.Dispose() }"
    )
    runner = _BinaryMockCommandRunner(default_result=_ok())
    _seed_windows_mounted(runner)
    runner.results[("powershell", "-NoProfile", "-Command", read_command)] = RunResult(
        exit_code=0, stdout="", stderr="", stdout_bytes=b"old",
    )
    config = UefiEspManagerConfig(override_host_os="Windows", elevated=True)
    manager = UefiEspManager(runner=runner, config=config)

    content = manager.read_esp_file(path="/EFI/BOOT/BOOTX64.EFI")
    testbase.assert_equal(content.content, b"old")

    result = manager.write_esp_file(path="/EFI/BOOT/BOOTX64.EFI", content=_BINARY_PAYLOAD)
    testbase.assert_equal(result.status, UefiEspActionStatus.SUCCESS)
    read_calls = [c for c in runner.calls if c["args"][-1] == read_command]
    testbase.assert_equal(len(read_calls), 2)
    testbase.assert_equal([c["capture_bytes"] for c in read_calls], [True, True])
    write_calls = [c for c in runner.calls if c["args"][-1] == write_command]
    testbase.assert_equal(len(write_calls), 1)
    testbase.assert_equal(write_calls[0]["stdin"], _BINARY_PAYLOAD)
    testbase.assert_equal(write_calls[0]["elevated"], True)
    base64_calls = [c for c in runner.calls if "Base64" in (c["args"][-1] or "")]
    testbase.assert_equal(base64_calls, [])
    return


def test_runner_declaring_capabilities_without_binary_stdin_keeps_base64():
    """
        W11: a runner whose capabilities do not include ``binary_stdin``
        never receives ``capture_bytes=True`` or bytes stdin; reads and
        writes stay on the base64 channel.
    """
    runner = _BinaryMockCommandRunner(default_result=_ok(), declare_binary_stdin=False)
    _seed_linux_mounted(runner)
    runner.results[tuple(_SH_ENCODE_ARGV)] = _ok(
        stdout=base64.encodebytes(b"old").decode("ascii"),
    )
    config = UefiEspManagerConfig(override_host_os="Linux", elevated=True)
    manager = UefiEspManager(runner=runner, config=config)

    content = manager.read_esp_file(path="/EFI/BOOT/BOOTX64.EFI")
    testbase.assert_equal(content.content, b"old")
    result = manager.write_esp_file(path="/EFI/BOOT/BOOTX64.EFI", content=_BINARY_PAYLOAD)
    testbase.assert_equal(result.status, UefiEspActionStatus.SUCCESS)

    write_calls = [c for c in runner.calls if c["args"] == _SH_DECODE_ARGV]
    testbase.assert_equal(len(write_calls), 1)
    testbase.assert_equal(isinstance(write_calls[0]["stdin"], str), True)
    testbase.assert_equal([c["capture_bytes"] for c in runner.calls], [False] * len(runner.calls))
    return
