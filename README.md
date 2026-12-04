# FolderSyncer

FolderSyncer is a Windows-based application designed to synchronize two folders on a scheduled basis. It provides a user-friendly interface for setting up folder pairs, specifying synchronization times, and managing notifications. FolderSyncer runs in the system tray, allowing you to manage your sync tasks without keeping the main window open.

## Features

- **Fast incremental sync**: Only new or changed files are copied (size + modified time); unchanged folders re-sync in milliseconds.
- **Native Windows copy**: Uses `CopyFileExW` with parallel workers for many small files; supports long paths and network shares.
- **Safe overwrites**: Changed files are written to a temp file first, so a cancelled or failed copy never corrupts the old version.
- **Scheduled & manual sync**: Daily sync time per job, plus "Sync now" and "Sync all".
- **Live progress**: Inline progress bar, copied size and transfer speed on every job card; cancel any time.
- **Mirror mode (optional)**: Also delete files in the destination that no longer exist in the source.
- **Status & log**: Last sync time and result per job, with a full log (`Open log`).
- **Notifications**: Windows toast notifications, globally or per job. Errors are always reported.
- **Start with Windows**: One checkbox; starts minimized to the tray.
- **System tray**: Runs quietly in the background (Open / Sync all now / Exit).

## Installation

You can download the latest version of FolderSyncer from the [Releases](https://github.com/Amirabbasjadidi/FolderSyncer/releases) section. 

1. Download the `SyncSetup.exe` file from the latest release.
2. Run the installer and follow the on-screen instructions.

Once installed, you can launch FolderSyncer from the Start menu or by double-clicking its icon on your desktop.

## Usage

1. **New job**: Click "New job", pick the source and destination folders, and optionally a daily time (HH:MM). Leave the time empty for manual-only jobs.
2. **Sync now / Cancel**: Start or cancel a job from its card. "Sync all" runs every job.
3. **Edit / Delete**: Change a job's settings or remove it (your files are never touched).
4. **Settings**: Toggle notifications and "Start with Windows" at the bottom of the window.
5. **System tray**: Closing the window keeps FolderSyncer running in the tray. Right-click the tray icon to exit.

Run from source: `pip install -r requirements.txt` then `python Sync.py`. Tests: `python -m unittest test_sync`.

## License

This project is licensed under the MIT License - see the [LICENSE](https://github.com/Amirabbasjadidi/FolderSyncer/blob/main/LICENSE) file for details.

## Contributing

Contributions are welcome! Please open an issue to discuss what you would like to change or add. You can also fork the repository and submit a pull request with your improvements.

## Known Issues

- Currently, FolderSyncer is optimized for Windows. Compatibility with other operating systems is not guaranteed.
- Large folders may take time to sync depending on the size and number of files.

## Acknowledgments

This project uses the following libraries:

- `Tkinter` for the graphical user interface
- `pystray` for system tray integration
- `schedule` for handling scheduled tasks
- `Pillow` for image processing in the system tray icon

## Contact

If you have any questions, issues, or suggestions, feel free to contact me via [GitHub Issues](https://github.com/Amirabbasjadidi/FolderSyncer/issues).

---

Thank you for using FolderSyncer! Your feedback is highly appreciated.
