import 'dart:convert';
import 'dart:io';
import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'screens/approvals_screen.dart';
import 'screens/chat_screen.dart';
import 'screens/inspector_screen.dart';
import 'screens/qr_scanner_screen.dart';
import 'screens/voice_settings_screen.dart';
import 'screens/widget_settings_screen.dart';
import 'services/brady_api_client.dart';
import 'services/brady_host_launcher.dart';
import 'services/brady_notification_service.dart';
import 'services/desktop_backdrop_service.dart';
import 'theme/brady_theme.dart';
import 'widgets/brady_splash_overlay.dart';
import 'widgets/pairing_qr_dialog.dart';

void main() {
  runApp(const BradyApp());
}

class _DesktopConfig {
  final String baseUrl;
  final String apiToken;
  const _DesktopConfig(this.baseUrl, this.apiToken);
}

_DesktopConfig _resolveInitialConfig() {
  final bool isDesktop = Platform.isWindows || Platform.isLinux || Platform.isMacOS;
  String baseUrl = isDesktop ? 'http://127.0.0.1:8765' : 'http://10.0.2.2:8765';
  String token = '';

  try {
    final env = Platform.environment;
    if ((env['BRADY_API_URL'] ?? '').trim().isNotEmpty) {
      baseUrl = env['BRADY_API_URL']!.trim();
    }
    if ((env['BRADY_API_TOKEN'] ?? '').trim().isNotEmpty) {
      token = env['BRADY_API_TOKEN']!.trim();
    }

    if (isDesktop && token.isEmpty) {
      final envCandidates = <File>[];
      final dataDir = (env['BRADY_DATA_DIR'] ?? '').trim();
      if (dataDir.isNotEmpty) {
        envCandidates.add(File('$dataDir${Platform.pathSeparator}.env'));
      }
      final localAppData = (env['LOCALAPPDATA'] ?? '').trim();
      if (localAppData.isNotEmpty) {
        envCandidates.add(File('$localAppData${Platform.pathSeparator}BradyAI${Platform.pathSeparator}.env'));
      }
      final starts = <Directory>[
        Directory.current,
        File(Platform.resolvedExecutable).parent,
      ];
      for (final start in starts) {
        Directory? cur = start;
        for (int depth = 0; depth < 8 && cur != null; depth++) {
          envCandidates.add(File('${cur.path}${Platform.pathSeparator}.env'));
          final parent = cur.parent;
          if (parent.path == cur.path) break;
          cur = parent;
        }
      }
      for (final envFile in envCandidates) {
        if (!envFile.existsSync()) continue;
        String? foundPort;
        for (final rawLine in envFile.readAsLinesSync()) {
          final line = rawLine.trim();
          if (line.isEmpty || line.startsWith('#') || !line.contains('=')) continue;
          final idx = line.indexOf('=');
          final key = line.substring(0, idx).trim();
          var val = line.substring(idx + 1).replaceAll('\ufeff', '').trim();
          if (val.length >= 2 &&
              ((val.startsWith('"') && val.endsWith('"')) ||
                  (val.startsWith("'") && val.endsWith("'")))) {
            val = val.substring(1, val.length - 1).trim();
          }
          if (key == 'BRADY_API_TOKEN' && val.isNotEmpty) {
            token = val;
          } else if (key == 'BRADY_API_PORT' && val.isNotEmpty) {
            foundPort = val;
          }
        }
        if (token.isNotEmpty) {
          if ((env['BRADY_API_URL'] ?? '').trim().isEmpty && foundPort != null) {
            baseUrl = 'http://127.0.0.1:$foundPort';
          }
          break;
        }
      }
    }
  } catch (_) {}

  return _DesktopConfig(baseUrl, token);
}

class BradyApp extends StatefulWidget {
  final BradyApiClient? client;
  final bool? showSplash;

  const BradyApp({super.key, this.client, this.showSplash});

  @override
  State<BradyApp> createState() => _BradyAppState();
}

class _BradyAppState extends State<BradyApp> {
  late final DesktopBackdropService _backdrop;

  @override
  void initState() {
    super.initState();
    _backdrop = DesktopBackdropService();
    if (widget.client == null) {
      _backdrop.start();
    }
  }

  @override
  void dispose() {
    _backdrop.dispose();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    return AnimatedBuilder(
      animation: _backdrop,
      builder: (context, _) {
        final glass = _backdrop.palette;
        return MaterialApp(
          title: 'Brady AI Assistant',
          debugShowCheckedModeBanner: false,
          theme: BradyTheme.buildTheme(glass),
          home: BradyHomeShell(
            client: widget.client,
            backdrop: _backdrop,
            showSplash: widget.showSplash ?? (widget.client == null),
          ),
        );
      },
    );
  }
}

class BradyHomeShell extends StatefulWidget {
  final BradyApiClient? client;
  final DesktopBackdropService backdrop;
  final bool showSplash;

  const BradyHomeShell({
    super.key,
    this.client,
    required this.backdrop,
    this.showSplash = false,
  });

  @override
  State<BradyHomeShell> createState() => _BradyHomeShellState();
}

class _BradyHomeShellState extends State<BradyHomeShell> {
  static const MethodChannel _prefsChannel = MethodChannel('com.example.brady_mobile/prefs');
  final GlobalKey _brandLogoKey = GlobalKey();
  late final BradyApiClient _client;
  int _selectedIndex = 0;
  int _connectionVersion = 0;
  bool _connected = false;
  bool _setupPrompted = false;
  int _unreadReminders = 0;
  late bool _splashVisible;
  Map<String, dynamic>? _pendingToolApproval;
  Map<String, dynamic> _widgetSettings = const {
    'desktop_widget_enabled': true,
    'desktop_widget_size': 60,
    'desktop_widget_opacity': 0.94,
    'desktop_widget_layout': 'arc',
    'desktop_widget_auto_theme': true,
    'widget_orbs_enabled': ['mic', 'chat', 'cmd', 'reminders', 'voice', 'docx', 'screen', 'open'],
  };

  @override
  void initState() {
    super.initState();
    _splashVisible = widget.showSplash;
    if (widget.client != null) {
      _client = widget.client!;
    } else {
      final cfg = _resolveInitialConfig();
      _client = BradyApiClient(baseUrl: cfg.baseUrl, apiToken: cfg.apiToken);
      if (Platform.isAndroid) {
        _loadSavedAndroidConnection();
        BradyNotificationService.requestPermission();
      } else if (Platform.isWindows) {
        WidgetsBinding.instance.addPostFrameCallback((_) {
          _checkFirstRunSetup();
          _loadWidgetSettings();
        });
      }
    }
  }

  Future<void> _loadWidgetSettings() async {
    try {
      final cfg = await _client.getWidgetSettings();
      if (!mounted) return;
      final unread = cfg['unread_reminders'] is int ? cfg['unread_reminders'] as int : _unreadReminders;
      setState(() {
        _widgetSettings = cfg;
        _unreadReminders = unread;
      });
    } catch (_) {}
  }

  Future<void> _checkFirstRunSetup() async {
    if (_setupPrompted || widget.client != null) return;
    for (int attempt = 0; attempt < 6 && mounted; attempt++) {
      try {
        final st = await _client.getSetupStatus();
        if (!mounted) return;
        final configured = (st['gemini_api_key_configured'] as bool?) ?? true;
        if (!configured && !_setupPrompted) {
          _setupPrompted = true;
          await _openFirstRunSetupDialog(
            dataDir: (st['data_dir'] ?? '').toString(),
          );
        }
        return;
      } catch (_) {
        await Future<void>.delayed(const Duration(seconds: 1));
      }
    }
  }

  Future<void> _openFirstRunSetupDialog({String dataDir = ''}) async {
    final keyCtrl = TextEditingController();
    bool saving = false;
    bool obscureGemini = true;
    String selectedMode = 'hybrid';
    String comfortPreset = 'balanced';
    String? errText;
    try {
      await showDialog<void>(
        context: context,
        barrierDismissible: true,
        builder: (context) => StatefulBuilder(
          builder: (context, setDialogState) => AlertDialog(
            title: const Text('Welcome to Brady — 60s Setup'),
            content: SingleChildScrollView(
              child: Column(
                mainAxisSize: MainAxisSize.min,
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  Text('1. How should Brady think?', style: Theme.of(context).textTheme.labelLarge),
                  const SizedBox(height: 6),
                  SizedBox(
                    width: double.infinity,
                    child: SegmentedButton<String>(
                      segments: const [
                        ButtonSegment(value: 'hybrid', label: Text('Hybrid')),
                        ButtonSegment(value: 'cloud', label: Text('Cloud Live')),
                        ButtonSegment(value: 'local', label: Text('Offline')),
                      ],
                      selected: {selectedMode},
                      onSelectionChanged: (sel) => setDialogState(() => selectedMode = sel.first),
                    ),
                  ),
                  const SizedBox(height: 14),
                  Text('2. Safety comfort level', style: Theme.of(context).textTheme.labelLarge),
                  const SizedBox(height: 6),
                  SizedBox(
                    width: double.infinity,
                    child: SegmentedButton<String>(
                      segments: const [
                        ButtonSegment(value: 'careful', label: Text('Careful')),
                        ButtonSegment(value: 'balanced', label: Text('Balanced')),
                        ButtonSegment(value: 'fast', label: Text('Fast')),
                      ],
                      selected: {comfortPreset},
                      onSelectionChanged: (sel) => setDialogState(() => comfortPreset = sel.first),
                    ),
                  ),
                  const SizedBox(height: 4),
                  Text(
                    comfortPreset == 'careful'
                        ? 'Asks before clicking, shortcuts, or moving files.'
                        : comfortPreset == 'fast'
                            ? 'Remembers safe approvals for 15 minutes; still pauses for Send/Delete/Power.'
                            : 'Acts fast on safe steps, pauses cleanly before Send, Delete, or Power.',
                    style: Theme.of(context).textTheme.bodySmall,
                  ),
                  const SizedBox(height: 14),
                  Text('3. Gemini API Key (optional for Offline)', style: Theme.of(context).textTheme.labelLarge),
                  const SizedBox(height: 4),
                  SelectableText(
                    'Free key: https://aistudio.google.com/apikey',
                    style: Theme.of(context).textTheme.bodySmall,
                  ),
                  const SizedBox(height: 8),
                  TextField(
                    controller: keyCtrl,
                    obscureText: obscureGemini,
                    decoration: InputDecoration(
                      labelText: 'GEMINI_API_KEY',
                      hintText: 'AIza...',
                      suffixIcon: IconButton(
                        tooltip: obscureGemini ? 'Show key' : 'Hide key',
                        icon: Icon(obscureGemini ? Icons.visibility : Icons.visibility_off),
                        onPressed: () => setDialogState(() => obscureGemini = !obscureGemini),
                      ),
                    ),
                  ),
                  if (dataDir.isNotEmpty) ...[
                    const SizedBox(height: 8),
                    Text(
                      'Saved privately on this PC only. Press Alt+Space anytime, or double-Esc to stop.',
                      style: Theme.of(context).textTheme.bodySmall,
                    ),
                  ],
                  if (errText != null) ...[
                    const SizedBox(height: 8),
                    Text(errText!, style: const TextStyle(fontSize: 12, color: Colors.redAccent)),
                  ],
                ],
              ),
            ),
            actions: [
              TextButton(
                onPressed: saving
                    ? null
                    : () async {
                        try {
                          await _client.saveComfortPreferences(
                            comfortPreset: comfortPreset,
                            onboardingCompleted: true,
                          );
                          await _client.updateVoiceSettings(brainMode: 'local');
                        } catch (_) {}
                        if (context.mounted) Navigator.pop(context);
                      },
                child: const Text('Start Offline'),
              ),
              FilledButton(
                onPressed: saving
                    ? null
                    : () async {
                        final raw = keyCtrl.text.trim();
                        if (selectedMode != 'local' && raw.length < 10) {
                          setDialogState(() => errText = 'Paste your Gemini key or choose Offline.');
                          return;
                        }
                        setDialogState(() {
                          saving = true;
                          errText = null;
                        });
                        try {
                          await _client.saveSetupConfig(
                            geminiApiKey: raw,
                            comfortPreset: comfortPreset,
                            onboardingCompleted: true,
                          );
                          await _client.updateVoiceSettings(brainMode: selectedMode);
                          if (!context.mounted) return;
                          Navigator.pop(context);
                          if (mounted) {
                            ScaffoldMessenger.of(this.context).showSnackBar(
                              const SnackBar(content: Text('Brady is ready! Press Alt+Space anytime.')),
                            );
                          }
                        } catch (e) {
                          setDialogState(() {
                            saving = false;
                            errText = e.toString().replaceFirst('Exception: ', '');
                          });
                        }
                      },
                child: Text(saving ? 'Saving...' : 'Finish Setup'),
              ),
            ],
          ),
        ),
      );
    } finally {
      keyCtrl.dispose();
    }
  }

  Future<void> _loadSavedAndroidConnection() async {
    try {
      final saved = await _prefsChannel.invokeMapMethod<String, dynamic>('loadConnection');
      if (saved == null || !mounted) return;
      final url = (saved['baseUrl'] ?? '').toString().trim();
      final tok = (saved['apiToken'] ?? '').toString().trim();
      if (url.isNotEmpty || tok.isNotEmpty) {
        setState(() {
          if (url.isNotEmpty) _client.baseUrl = url;
          if (tok.isNotEmpty) _client.apiToken = tok;
          _connectionVersion += 1;
        });
      }
    } catch (_) {}
  }

  Future<void> _saveAndroidConnection(String url, String token) async {
    if (!Platform.isAndroid || widget.client != null) return;
    try {
      await _prefsChannel.invokeMethod('saveConnection', {'baseUrl': url, 'apiToken': token});
    } catch (_) {}
  }

  String _friendlyConnectionError(String targetUrl, Object err) {
    final raw = err.toString().replaceFirst('Exception: ', '');
    final lower = raw.toLowerCase();
    final isLoopback = targetUrl.contains('127.0.0.1') || targetUrl.contains('localhost');
    if (Platform.isAndroid && isLoopback && (lower.contains('refused') || lower.contains('errno = 111'))) {
      return 'You entered 127.0.0.1, which points to your phone itself—not your PC.\n'
          'Open Brady Desktop on your PC → Settings (gear icon) and enter the shown Phone URL.';
    }
    if (!Platform.isAndroid && isLoopback && (lower.contains('refused') || lower.contains('errno = 1225'))) {
      return 'Brady Core is not running on $targetUrl (connection refused).\n'
          'Relaunch Brady AI Assistant or wait a few seconds for auto-restart.';
    }
    if (lower.contains('timeoutexception') || lower.contains('timed out')) {
      return 'Connection timed out reaching $targetUrl.\n'
          'Check Wi-Fi/Tailscale, Phone URL, and TCP port 8765 firewall rule.';
    }
    if (lower.contains('401') || lower.contains('unauthorized') || lower.contains('invalid api token') || lower.contains('invalid token')) {
      return 'Reached PC, but BRADY_API_TOKEN was rejected.\n'
          'Make sure only ONE Brady server is running and copy the token from Settings.';
    }
    return raw;
  }

  Future<void> _openConnectionDialog() async {
    final urlCtrl = TextEditingController(text: _client.baseUrl);
    final tokCtrl = TextEditingController(text: _client.apiToken);
    final geminiKeyCtrl = TextEditingController();
    final pairJsonCtrl = TextEditingController();
    String? testStatus;
    bool testOk = false;
    bool testing = false;
    bool? hasGeminiKey;
    bool coreOffline = false;
    bool obscureToken = true;
    bool obscureGeminiKey = true;
    String serverApiHost = '';
    List<String> lanUrls = const [];
    final bool isDesktop = Platform.isWindows || Platform.isLinux || Platform.isMacOS;
    final bool canScanQr = Platform.isAndroid || Platform.isIOS;

    String? applyPairingPayload(String rawInput) {
      final raw = rawInput.trim();
      if (raw.isEmpty) return 'Paste the pairing JSON copied from Brady Desktop.';
      try {
        final decoded = jsonDecode(raw);
        if (decoded is Map<String, dynamic>) {
          final rawUrl = (decoded['base_url'] ?? decoded['url'] ?? '').toString().trim();
          final rawTok = (decoded['api_token'] ?? decoded['token'] ?? '').toString().trim();
          if (rawUrl.isEmpty && rawTok.isEmpty) {
            return 'JSON is missing base_url and api_token.';
          }
          if (rawUrl.isNotEmpty) {
            urlCtrl.text = BradyApiClient.normalizeBaseUrl(rawUrl);
          }
          if (rawTok.isNotEmpty) {
            tokCtrl.text = BradyApiClient.normalizeToken(rawTok);
          }
          return null;
        }
      } catch (_) {
        if (raw.startsWith('http://') || raw.startsWith('https://')) {
          urlCtrl.text = BradyApiClient.normalizeBaseUrl(raw);
          return null;
        }
      }
      return 'Invalid pairing QR/JSON payload.';
    }

    if (isDesktop) {
      try {
        final info = await _client.getNetworkInfo();
        serverApiHost = (info['api_host'] ?? '').toString().trim();
        final list = (info['lan_urls'] as List<dynamic>?) ?? const [];
        lanUrls = list.map((e) => e.toString()).toList();
      } catch (_) {}
      try {
        final st = await _client.getSetupStatus();
        hasGeminiKey = (st['gemini_api_key_configured'] as bool?) ?? false;
        if (mounted && !_connected) setState(() => _connected = true);
      } catch (e) {
        final lower = e.toString().toLowerCase();
        if (lower.contains('refused') ||
            lower.contains('errno = 1225') ||
            lower.contains('timed out') ||
            lower.contains('timeoutexception') ||
            lower.contains('socket')) {
          coreOffline = true;
          testOk = false;
          testStatus = _friendlyConnectionError(_client.baseUrl, e);
          if (mounted && _connected) setState(() => _connected = false);
        }
      }
    }

    if (!mounted) {
      urlCtrl.dispose();
      tokCtrl.dispose();
      geminiKeyCtrl.dispose();
      return;
    }

    try {
      final saved = await showDialog<bool>(
        context: context,
        builder: (context) => StatefulBuilder(
          builder: (context, setDialogState) {
            final g = BradyTheme.glassOf(context);
            return AlertDialog(
              title: const Text('Brady Core & Glass Settings'),
              content: SingleChildScrollView(
                child: Column(
                  mainAxisSize: MainAxisSize.min,
                  crossAxisAlignment: CrossAxisAlignment.start,
                  children: [
                    // Royal Adaptive Glass Controls
                    Text('Adaptive Glass Finish', style: Theme.of(context).textTheme.labelMedium),
                    const SizedBox(height: 6),
                    SizedBox(
                      width: double.infinity,
                      child: SegmentedButton<GlassThemeMode>(
                        segments: const [
                          ButtonSegment(value: GlassThemeMode.auto, label: Text('Auto')),
                          ButtonSegment(value: GlassThemeMode.obsidian, label: Text('Obsidian')),
                          ButtonSegment(value: GlassThemeMode.pearl, label: Text('Pearl')),
                        ],
                        selected: {widget.backdrop.mode},
                        onSelectionChanged: (sel) {
                          widget.backdrop.setMode(sel.first);
                          setDialogState(() {});
                        },
                      ),
                    ),
                    const SizedBox(height: 8),
                    Row(
                      children: [
                        Text('Glass Clarity', style: Theme.of(context).textTheme.labelSmall),
                        Expanded(
                          child: Slider(
                            value: widget.backdrop.transparency,
                            min: 0.2,
                            max: 0.9,
                            activeColor: g.primaryButtonBg,
                            onChanged: (v) {
                              widget.backdrop.setTransparency(v);
                              setDialogState(() {});
                            },
                          ),
                        ),
                      ],
                    ),
                    const Divider(height: 16),
                    if (canScanQr) ...[
                      SizedBox(
                        width: double.infinity,
                        child: FilledButton.tonalIcon(
                          icon: const Icon(Icons.qr_code_scanner_rounded, size: 18),
                          label: const Text('Scan QR from Brady Desktop'),
                          onPressed: () async {
                            final scanned = await Navigator.of(context).push<String>(
                              MaterialPageRoute(builder: (_) => const QrScannerScreen()),
                            );
                            if (scanned == null || scanned.trim().isEmpty) return;
                            final err = applyPairingPayload(scanned);
                            if (err != null) {
                              setDialogState(() {
                                testOk = false;
                                testStatus = err;
                              });
                              return;
                            }
                            setDialogState(() {
                              testing = true;
                              testOk = false;
                              testStatus = 'QR scanned — verifying connection...';
                            });
                            try {
                              final probe = BradyApiClient(
                                baseUrl: BradyApiClient.normalizeBaseUrl(urlCtrl.text),
                                apiToken: BradyApiClient.normalizeToken(tokCtrl.text),
                              );
                              await probe.checkHealth();
                              await probe.getVoiceStatus();
                              setDialogState(() {
                                testOk = true;
                                testStatus = 'Paired & verified! Tap Save to apply.';
                              });
                            } catch (e) {
                              setDialogState(() {
                                testOk = false;
                                testStatus = _friendlyConnectionError(urlCtrl.text, e);
                              });
                            } finally {
                              setDialogState(() => testing = false);
                            }
                          },
                        ),
                      ),
                      const SizedBox(height: 10),
                    ],
                    TextField(
                      controller: pairJsonCtrl,
                      maxLines: 2,
                      style: const TextStyle(fontSize: 12),
                      decoration: InputDecoration(
                        labelText: 'Paste Pairing JSON (optional)',
                        hintText: '{"base_url":"http://...","api_token":"..."}',
                        suffixIcon: IconButton(
                          tooltip: 'Apply pairing JSON',
                          icon: const Icon(Icons.check_circle_outline_rounded),
                          onPressed: () {
                            final err = applyPairingPayload(pairJsonCtrl.text);
                            setDialogState(() {
                              testOk = err == null;
                              testStatus = err ?? 'Applied URL & token from JSON — tap Test or Save.';
                              if (err == null) pairJsonCtrl.clear();
                            });
                          },
                        ),
                      ),
                      onSubmitted: (val) {
                        final err = applyPairingPayload(val);
                        setDialogState(() {
                          testOk = err == null;
                          testStatus = err ?? 'Applied URL & token from JSON — tap Test or Save.';
                          if (err == null) pairJsonCtrl.clear();
                        });
                      },
                    ),
                    const SizedBox(height: 12),
                    TextField(
                      controller: urlCtrl,
                      keyboardType: TextInputType.url,
                      decoration: const InputDecoration(
                        labelText: 'FastAPI URL',
                        hintText: 'http://10.x.x.x:8765 or Tailscale IP',
                      ),
                    ),
                    const SizedBox(height: 12),
                    TextField(
                      controller: tokCtrl,
                      obscureText: obscureToken,
                      autocorrect: false,
                      enableSuggestions: false,
                      decoration: InputDecoration(
                        labelText: 'BRADY_API_TOKEN',
                        suffixIcon: IconButton(
                          tooltip: obscureToken ? 'Show token' : 'Hide token',
                          icon: Icon(obscureToken ? Icons.visibility : Icons.visibility_off),
                          onPressed: () => setDialogState(() => obscureToken = !obscureToken),
                        ),
                      ),
                    ),
                    if (isDesktop) ...[
                      const SizedBox(height: 12),
                      TextField(
                        controller: geminiKeyCtrl,
                        obscureText: obscureGeminiKey,
                        autocorrect: false,
                        enableSuggestions: false,
                        decoration: InputDecoration(
                          labelText: hasGeminiKey == null
                              ? (coreOffline
                                  ? 'Gemini API Key (Core offline)'
                                  : 'Gemini API Key (unavailable)')
                              : hasGeminiKey
                                  ? 'Update Gemini API Key (saved)'
                                  : 'Gemini API Key (not set)',
                          hintText: 'Leave blank to keep existing',
                          suffixIcon: IconButton(
                            tooltip: obscureGeminiKey ? 'Show key' : 'Hide key',
                            icon: Icon(obscureGeminiKey ? Icons.visibility : Icons.visibility_off),
                            onPressed: () => setDialogState(() => obscureGeminiKey = !obscureGeminiKey),
                          ),
                        ),
                      ),
                    ],
                    if (isDesktop && (serverApiHost == '127.0.0.1' || serverApiHost == 'localhost')) ...[
                      const SizedBox(height: 10),
                      Text(
                        'Local-only mode: set BRADY_API_HOST=0.0.0.0 in .env for phone access.',
                        style: TextStyle(fontSize: 12, color: g.statusOffline),
                      ),
                    ],
                    if (isDesktop && lanUrls.isNotEmpty) ...[
                      const SizedBox(height: 14),
                      Text('Phone Setup URL(s)', style: Theme.of(context).textTheme.labelMedium),
                      const SizedBox(height: 4),
                      for (final u in lanUrls)
                        Row(
                          children: [
                            Expanded(child: SelectableText(u, style: const TextStyle(fontSize: 12))),
                            IconButton(
                              tooltip: 'Copy Phone URL',
                              visualDensity: VisualDensity.compact,
                              icon: const Icon(Icons.copy, size: 16),
                              onPressed: () {
                                Clipboard.setData(ClipboardData(text: u));
                                setDialogState(() {
                                  testOk = true;
                                  testStatus = 'Copied $u to clipboard.';
                                });
                              },
                            ),
                          ],
                        ),
                      if (tokCtrl.text.trim().isNotEmpty)
                        Wrap(
                          spacing: 6,
                          children: [
                            TextButton.icon(
                              onPressed: () async {
                                final err = await showPairingQrDialog(context, _client);
                                if (err != null && err.isNotEmpty) {
                                  setDialogState(() {
                                    testOk = false;
                                    testStatus = err;
                                  });
                                }
                              },
                              icon: const Icon(Icons.qr_code_2_rounded, size: 17),
                              label: const Text('Show Pairing QR'),
                            ),
                            TextButton.icon(
                              onPressed: () {
                                Clipboard.setData(ClipboardData(text: tokCtrl.text.trim()));
                                setDialogState(() {
                                  testOk = true;
                                  testStatus = 'Copied BRADY_API_TOKEN to clipboard.';
                                });
                              },
                              icon: const Icon(Icons.key, size: 16),
                              label: const Text('Copy API Token for Phone'),
                            ),
                          ],
                        ),
                    ],
                    if (testStatus != null) ...[
                      const SizedBox(height: 10),
                      Text(
                        testStatus!,
                        style: TextStyle(
                          fontSize: 12,
                          color: testOk ? g.statusOnline : g.errorText,
                        ),
                      ),
                    ],
                  ],
                ),
              ),
              actions: [
                if (isDesktop && coreOffline)
                  TextButton.icon(
                    onPressed: testing
                        ? null
                        : () async {
                            setDialogState(() {
                              testing = true;
                              testOk = false;
                              testStatus = 'Starting Brady Core & Desktop Widget...';
                            });
                            try {
                              final msg = await BradyHostLauncher.launchDesktopHost();
                              setDialogState(() => testStatus = msg);
                              for (int i = 0; i < 20; i++) {
                                await Future<void>.delayed(const Duration(seconds: 1));
                                try {
                                  final probe = BradyApiClient(
                                    baseUrl: BradyApiClient.normalizeBaseUrl(urlCtrl.text),
                                    apiToken: BradyApiClient.normalizeToken(tokCtrl.text),
                                  );
                                  await probe.checkHealth();
                                  setDialogState(() {
                                    coreOffline = false;
                                    testOk = true;
                                    testStatus = 'Brady Core is now ONLINE!';
                                  });
                                  break;
                                } catch (_) {}
                              }
                            } catch (e) {
                              setDialogState(() {
                                testOk = false;
                                testStatus = 'Could not launch Core: $e';
                              });
                            } finally {
                              setDialogState(() => testing = false);
                            }
                          },
                    icon: const Icon(Icons.play_arrow_rounded, size: 17),
                    label: const Text('Start Core'),
                  ),
                TextButton(
                  onPressed: testing
                      ? null
                      : () async {
                          final targetUrl = BradyApiClient.normalizeBaseUrl(urlCtrl.text);
                          final targetTok = BradyApiClient.normalizeToken(tokCtrl.text);
                          urlCtrl.text = targetUrl;
                          tokCtrl.text = targetTok;
                          setDialogState(() {
                            testing = true;
                            testStatus = 'Checking connection & token...';
                            testOk = false;
                          });
                          try {
                            final probe = BradyApiClient(baseUrl: targetUrl, apiToken: targetTok);
                            await probe.checkHealth();
                            await probe.getVoiceStatus();
                            setDialogState(() {
                              testOk = true;
                              testStatus = 'Connected and authenticated!';
                            });
                          } catch (e) {
                            setDialogState(() {
                              testOk = false;
                              testStatus = _friendlyConnectionError(targetUrl, e);
                            });
                          } finally {
                            setDialogState(() => testing = false);
                          }
                        },
                  child: Text(testing ? 'Testing...' : 'Test'),
                ),
                TextButton(
                  onPressed: () => Navigator.pop(context, false),
                  child: const Text('Cancel'),
                ),
                FilledButton(
                  onPressed: () => Navigator.pop(context, true),
                  child: const Text('Save'),
                ),
              ],
            );
          },
        ),
      );

      if (saved == true && mounted) {
        final nextUrl = BradyApiClient.normalizeBaseUrl(urlCtrl.text);
        final nextTok = BradyApiClient.normalizeToken(tokCtrl.text);
        final newGeminiKey = geminiKeyCtrl.text.trim();
        await _saveAndroidConnection(nextUrl, nextTok);
        if (isDesktop && newGeminiKey.isNotEmpty) {
          try {
            final keyClient = BradyApiClient(baseUrl: nextUrl, apiToken: nextTok);
            await keyClient.saveSetupConfig(geminiApiKey: newGeminiKey);
            if (mounted) {
              ScaffoldMessenger.of(context).showSnackBar(
                const SnackBar(content: Text('Gemini API key updated.')),
              );
            }
          } catch (e) {
            if (mounted) {
              ScaffoldMessenger.of(context).showSnackBar(
                SnackBar(content: Text('Could not save Gemini API key: $e')),
              );
            }
          }
        }
        if (!mounted) return;
        setState(() {
          _client.baseUrl = nextUrl;
          _client.apiToken = nextTok;
          _connectionVersion += 1;
        });
      }
    } finally {
      urlCtrl.dispose();
      tokCtrl.dispose();
      geminiKeyCtrl.dispose();
      pairJsonCtrl.dispose();
    }
  }

  String _glassModeLabel() {
    switch (widget.backdrop.mode) {
      case GlassThemeMode.auto:
        return widget.backdrop.effectiveIsLight ? 'Auto · Pearl' : 'Auto · Obsidian';
      case GlassThemeMode.obsidian:
        return 'Obsidian Glass';
      case GlassThemeMode.pearl:
        return 'Pearl Glass';
    }
  }

  @override
  Widget build(BuildContext context) {
    final g = BradyTheme.glassOf(context);
    final pages = [
      ChatScreen(
        client: _client,
        connectionVersion: _connectionVersion,
        pendingToolApproval: _pendingToolApproval,
        onPendingToolChanged: (req) => setState(() => _pendingToolApproval = req),
        onUnreadRemindersChanged: (count) {
          if (mounted && _unreadReminders != count) {
            setState(() => _unreadReminders = count);
          }
        },
        onConnectionStatusChanged: (ok) {
          if (mounted && _connected != ok) setState(() => _connected = ok);
        },
      ),
      ApprovalsScreen(
        client: _client,
        connectionVersion: _connectionVersion,
        isActive: _selectedIndex == 1,
        pendingToolApproval: _pendingToolApproval,
        onPendingToolChanged: (req) => setState(() => _pendingToolApproval = req),
      ),
      VoiceSettingsScreen(
        client: _client,
        connectionVersion: _connectionVersion,
        isActive: _selectedIndex == 2,
        onConnectionStatusChanged: (ok) {
          if (mounted && _connected != ok) setState(() => _connected = ok);
        },
      ),
      InspectorScreen(
        client: _client,
        connectionVersion: _connectionVersion,
        isActive: _selectedIndex == 3,
        onUnreadRemindersChanged: (count) {
          if (mounted && _unreadReminders != count) {
            setState(() => _unreadReminders = count);
          }
        },
      ),
      WidgetSettingsScreen(
        client: _client,
        connectionVersion: _connectionVersion,
        isActive: _selectedIndex == 4,
        widgetSettings: _widgetSettings,
        onSettingsChanged: (cfg) {
          if (mounted) setState(() => _widgetSettings = cfg);
        },
      ),
    ];

    final size = MediaQuery.of(context).size;
    final isWide = size.width >= 820;
    final isNarrow = size.width < 480;
    final isSculpted = widget.backdrop.isSupported && !widget.backdrop.isMaximized;

    const navItems = [
      (Icons.chat_bubble_outline_rounded, 'Chat'),
      (Icons.verified_user_outlined, 'Approvals'),
      (Icons.graphic_eq_rounded, 'Voice'),
      (Icons.memory_outlined, 'Memory'),
      (Icons.bubble_chart_outlined, 'Widget'),
    ];

    final shellBody = Stack(
      fit: StackFit.expand,
      children: [
        SafeArea(
          top: true,
          left: true,
          right: true,
          bottom: false,
          child: Column(
            children: [
              // Sculpted glass header / native drag bar
              GestureDetector(
                behavior: HitTestBehavior.translucent,
                onPanStart: (_) => widget.backdrop.startDrag(),
                onDoubleTap: () {
                  if (widget.backdrop.isSupported) widget.backdrop.toggleMaximize();
                },
                child: Container(
                  height: isNarrow ? 56 : 72,
                  padding: EdgeInsets.fromLTRB(isNarrow ? 12 : 20, isSculpted ? 6 : 6, isNarrow ? 10 : 16, 4),
                  child: Row(
                    crossAxisAlignment: CrossAxisAlignment.center,
                    children: [
                      // Left brand shoulder: icon anchor (splash zoom target!) + stylish script Brady wordmark
                      Flexible(
                        flex: isWide ? 0 : 1,
                        child: Opacity(
                          opacity: _splashVisible ? 0.0 : 1.0,
                          child: Row(
                            mainAxisSize: MainAxisSize.min,
                            children: [
                              Container(
                                key: _brandLogoKey,
                                width: isNarrow ? 34 : 40,
                                height: isNarrow ? 34 : 40,
                                padding: const EdgeInsets.all(6),
                                decoration: BoxDecoration(
                                  borderRadius: BorderRadius.circular(13),
                                  gradient: LinearGradient(
                                    begin: Alignment.topLeft,
                                    end: Alignment.bottomRight,
                                    colors: g.isLight
                                        ? [const Color(0xFFFFFFFF), const Color(0xFFE4E8F0)]
                                        : [const Color(0xFF2B313D), const Color(0xFF141820)],
                                  ),
                                  border: Border.all(
                                    color: g.rimBright.withValues(alpha: g.isLight ? 0.90 : 0.46),
                                    width: 1.2,
                                  ),
                                  boxShadow: [
                                    BoxShadow(color: g.shadowColor, blurRadius: 12, offset: const Offset(0, 4)),
                                  ],
                                ),
                                child: const BradySlothIcon(),
                              ),
                              SizedBox(width: isNarrow ? 9 : 11),
                              Flexible(
                                child: BradyWordmark(
                                  fontSize: isNarrow ? 21 : 27,
                                  showSubtitle: !isNarrow,
                                  compact: isNarrow,
                                ),
                              ),
                            ],
                          ),
                        ),
                      ),
                    // Center dipped notch glass mode toggle (desktop)
                    if (isWide)
                      Expanded(
                        child: Align(
                          alignment: Alignment.bottomCenter,
                          child: Padding(
                            padding: const EdgeInsets.only(bottom: 4),
                            child: InkWell(
                              borderRadius: BorderRadius.circular(20),
                              onTap: () => widget.backdrop.cycleMode(),
                              child: Container(
                                padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 4.5),
                                decoration: BoxDecoration(
                                  color: g.pillSurface,
                                  borderRadius: BorderRadius.circular(20),
                                  border: Border.all(color: g.rimSubtle, width: 1),
                                ),
                                child: Row(
                                  mainAxisSize: MainAxisSize.min,
                                  children: [
                                    Icon(
                                      widget.backdrop.effectiveIsLight
                                          ? Icons.light_mode_outlined
                                          : Icons.dark_mode_outlined,
                                      size: 13,
                                      color: g.textSecondary,
                                    ),
                                    const SizedBox(width: 6),
                                    Text(
                                      _glassModeLabel(),
                                      style: TextStyle(
                                        fontFamily: BradyTheme.fontFamily,
                                        fontSize: 10.8,
                                        fontWeight: FontWeight.w600,
                                        color: g.textSecondary,
                                      ),
                                    ),
                                  ],
                                ),
                              ),
                            ),
                          ),
                        ),
                      )
                    else
                      const Spacer(),
                    // Right status & chrome controls shoulder
                    Row(
                      mainAxisSize: MainAxisSize.min,
                      children: [
                        Container(
                          padding: EdgeInsets.symmetric(horizontal: isNarrow ? 7 : 11, vertical: 5),
                          decoration: BoxDecoration(
                            color: g.cardElevated,
                            borderRadius: BorderRadius.circular(20),
                            border: Border.all(
                              color: (_connected ? g.statusOnline : g.statusOffline).withValues(alpha: 0.42),
                              width: 1,
                            ),
                          ),
                          child: Row(
                            mainAxisSize: MainAxisSize.min,
                            children: [
                              Container(
                                width: 7.5,
                                height: 7.5,
                                decoration: BoxDecoration(
                                  shape: BoxShape.circle,
                                  color: _connected ? g.statusOnline : g.statusOffline,
                                  boxShadow: [
                                    BoxShadow(
                                      color: (_connected ? g.statusOnline : g.statusOffline).withValues(alpha: 0.55),
                                      blurRadius: 6,
                                    ),
                                  ],
                                ),
                              ),
                              if (!isNarrow) ...[
                                const SizedBox(width: 6),
                                Text(
                                  _connected ? 'Core Online' : 'Offline',
                                  style: TextStyle(
                                    fontFamily: BradyTheme.fontFamily,
                                    fontSize: 11.2,
                                    fontWeight: FontWeight.w600,
                                    color: g.textPrimary,
                                  ),
                                ),
                              ],
                            ],
                          ),
                        ),
                        if (_unreadReminders > 0) ...[
                          const SizedBox(width: 2),
                          InkWell(
                            borderRadius: BorderRadius.circular(14),
                            onTap: () => setState(() => _selectedIndex = 3),
                            child: Tooltip(
                              message: '$_unreadReminders due reminder(s)',
                              child: Container(
                                padding: const EdgeInsets.symmetric(horizontal: 7, vertical: 3),
                                decoration: BoxDecoration(
                                  color: const Color(0xFFEF4444),
                                  borderRadius: BorderRadius.circular(12),
                                ),
                                child: Row(
                                  mainAxisSize: MainAxisSize.min,
                                  children: [
                                    const Icon(Icons.notifications_active, size: 13, color: Colors.white),
                                    const SizedBox(width: 3),
                                    Text(
                                      _unreadReminders > 9 ? '9+' : '$_unreadReminders',
                                      style: const TextStyle(
                                        color: Colors.white,
                                        fontSize: 10.5,
                                        fontWeight: FontWeight.w700,
                                      ),
                                    ),
                                  ],
                                ),
                              ),
                            ),
                          ),
                        ],
                        if (_pendingToolApproval != null) ...[
                          const SizedBox(width: 2),
                          IconButton(
                            tooltip: 'Pending approval required',
                            visualDensity: VisualDensity.compact,
                            constraints: const BoxConstraints(minWidth: 32, minHeight: 32),
                            padding: EdgeInsets.zero,
                            icon: Icon(Icons.notifications_active_outlined, size: 18, color: g.statusOffline),
                            onPressed: () => setState(() => _selectedIndex = 1),
                          ),
                        ],
                        IconButton(
                          tooltip: 'Server & glass settings',
                          visualDensity: VisualDensity.compact,
                          constraints: const BoxConstraints(minWidth: 32, minHeight: 32),
                          padding: EdgeInsets.zero,
                          icon: Icon(Icons.settings_outlined, size: 18, color: g.textSecondary),
                          onPressed: _openConnectionDialog,
                        ),
                        if (widget.backdrop.isSupported && !isNarrow) ...[
                          const SizedBox(width: 4),
                          _WindowChromeBtn(
                            icon: Icons.remove_rounded,
                            tooltip: 'Minimize',
                            onTap: widget.backdrop.minimize,
                          ),
                          _WindowChromeBtn(
                            icon: widget.backdrop.isMaximized
                                ? Icons.filter_none_rounded
                                : Icons.crop_square_rounded,
                            size: widget.backdrop.isMaximized ? 12 : 13.5,
                            tooltip: widget.backdrop.isMaximized ? 'Restore' : 'Maximize',
                            onTap: widget.backdrop.toggleMaximize,
                          ),
                          _WindowChromeBtn(
                            icon: Icons.close_rounded,
                            tooltip: 'Close',
                            isClose: true,
                            onTap: widget.backdrop.closeWindow,
                          ),
                        ],
                      ],
                    ),
                  ],
                ),
              ),
            ),
            // Body area: detached frosted sidebar pill rail (desktop) + main content
            Expanded(
              child: isWide
                  ? Padding(
                      padding: const EdgeInsets.fromLTRB(14, 4, 14, 14),
                      child: Row(
                        children: [
                          SizedBox(
                            width: 176,
                            child: GlassSurface(
                              borderRadius: 24,
                              elevated: false,
                              fillColor: g.sidebarSurface,
                              borderColor: g.rimSubtle.withValues(alpha: g.isLight ? 0.85 : 0.20),
                              padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 14),
                              child: Column(
                                crossAxisAlignment: CrossAxisAlignment.stretch,
                                children: [
                                  for (int i = 0; i < navItems.length; i++)
                                    Padding(
                                      padding: const EdgeInsets.only(bottom: 7),
                                      child: _GlassSidebarTile(
                                        icon: navItems[i].$1,
                                        label: navItems[i].$2,
                                        selected: _selectedIndex == i,
                                        badgeCount: i == 3 ? _unreadReminders : 0,
                                        onTap: () => setState(() => _selectedIndex = i),
                                      ),
                                    ),
                                  const Spacer(),
                                  Container(
                                    padding: const EdgeInsets.all(10),
                                    decoration: BoxDecoration(
                                      color: g.pillSurface.withValues(alpha: 0.55),
                                      borderRadius: BorderRadius.circular(14),
                                      border: Border.all(color: g.rimSubtle),
                                    ),
                                    child: Text(
                                      'Alt + Space\nfocus anywhere',
                                      textAlign: TextAlign.center,
                                      style: TextStyle(
                                        fontFamily: BradyTheme.fontFamily,
                                        fontSize: 10.2,
                                        height: 1.35,
                                        color: g.textMuted,
                                      ),
                                    ),
                                  ),
                                ],
                              ),
                            ),
                          ),
                          const SizedBox(width: 12),
                          Expanded(
                            child: GlassSurface(
                              borderRadius: 24,
                              elevated: false,
                              fillColor: g.chromeSurface.withValues(alpha: (g.chromeSurface.a - 0.14).clamp(0.18, 0.62)),
                              borderColor: g.rimSubtle.withValues(alpha: g.isLight ? 0.72 : 0.18),
                              child: IndexedStack(index: _selectedIndex, children: pages),
                            ),
                          ),
                        ],
                      ),
                    )
                  : IndexedStack(index: _selectedIndex, children: pages),
            ),
            if (!isWide)
              Container(
                decoration: BoxDecoration(
                  border: Border(top: BorderSide(color: g.rimSubtle, width: 1)),
                ),
                child: NavigationBar(
                  height: isNarrow ? 64 : 74,
                  selectedIndex: _selectedIndex,
                  onDestinationSelected: (idx) => setState(() => _selectedIndex = idx),
                  destinations: [
                    for (int i = 0; i < navItems.length; i++)
                      NavigationDestination(
                        icon: (i == 3 && _unreadReminders > 0)
                            ? Badge.count(count: _unreadReminders, child: Icon(navItems[i].$1))
                            : Icon(navItems[i].$1),
                        selectedIcon: (i == 3 && _unreadReminders > 0)
                            ? Badge.count(count: _unreadReminders, child: Icon(navItems[i].$1))
                            : Icon(navItems[i].$1),
                        label: navItems[i].$2,
                      ),
                  ],
                ),
              ),
          ],
        ),
        ),

        // Startup splash intro: icon zooms out to top-left corner & stylish wordmark pops out!
        if (_splashVisible)
          BradySplashOverlay(
            targetLogoKey: _brandLogoKey,
            onComplete: () {
              if (mounted) setState(() => _splashVisible = false);
            },
          ),
      ],
    );

    final framed = BradyBackground(
      backdropImage: widget.backdrop.backdropImage,
      child: Scaffold(
        backgroundColor: Colors.transparent,
        body: AnimatedScale(
          scale: _splashVisible ? 0.965 : 1.0,
          duration: const Duration(milliseconds: 680),
          curve: Curves.easeOutCubic,
          child: shellBody,
        ),
      ),
    );

    if (!isSculpted) return framed;

    // Do NOT ClipPath against Flutter's opaque black backing color — the native Win32
    // SetWindowRgn + DWMWCP_DONOTROUND clips the true window corners cleanly with zero dark wedges.
    return Stack(
      fit: StackFit.expand,
      children: [
        framed,
        IgnorePointer(
          child: CustomPaint(
            painter: BradySculptedBorderPainter(glass: g, sculpted: isSculpted),
          ),
        ),
      ],
    );
  }
}

class _GlassSidebarTile extends StatelessWidget {
  final IconData icon;
  final String label;
  final bool selected;
  final int badgeCount;
  final VoidCallback onTap;

  const _GlassSidebarTile({
    required this.icon,
    required this.label,
    required this.selected,
    this.badgeCount = 0,
    required this.onTap,
  });

  @override
  Widget build(BuildContext context) {
    final g = BradyTheme.glassOf(context);
    return Material(
      color: Colors.transparent,
      child: InkWell(
        borderRadius: BorderRadius.circular(16),
        onTap: onTap,
        child: AnimatedContainer(
          duration: const Duration(milliseconds: 220),
          curve: Curves.easeOutCubic,
          padding: const EdgeInsets.symmetric(horizontal: 14, vertical: 11),
          decoration: BoxDecoration(
            borderRadius: BorderRadius.circular(16),
            color: selected ? g.pillActiveBg : Colors.transparent,
            border: Border.all(
              color: selected ? g.rimBright.withValues(alpha: 0.72) : Colors.transparent,
              width: 1,
            ),
            boxShadow: selected
                ? [
                    BoxShadow(
                      color: g.shadowColor,
                      blurRadius: 14,
                      offset: const Offset(0, 5),
                    ),
                  ]
                : null,
          ),
          child: Row(
            children: [
              Icon(
                icon,
                size: 19,
                color: selected ? g.pillActiveFg : g.textSecondary,
              ),
              const SizedBox(width: 11),
              Expanded(
                child: Text(
                  label,
                  maxLines: 1,
                  overflow: TextOverflow.ellipsis,
                  style: TextStyle(
                    fontFamily: BradyTheme.fontFamily,
                    fontSize: 13,
                    fontWeight: selected ? FontWeight.w600 : FontWeight.w500,
                    color: selected ? g.pillActiveFg : g.textSecondary,
                  ),
                ),
              ),
              if (badgeCount > 0)
                Container(
                  padding: const EdgeInsets.symmetric(horizontal: 6, vertical: 2),
                  decoration: BoxDecoration(
                    color: const Color(0xFFEF4444),
                    borderRadius: BorderRadius.circular(10),
                  ),
                  child: Text(
                    badgeCount > 9 ? '9+' : '$badgeCount',
                    style: const TextStyle(
                      color: Colors.white,
                      fontSize: 10,
                      fontWeight: FontWeight.w700,
                    ),
                  ),
                ),
            ],
          ),
        ),
      ),
    );
  }
}

class _WindowChromeBtn extends StatefulWidget {
  final IconData icon;
  final double size;
  final String tooltip;
  final bool isClose;
  final VoidCallback onTap;

  const _WindowChromeBtn({
    required this.icon,
    this.size = 15,
    required this.tooltip,
    this.isClose = false,
    required this.onTap,
  });

  @override
  State<_WindowChromeBtn> createState() => _WindowChromeBtnState();
}

class _WindowChromeBtnState extends State<_WindowChromeBtn> {
  bool _hover = false;

  @override
  Widget build(BuildContext context) {
    final g = BradyTheme.glassOf(context);
    final bg = _hover
        ? (widget.isClose
            ? const Color(0xFFD65454).withValues(alpha: 0.85)
            : g.pillSurface)
        : Colors.transparent;
    final fg = _hover && widget.isClose ? Colors.white : g.textSecondary;
    return MouseRegion(
      onEnter: (_) => setState(() => _hover = true),
      onExit: (_) => setState(() => _hover = false),
      child: Tooltip(
        message: widget.tooltip,
        child: InkWell(
          borderRadius: BorderRadius.circular(10),
          onTap: widget.onTap,
          child: AnimatedContainer(
            duration: const Duration(milliseconds: 140),
            width: 30,
            height: 28,
            alignment: Alignment.center,
            decoration: BoxDecoration(color: bg, borderRadius: BorderRadius.circular(10)),
            child: Icon(widget.icon, size: widget.size, color: fg),
          ),
        ),
      ),
    );
  }
}
