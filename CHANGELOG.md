# Changelog

## 0.2.5

- Fix Windows installation failing near the end of Setup with "Installation failed": the
  USB loader partition is now converted to Basic Data with no drive letter after writing,
  so Windows Setup no longer treats the USB drive as a system partition.
  Windows USB drives created with earlier versions must be recreated.
- Wait for a busy volume before giving up on unmounting it.

## 0.2.4

- Point to DistroClone USB for persistent live USB drives in the write warning and the README.

## 0.2.3

- Add a Close button after a successful write and verification.

## 0.2.2

- Use the system title bar so window controls follow the desktop's window decoration theme.
- Show the launcher in the SysLinuxOS Tools application menu.

## 0.2.1

- Organize the interface into three numbered sections with clearer controls and progress.
- Refine the application logo and introduce a coordinated navy and teal appearance.
- Keep content accessible in smaller windows with scrolling and wrapped image names.

## 0.2.0

- Create Windows media with a main NTFS partition and a small UEFI:NTFS boot partition.
- Copy large Windows WIM/ESD files whole, eliminating split preparation and temporary payload storage.
- Bundle signed x64 UEFI:NTFS components for offline use and verify their integrity before writing.
- Verify both Windows files and UEFI boot files after copying.

## 0.1.1

- Speed up Windows preparation with metadata checks and optional deep archive verification.
- Remove repeated WIM verification passes while retaining SHA256 verification of all written files.
- Add a DistroFlash logo to the application and desktop launcher.

## 0.1.0

- Create USB/SD media from hybrid Linux ISO and raw images.
- Prepare Windows x64 UEFI installation media, including split WIM archives.
- Verify written data and protect system and source devices.
- Add native GTK interface with progress, cancellation, unmounting and ejection.
- Detect the desktop language automatically: English, Italian, French, German and Spanish.
