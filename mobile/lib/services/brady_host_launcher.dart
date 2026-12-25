import 'dart:io';

/// Launches the Brady Windows Desktop Host (FastAPI Core + System Tray + Desktop Floating Widget)
/// if `brady_mobile.exe` was opened directly or Core went offline.
class BradyHostLauncher {
  BradyHostLauncher._();

  /// Returns a human-readable status message describing what was launched.
  static Future<String> launchDesktopHost() async {
    if (!Platform.isWindows) {
      return 'Host auto-launch is available on Windows desktop only.';
    }

    final exeDir = File(Platform.resolvedExecutable).parent;
    final packagedCandidates = <File>[
      File('${exeDir.parent.path}${Platform.pathSeparator}Brady.exe'),
      File('${exeDir.path}${Platform.pathSeparator}Brady.exe'),
    ];
    for (final candidate in packagedCandidates) {
      if (candidate.existsSync()) {
        await Process.start(
          candidate.path,
          const ['--background'],
          workingDirectory: candidate.parent.path,
          mode: ProcessStartMode.detached,
        );
        return 'Started Brady Desktop Host (${candidate.path}). Wait a few seconds for Core & Desktop Widget.';
      }
    }

    // Repo / dev build fallback: walk upward to find .venv\Scripts\pythonw.exe + desktop_host.py
    Directory? cur = exeDir;
    for (int depth = 0; depth < 8 && cur != null; depth++) {
      final hostScript = File(
        '${cur.path}${Platform.pathSeparator}interfaces${Platform.pathSeparator}windows_node${Platform.pathSeparator}desktop_host.py',
      );
      if (hostScript.existsSync()) {
        final pythonw = File(
          '${cur.path}${Platform.pathSeparator}.venv${Platform.pathSeparator}Scripts${Platform.pathSeparator}pythonw.exe',
        );
        final python = File(
          '${cur.path}${Platform.pathSeparator}.venv${Platform.pathSeparator}Scripts${Platform.pathSeparator}python.exe',
        );
        final runner = pythonw.existsSync() ? pythonw : (python.existsSync() ? python : null);
        if (runner != null) {
          await Process.start(
            runner.path,
            const ['-m', 'interfaces.windows_node.desktop_host'],
            workingDirectory: cur.path,
            mode: ProcessStartMode.detached,
          );
          return 'Started Brady Desktop Host from workspace. Wait a few seconds for Core & Desktop Widget.';
        }
      }
      final parent = cur.parent;
      if (parent.path == cur.path) break;
      cur = parent;
    }

    return 'Could not locate Brady.exe. Launch Brady AI Assistant from the Start Menu.';
  }
}
