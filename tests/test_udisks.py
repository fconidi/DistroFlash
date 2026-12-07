from pathlib import Path
import unittest
from distroflash.udisks import BUS, UDisks
from distroflash.streams import Cancelled
from unittest.mock import patch
from gi.repository import Gio


class Automounted(UDisks):
    def __init__(self):
        self.mounted = True
        self.calls = []

    def wait_interface(self, path, interface):
        return {"MountPoints": [list(b"/media/test\0")] if self.mounted else []}

    def properties(self, path, interface):
        return self.wait_interface(path, interface)

    def call(self, path, interface, method, signature=None, values=(), fds=None):
        self.calls.append(method)
        if method == "Unmount":
            self.mounted = False
            return (), None
        if method == "Mount":
            if self.mounted:
                raise RuntimeError("Already mounted")
            self.mounted = True
            return ("/media/test",), None
        raise AssertionError(method)


class UDisksTests(unittest.TestCase):
    def test_windows_layout_keeps_loader_as_esp_until_finalization(self):
        class Formatting(UDisks):
            def __init__(self):
                self.created = []
                self.formatted = []
                self.flags = []

            def wait_interface(self, *args):
                return {}

            def properties(self, path, interface):
                if interface == "Filesystem":
                    return {"MountPoints": []}
                if interface == "Partition":
                    return {"Table": "disk"}
                if path == "disk":
                    return {"Size": 16 * 1024**3}
                return {"IdType": dict(self.formatted)[path]}

            def call(self, path, interface, method, signature=None, values=(), fds=None):
                if method == "CreatePartition":
                    self.created.append(values)
                    return ("part" + str(len(self.created)),), None
                if method == "SetFlags":
                    if interface != "Partition" or signature != "(ta{sv})":
                        raise AssertionError((interface, signature))
                    if len(self.formatted) != 3:
                        raise AssertionError('flags must be set after both filesystems')
                    self.flags.append((path, values))
                    return (), None
                self.assert_format(method)
                self.formatted.append((path, values[0]))
                return (), None

            def assert_format(self, method):
                if method != "Format":
                    raise AssertionError(method)

        storage = Formatting()
        self.assertEqual(storage.format_windows("disk", lambda: None, lambda: None), ("part1", "part2"))
        self.assertEqual(storage.formatted, [("disk", "gpt"), ("part2", "vfat"), ("part1", "ntfs")])
        data, boot = storage.created
        basic_data = "ebd0a0a2-b9e5-4433-87c0-68b6b72699c7"
        self.assertEqual(data[2], basic_data)
        self.assertEqual(boot[2], "c12a7328-f81f-11d2-ba4b-00a0c93ec93b")
        self.assertEqual(storage.flags, [])
        self.assertEqual(data[0], 1024**2)
        self.assertEqual(data[0] + data[1], boot[0])
        self.assertEqual(boot[1], 4 * 1024**2)
        self.assertLess(boot[0] + boot[1], 16 * 1024**3)

        class ForeignPartition(Formatting):
            def properties(self, path, interface):
                if interface == "Partition":
                    return {"Table": "another-disk"}
                return super().properties(path, interface)

        storage = ForeignPartition()
        with self.assertRaises(RuntimeError):
            storage.format_windows("disk", lambda: None, lambda: None)
        self.assertEqual(storage.formatted, [("disk", "gpt")])

    def test_finalization_waits_for_readded_objects_and_removes_automount(self):
        class Finalizing(UDisks):
            def __init__(self):
                self.part = {"Table": "disk", "UUID": "uuid", "Offset": 1024,
                             "Size": 4 * 1024**2, "Type": "esp", "Flags": 4}
                self.calls = []
                self.missing = False
                self.mounted = False
                self.cancelled = False
                self.foreign = False

            def objects(self):
                if self.missing:
                    self.missing = False
                    return {}
                return {"boot": {BUS + ".Partition": dict(self.part),
                                 BUS + ".Block": {"IdType": "vfat"},
                                 BUS + ".Filesystem": {"MountPoints": [b"/media/boot"] if self.mounted else []}}}

            def unmount(self, path):
                self.calls.append("Unmount")
                self.mounted = False

            def call(self, path, interface, method, signature=None, values=(), fds=None):
                self.calls.append(method)
                if method == "SetType":
                    self.part["Type"] = values[0]
                    self.mounted = True
                else:
                    self.part["Flags"] = values[0]
                    self.cancelled = True
                    if self.foreign:
                        self.part["UUID"] = "replacement"
                self.missing = True
                return (), None

        def run(storage, checkpoint=lambda: None):
            def guard():
                self.assertFalse(storage.mounted)
            with patch("distroflash.udisks.time.sleep"):
                storage.finalize_windows("disk", "boot", guard, checkpoint)

        storage = Finalizing()
        run(storage)
        self.assertEqual(storage.calls, ["SetFlags", "SetType", "Unmount"])
        self.assertEqual(storage.part["Flags"], 4 | (1 << 63))

        storage = Finalizing()
        def cancelled():
            raise Cancelled()
        with self.assertRaises(Cancelled):
            run(storage, cancelled)
        self.assertEqual(storage.calls, [])

        storage = Finalizing()
        def cancel_between_changes():
            if storage.cancelled:
                raise Cancelled()
        with self.assertRaises(Cancelled):
            run(storage, cancel_between_changes)
        self.assertIn("SetType", storage.calls)

        storage = Finalizing()
        storage.foreign = True
        with self.assertRaises(RuntimeError):
            run(storage)
        self.assertEqual(storage.calls, ["SetFlags"])

        class MissingOnce(Finalizing):
            def call(self, path, interface, method, *args):
                if method == "SetType" and not getattr(self, "retried", False):
                    self.retried = True
                    raise Gio.DBusError.new_for_dbus_error(
                        "org.freedesktop.DBus.Error.UnknownMethod", "Object does not exist")
                return super().call(path, interface, method, *args)

        storage = MissingOnce()
        run(storage)
        self.assertTrue(storage.retried)
        self.assertEqual(storage.part["Flags"], 4 | (1 << 63))

        class Denied(Finalizing):
            def call(self, path, interface, method, *args):
                raise Gio.DBusError.new_for_dbus_error(
                    "org.freedesktop.UDisks2.Error.NotAuthorized", "denied")

        with self.assertRaises(Exception) as caught:
            run(Denied())
        self.assertEqual(Gio.DBusError.get_remote_error(caught.exception),
                         "org.freedesktop.UDisks2.Error.NotAuthorized")

        class Absent(Finalizing):
            def objects(self):
                return {}

        storage = Absent()
        with self.assertRaises(RuntimeError):
            run(storage)
        self.assertEqual(storage.calls, [])

    def test_unmount_waits_for_a_busy_volume(self):
        class Busy(UDisks):
            def __init__(self, failures, name=".Error.DeviceBusy"):
                self.failures, self.name, self.calls = failures, name, 0

            def call(self, *args, **kwargs):
                self.calls += 1
                if self.calls <= self.failures:
                    raise Gio.DBusError.new_for_dbus_error(BUS + self.name, "target is busy")
                return (), None

        with patch("distroflash.udisks.time.sleep"):
            storage = Busy(3)
            storage.unmount("part")
            self.assertEqual(storage.calls, 4)
            for storage, expected in ((Busy(99), 20), (Busy(1, ".Error.NotAuthorized"), 1)):
                with self.assertRaises(Exception):
                    storage.unmount("part")
                self.assertEqual(storage.calls, expected)

    def test_automount_is_replaced_with_requested_mount_options(self):
        storage = Automounted()
        self.assertEqual(storage.mount("/created-loop", readonly=True), Path("/media/test"))
        self.assertEqual(storage.calls, ["Unmount", "Mount"])

    def test_readonly_iso_automount_is_adopted_without_detaching_loop(self):
        class Readonly(Automounted):
            def properties(self, path, interface):
                if interface == "Block":
                    return {"ReadOnly": True}
                return super().properties(path, interface)
        storage = Readonly()
        self.assertEqual(storage.mount("/created-loop", readonly=True), Path("/media/test"))
        self.assertEqual(storage.calls, [])
