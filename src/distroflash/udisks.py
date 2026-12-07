"""UDisks2 D-Bus transport. Privileged operations are authorized by Polkit.

API: https://storaged.org/doc/udisks2-api/latest/
FD passing: https://docs.gtk.org/gio/method.DBusConnection.call_with_unix_fd_list_sync.html
"""
from contextlib import contextmanager
from pathlib import Path
import os
import time
from gi.repository import Gio, GLib
from .i18n import tr
from .boot import BOOT_PART_BYTES

BUS = "org.freedesktop.UDisks2"
BASE = "/org/freedesktop/UDisks2"


def options(**values):
    return {k.replace("_", "-"): GLib.Variant(
        "b" if isinstance(v, bool) else "i" if isinstance(v, int) else "s", v)
        for k, v in values.items()}


class UDisks:
    def __init__(self):
        self.bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)

    def call(self, path, interface, method, signature=None, values=(), fds=None):
        parameters = GLib.Variant(signature, values) if signature else None
        # Never cancel a daemon-side mutation mid-flight: wait for the result,
        # then honor cooperative cancellation before starting the next phase.
        reply, output = self.bus.call_with_unix_fd_list_sync(
            BUS, path, BUS + "." + interface, method, parameters, None,
            Gio.DBusCallFlags.ALLOW_INTERACTIVE_AUTHORIZATION, 3600000, fds, None)
        return reply.unpack(), output

    def objects(self):
        return self.bus.call_sync(BUS, BASE, "org.freedesktop.DBus.ObjectManager",
                                 "GetManagedObjects", None, None, Gio.DBusCallFlags.NONE,
                                 15000, None).unpack()[0]

    def properties(self, path, interface):
        return self.objects()[path][BUS + "." + interface]

    def wait_interface(self, path, interface):
        for _ in range(100):
            obj = self.objects().get(path, {})
            if BUS + "." + interface in obj:
                return obj[BUS + "." + interface]
            time.sleep(0.1)
        raise RuntimeError(tr('Device not ready: ') + interface)

    def block_path(self, number):
        for path, interfaces in self.objects().items():
            if interfaces.get(BUS + ".Block", {}).get("DeviceNumber") == number:
                return path
        raise RuntimeError(tr('The device is no longer available in UDisks2.'))

    def mount(self, path, readonly=False):
        self.wait_interface(path, "Filesystem")
        opts = options(options="ro,nosuid,nodev,noexec" if readonly else "rw,nosuid,nodev,noexec")
        for attempt in range(3):
            filesystem = self.properties(path, "Filesystem")
            if filesystem.get("MountPoints"):
                if readonly and self.properties(path, "Block").get("ReadOnly"):
                    # Adopt a readonly ISO automount. Unmounting it can make
                    # the desktop detach the loop before a replacement Mount.
                    return Path(os.fsdecode(bytes(filesystem["MountPoints"][0]).rstrip(b"\0")))
                self.unmount(path)
            try:
                result, _ = self.call(path, "Filesystem", "Mount", "(a{sv})", (opts,))
                return Path(result[0])
            except GLib.Error as error:
                if (Gio.DBusError.get_remote_error(error) != BUS + ".Error.AlreadyMounted"
                        or attempt == 2):
                    raise
        raise RuntimeError(tr('Mount operation did not complete.'))

    def unmount(self, path):
        # A file manager or indexer may be reading a freshly mounted volume.
        for attempt in range(20):
            try:
                self.call(path, "Filesystem", "Unmount", "(a{sv})", ({},))
                return
            except GLib.Error as error:
                if (Gio.DBusError.get_remote_error(error) != BUS + ".Error.DeviceBusy"
                        or attempt == 19):
                    raise
                time.sleep(0.5)

    @contextmanager
    def mounted_iso(self, fd):
        descriptors = Gio.UnixFDList.new()
        handle = descriptors.append(fd)
        result, _ = self.call(BASE + "/Manager", "Manager", "LoopSetup", "(ha{sv})",
                              (handle, options(read_only=True, no_part_scan=True)), descriptors)
        loop = result[0]
        number = self.properties(loop, "Block")["DeviceNumber"]
        backing = Path("/sys/dev/block")/f"{os.major(number)}:{os.minor(number)}"/"loop/backing_file"
        expected_backing = backing.read_text()
        try:
            yield self.mount(loop, readonly=True)
        finally:
            # Also handles automounts when our own Mount call failed. Detaching
            # a mounted loop merely requests autoclear and would leak a mount.
            interfaces = self.objects().get(loop, {})
            if interfaces.get(BUS + ".Filesystem", {}).get("MountPoints"):
                self.unmount(loop)
            # The desktop may have detached it as part of Unmount already.
            if backing.exists() and backing.read_text() == expected_backing:
                self.call(loop, "Loop", "Delete", "(a{sv})", ({},))

    def open_device(self, path):
        result, descriptors = self.call(path, "Block", "OpenDevice", "(sa{sv})",
                                        ("rw", options(flags=os.O_EXCL | os.O_CLOEXEC)))
        return descriptors.get(result[0])

    def format_windows(self, path, guard, checkpoint):
        guard()
        checkpoint()
        self.call(path, "Block", "Format", "(sa{sv})", ("gpt", {}))
        checkpoint()
        self.wait_interface(path, "PartitionTable")
        guard()
        mib = 1024**2
        size = self.properties(path, "Block")["Size"]
        boot_offset = (size - BOOT_PART_BYTES - mib) // mib * mib
        if boot_offset <= mib:
            raise RuntimeError(tr('The device is too small for this image.'))
        # Reserve the final ESP before creating filesystems, so automount cannot
        # interrupt the partition-table operations. Same layout as UEFI:NTFS.
        # https://github.com/pbatard/uefi-ntfs#overview
        parts = []
        for offset, length, kind, name in (
            (mib, boot_offset - mib, "ebd0a0a2-b9e5-4433-87c0-68b6b72699c7", "Windows"),
            (boot_offset, BOOT_PART_BYTES, "c12a7328-f81f-11d2-ba4b-00a0c93ec93b", "UEFI_NTFS"),
        ):
            guard()
            checkpoint()
            result, _ = self.call(path, "PartitionTable", "CreatePartition", "(ttssa{sv})",
                                  (offset, length, kind, name, {}))
            part = result[0]
            self.wait_interface(part, "Partition")
            parts.append(part)
        for part, filesystem, label in ((parts[1], "vfat", "UEFI_NTFS"),
                                        (parts[0], "ntfs", "DISTROFLASH")):
            checkpoint()
            if part == parts[0] and self.properties(parts[1], "Filesystem").get("MountPoints"):
                self.unmount(parts[1])
            guard()
            if self.properties(part, "Partition")["Table"] != path:
                raise RuntimeError(tr('The partition changed during verification.'))
            self.call(part, "Block", "Format", "(sa{sv})", (filesystem, options(label=label, update_partition_type=False)))
            self.wait_interface(part, "Filesystem")
            if self.properties(part, "Block").get("IdType") != filesystem:
                raise RuntimeError(tr('The created filesystem does not match the Windows layout.'))
        return tuple(parts)

    def finalize_windows(self, path, boot, guard, checkpoint):
        """Convert the verified, unmounted loader only after all filesystem I/O."""
        checkpoint()
        basic_data = "ebd0a0a2-b9e5-4433-87c0-68b6b72699c7"
        identity = None

        def ready(kind=None, flags=None):
            nonlocal identity
            for _ in range(100):
                # One snapshot: an interface wait followed by properties() can
                # race a remove/add event between the two D-Bus requests.
                obj = self.objects().get(boot, {})
                part = obj.get(BUS + ".Partition", {})
                block = obj.get(BUS + ".Block", {})
                fs = obj.get(BUS + ".Filesystem")
                if part and block and fs is not None:
                    current = tuple(part.get(k) for k in ("Table", "UUID", "Offset", "Size"))
                    if (current[0] != path or not current[1]
                            or (identity is not None and current != identity)
                            or block.get("IdType") != "vfat"):
                        raise RuntimeError(tr('The partition changed during verification.'))
                    identity = current
                    if ((kind is None or part.get("Type") == kind)
                            and (flags is None or part.get("Flags") == flags)):
                        return part, fs
                time.sleep(0.1)
            raise RuntimeError(tr('Device not ready: ') + "Partition")

        def unmounted(kind=None, flags=None):
            # Rewriting the table re-adds the partitions, and the desktop may
            # automount either of them again before the guard runs.
            for attempt in range(5):
                part, _ = ready(kind, flags)
                try:
                    for other, interfaces in self.objects().items():
                        if (interfaces.get(BUS + ".Partition", {}).get("Table") == path
                                and interfaces.get(BUS + ".Filesystem", {}).get("MountPoints")):
                            self.unmount(other)
                    guard()
                    return part
                except (GLib.Error, RuntimeError, OSError, ValueError):
                    if attempt == 4:
                        raise
                    time.sleep(0.5)

        def change(method, signature, value, kind=None):
            for attempt in range(5):
                unmounted(kind)
                try:
                    self.call(boot, "Partition", method, signature, (value, {}))
                    return
                except GLib.Error as error:
                    # Retry only a missing or busy object, after checking the
                    # same partition UUID/geometry and disk identity again.
                    if (Gio.DBusError.get_remote_error(error) not in {
                            "org.freedesktop.DBus.Error.UnknownObject",
                            "org.freedesktop.DBus.Error.UnknownMethod",
                            BUS + ".Error.DeviceBusy"} or attempt == 4):
                        raise
                    time.sleep(0.5)

        part = unmounted()
        flags = part["Flags"] | (1 << 63)
        checkpoint()
        # Cooperative cancellation resumes after this pair, never between the
        # attributes and type. An error still propagates; no success or rollback
        # is claimed for a partially finalized stick. Attributes go first, so the
        # partition is never Basic Data while still open to automounting.
        change("SetFlags", "(ta{sv})", flags)
        change("SetType", "(sa{sv})", basic_data)
        unmounted(basic_data, flags)
        checkpoint()
