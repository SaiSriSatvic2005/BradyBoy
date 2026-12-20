import 'dart:io';
import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'screens/approvals_screen.dart';
import 'screens/chat_screen.dart';
import 'screens/inspector_screen.dart';
import 'screens/voice_settings_screen.dart';
import 'services/brady_api_client.dart';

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
      // Check %BRADY_DATA_DIR%\.env / %LOCALAPPDATA%\BradyAI\.env first (packaged app),
      // then walk up from cwd/executable (dev repo checkout).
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

class BradyApp extends StatelessWidget {
  final BradyApiClient? client;

  const BradyApp({super.key, this.client});

  @override
  Widget build(BuildContext context) {
    return MaterialApp(
      title: 'Brady AI Assistant',
      debugShowCheckedModeBanner: false,
      theme: ThemeData(
        colorSchemeSeed: Colors.indigo,
        useMaterial3: true,
        brightness: Brightness.dark,
      ),
      home: BradyHomeShell(client: client),
    );
  }
}

class BradyHomeShell extends StatefulWidget {
  final BradyApiClient? client;

  const BradyHomeShell({super.key, this.client});

  @override
  State<BradyHomeShell> createState() => _BradyHomeShellState();
}

class _BradyHomeShellState extends State<BradyHomeShell> {
  static const MethodChannel _prefsChannel = MethodChannel('com.example.brady_mobile/prefs');
  late final BradyApiClient _client;
  int _selectedIndex = 0;
  int _connectionVersion = 0;
  bool _connected = false;
  bool _setupPrompted = false;
  Map<String, dynamic>? _pendingToolApproval;

  @override
  void initState() {
    super.initState();
    if (widget.client != null) {
      _client = widget.client!;
    } else {
      final cfg = _resolveInitialConfig();
      _client = BradyApiClient(baseUrl: cfg.baseUrl, apiToken: cfg.apiToken);
      if (Platform.isAndroid) {
        _loadSavedAndroidConnection();
      } else if (Platform.isWindows) {
        WidgetsBinding.instance.addPostFrameCallback((_) => _checkFirstRunSetup());
      }
    }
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
    String? errText;
    try {
      await showDialog<void>(
        context: context,
        barrierDismissible: true,
        builder: (context) => StatefulBuilder(
          builder: (context, setDialogState) => AlertDialog(
            title: const Text('Welcome to Brady — Quick Setup'),
            content: SingleChildScrollView(
              child: Column(
                mainAxisSize: MainAxisSize.min,
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  const Text(
                    'Enter your own Gemini API key to unlock Cloud & Live Voice, '
                    'or skip to use Local / Offline mode (requires Ollama for local LLM).',
                  ),
                  const SizedBox(height: 8),
                  SelectableText(
                    'Get a free key: https://aistudio.google.com/apikey',
                    style: Theme.of(context).textTheme.bodySmall?.copyWith(color: Colors.lightBlueAccent),
                  ),
                  const SizedBox(height: 12),
                  TextField(
                    controller: keyCtrl,
                    obscureText: obscureGemini,
                    decoration: InputDecoration(
                      labelText: 'GEMINI_API_KEY',
                      hintText: 'AIza...',
                      border: const OutlineInputBorder(),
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
                      'Stored locally on this PC only ($dataDir\\.env).',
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
                onPressed: saving ? null : () => Navigator.pop(context),
                child: const Text('Skip (Offline Mode)'),
              ),
              FilledButton(
                onPressed: saving
                    ? null
                    : () async {
                        final raw = keyCtrl.text.trim();
                        if (raw.length < 10) {
                          setDialogState(() => errText = 'Paste your full Gemini API key or click Skip.');
                          return;
                        }
                        setDialogState(() {
                          saving = true;
                          errText = null;
                        });
                        try {
                          await _client.saveSetupConfig(geminiApiKey: raw);
                          if (!context.mounted) return;
                          Navigator.pop(context);
                          if (mounted) {
                            ScaffoldMessenger.of(this.context).showSnackBar(
                              const SnackBar(content: Text('Gemini API key saved! Brady is ready.')),
                            );
                          }
                        } catch (e) {
                          setDialogState(() {
                            saving = false;
                            errText = e.toString().replaceFirst('Exception: ', '');
                          });
                        }
                      },
                child: Text(saving ? 'Saving...' : 'Save & Activate'),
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
      await _prefsChannel.invokeMethod('saveConnection', {
        'baseUrl': url,
        'apiToken': token,
      });
    } catch (_) {}
  }

  String _friendlyConnectionError(String targetUrl, Object err) {
    final raw = err.toString().replaceFirst('Exception: ', '');
    final lower = raw.toLowerCase();
    final isLoopback = targetUrl.contains('127.0.0.1') || targetUrl.contains('localhost');
    if (Platform.isAndroid && isLoopback && (lower.contains('refused') || lower.contains('errno = 111'))) {
      return 'You entered 127.0.0.1, which points to your phone itself—not your PC.\n'
          'Open Brady Desktop on your PC → Settings (gear icon) and enter the shown Phone URL (e.g. http://10.x.x.x:8765).';
    }
    if (!Platform.isAndroid && isLoopback && (lower.contains('refused') || lower.contains('errno = 1225'))) {
      return 'Brady Core is not running on $targetUrl (connection refused).\n'
          'Relaunch Brady AI Assistant (or wait a few seconds for auto-restart).\n'
          'If it keeps stopping, check %LOCALAPPDATA%\\BradyAI\\logs\\desktop_core.log.';
    }
    if (lower.contains('timeoutexception') || lower.contains('timed out')) {
      return 'Connection timed out reaching $targetUrl.\n'
          'Check:\n'
          '1. PC & phone are on the same hotspot/Wi-Fi (or Tailscale).\n'
          '2. URL matches the Phone URL in Brady Desktop Settings (hotspot IP changes after reconnect).\n'
          '3. Windows Firewall allows TCP 8765 (run .\\setup_phone_firewall.ps1 as Admin once on PC).';
    }
    if (lower.contains('401') || lower.contains('unauthorized') || lower.contains('invalid api token') || lower.contains('invalid token')) {
      return 'Reached PC, but BRADY_API_TOKEN was rejected.\n'
          '1. Make sure only ONE Brady server is running on your PC (either dev repo OR installed Brady.exe — not both).\n'
          '2. Click "Copy API Token for Phone" in the currently running Brady Desktop Settings (note: installed Brady uses %LOCALAPPDATA%\\BradyAI\\.env, separate from the repo .env).';
    }
    return raw;
  }

  Future<void> _openConnectionDialog() async {
    final urlCtrl = TextEditingController(text: _client.baseUrl);
    final tokCtrl = TextEditingController(text: _client.apiToken);
    final geminiKeyCtrl = TextEditingController();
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
        if (mounted && !_connected) {
          setState(() => _connected = true);
        }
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
          if (mounted && _connected) {
            setState(() => _connected = false);
          }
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
          builder: (context, setDialogState) => AlertDialog(
            title: const Text('Brady Core Server'),
            content: SingleChildScrollView(
              child: Column(
                mainAxisSize: MainAxisSize.min,
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  TextField(
                    controller: urlCtrl,
                    keyboardType: TextInputType.url,
                    decoration: const InputDecoration(
                      labelText: 'FastAPI URL',
                      hintText: 'http://10.x.x.x:8765 or Tailscale IP',
                    ),
                  ),
                  if (Platform.isAndroid) ...[
                    const SizedBox(height: 6),
                    Text(
                      'Never use 127.0.0.1 on your phone. Use the Phone URL shown in Brady Desktop Settings on your PC.',
                      style: Theme.of(context).textTheme.bodySmall,
                    ),
                  ],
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
                                ? 'Gemini API Key (Core offline — could not verify)'
                                : 'Gemini API Key (status unavailable)')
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
                    const Text(
                      'Local-only mode: BRADY_API_HOST is 127.0.0.1, so your phone/Tailscale cannot connect yet. Set BRADY_API_HOST=0.0.0.0 in .env and restart Brady.',
                      style: TextStyle(fontSize: 12, color: Colors.amberAccent),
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
                      Align(
                        alignment: Alignment.centerLeft,
                        child: TextButton.icon(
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
                      ),
                  ],
                  if (testStatus != null) ...[
                    const SizedBox(height: 10),
                    Text(
                      testStatus!,
                      style: TextStyle(
                        fontSize: 12,
                        color: testOk ? Colors.greenAccent : Colors.redAccent,
                      ),
                    ),
                  ],
                ],
              ),
            ),
            actions: [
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
                          final probe = BradyApiClient(
                            baseUrl: targetUrl,
                            apiToken: targetTok,
                          );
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
          ),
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
    }
  }

  @override
  Widget build(BuildContext context) {
    final pages = [
      ChatScreen(
        client: _client,
        connectionVersion: _connectionVersion,
        pendingToolApproval: _pendingToolApproval,
        onPendingToolChanged: (req) => setState(() => _pendingToolApproval = req),
        onConnectionStatusChanged: (ok) {
          if (mounted && _connected != ok) {
            setState(() => _connected = ok);
          }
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
          if (mounted && _connected != ok) {
            setState(() => _connected = ok);
          }
        },
      ),
      InspectorScreen(
        client: _client,
        connectionVersion: _connectionVersion,
        isActive: _selectedIndex == 3,
      ),
    ];

    final width = MediaQuery.of(context).size.width;
    final isWide = width >= 820;
    final isNarrow = width < 480;

    return Scaffold(
      appBar: AppBar(
        title: Text(
          isNarrow ? 'Brady AI' : 'Brady AI Assistant',
          overflow: TextOverflow.ellipsis,
        ),
        actions: [
          Padding(
            padding: const EdgeInsets.symmetric(horizontal: 4),
            child: Chip(
              visualDensity: VisualDensity.compact,
              avatar: Icon(
                _connected ? Icons.cloud_done : Icons.cloud_off,
                size: 16,
                color: _connected ? Colors.greenAccent : Colors.amberAccent,
              ),
              label: Text(
                _connected ? (isNarrow ? 'Online' : 'Core Online') : 'Offline',
                style: isNarrow ? Theme.of(context).textTheme.labelSmall : null,
              ),
            ),
          ),
          if (_pendingToolApproval != null)
            IconButton(
              tooltip: 'Pending approval required',
              icon: const Icon(Icons.notification_important, color: Colors.amber),
              onPressed: () => setState(() => _selectedIndex = 1),
            ),
          IconButton(
            tooltip: 'Server connection settings',
            icon: const Icon(Icons.settings),
            onPressed: _openConnectionDialog,
          ),
        ],
      ),
      body: isWide
          ? Row(
              children: [
                NavigationRail(
                  selectedIndex: _selectedIndex,
                  onDestinationSelected: (idx) => setState(() => _selectedIndex = idx),
                  labelType: NavigationRailLabelType.all,
                  destinations: const [
                    NavigationRailDestination(icon: Icon(Icons.chat), label: Text('Chat')),
                    NavigationRailDestination(icon: Icon(Icons.verified_user), label: Text('Approvals')),
                    NavigationRailDestination(icon: Icon(Icons.graphic_eq), label: Text('Voice')),
                    NavigationRailDestination(icon: Icon(Icons.memory), label: Text('Memory')),
                  ],
                ),
                const VerticalDivider(width: 1),
                Expanded(child: IndexedStack(index: _selectedIndex, children: pages)),
              ],
            )
          : IndexedStack(index: _selectedIndex, children: pages),
      bottomNavigationBar: isWide
          ? null
          : NavigationBar(
              selectedIndex: _selectedIndex,
              onDestinationSelected: (idx) => setState(() => _selectedIndex = idx),
              destinations: const [
                NavigationDestination(icon: Icon(Icons.chat), label: 'Chat'),
                NavigationDestination(icon: Icon(Icons.verified_user), label: 'Approvals'),
                NavigationDestination(icon: Icon(Icons.graphic_eq), label: 'Voice'),
                NavigationDestination(icon: Icon(Icons.memory), label: 'Memory'),
              ],
            ),
    );
  }
}
