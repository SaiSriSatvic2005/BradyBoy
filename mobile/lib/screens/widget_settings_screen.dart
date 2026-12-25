import 'dart:io';
import 'package:flutter/material.dart';
import '../services/brady_api_client.dart';
import '../services/brady_host_launcher.dart';
import '../theme/brady_theme.dart';

class WidgetSettingsScreen extends StatefulWidget {
  final BradyApiClient client;
  final int connectionVersion;
  final bool isActive;
  final Map<String, dynamic> widgetSettings;
  final ValueChanged<Map<String, dynamic>> onSettingsChanged;

  const WidgetSettingsScreen({
    super.key,
    required this.client,
    this.connectionVersion = 0,
    this.isActive = false,
    required this.widgetSettings,
    required this.onSettingsChanged,
  });

  @override
  State<WidgetSettingsScreen> createState() => _WidgetSettingsScreenState();
}

class _WidgetSettingsScreenState extends State<WidgetSettingsScreen> {
  static const List<(String, String, IconData)> _allOrbs = [
    ('mic', 'Live Mic ON/OFF', Icons.mic_none_rounded),
    ('chat', 'Mini Side Chat', Icons.chat_bubble_outline_rounded),
    ('cmd', '1-Turn Command', Icons.bolt_rounded),
    ('reminders', 'Reminders & Alerts', Icons.notifications_active_outlined),
    ('voice', 'Voice Studio', Icons.graphic_eq_rounded),
    ('docx', 'Web → Word Doc', Icons.description_outlined),
    ('screen', 'Explain Screen', Icons.visibility_outlined),
    ('open', 'Open Brady Studio', Icons.open_in_new_rounded),
  ];

  bool _loading = false;
  bool _saving = false;
  bool _launching = false;
  String? _statusMsg;
  bool _isError = false;

  bool get _desktopEnabled => (widget.widgetSettings['desktop_widget_enabled'] as bool?) ?? true;
  double get _desktopSize => ((widget.widgetSettings['desktop_widget_size'] as num?)?.toDouble() ?? 60.0).clamp(40.0, 120.0);
  double get _desktopOpacity => ((widget.widgetSettings['desktop_widget_opacity'] as num?)?.toDouble() ?? 0.94).clamp(0.45, 1.0);
  String get _layout {
    final raw = (widget.widgetSettings['desktop_widget_layout'] ?? 'arc').toString();
    return (raw == 'ring' || raw == 'arc') ? raw : 'arc';
  }
  bool get _autoTheme => (widget.widgetSettings['desktop_widget_auto_theme'] as bool?) ?? true;
  List<String> get _enabledOrbs {
    final raw = widget.widgetSettings['widget_orbs_enabled'];
    if (raw is List && raw.isNotEmpty) {
      return raw.map((e) => e.toString()).toList();
    }
    return _allOrbs.map((e) => e.$1).toList();
  }

  @override
  void initState() {
    super.initState();
    _loadSettings();
  }

  @override
  void didUpdateWidget(covariant WidgetSettingsScreen oldWidget) {
    super.didUpdateWidget(oldWidget);
    if (widget.connectionVersion != oldWidget.connectionVersion ||
        (widget.isActive && !oldWidget.isActive)) {
      _loadSettings();
    }
  }

  Future<void> _loadSettings() async {
    setState(() => _loading = true);
    try {
      final cfg = await widget.client.getWidgetSettings();
      if (!mounted) return;
      widget.onSettingsChanged(cfg);
      setState(() {
        _isError = false;
        _statusMsg = null;
      });
    } catch (_) {
      // Keep local defaults gracefully if offline
    } finally {
      if (mounted) setState(() => _loading = false);
    }
  }

  String _friendlyError(Object e) {
    final raw = e.toString().replaceFirst('Exception: ', '');
    final lower = raw.toLowerCase();
    if (lower.contains('refused') || lower.contains('errno = 1225') || lower.contains('socket')) {
      return 'Brady Core is offline — click "Open Desktop Widget Now" to start Brady Core & Desktop Widget.';
    }
    return raw;
  }

  Future<void> _applyUpdate(Map<String, dynamic> patch, {bool showSaved = true}) async {
    final optimistic = Map<String, dynamic>.from(widget.widgetSettings)..addAll(patch);
    widget.onSettingsChanged(optimistic);

    setState(() {
      _saving = true;
      _isError = false;
    });
    try {
      final saved = await widget.client.updateWidgetSettings(patch);
      if (!mounted) return;
      widget.onSettingsChanged(saved);
      if (showSaved) {
        setState(() => _statusMsg = 'Widget settings saved & synced live.');
      }
    } catch (e) {
      if (!mounted) return;
      setState(() {
        _isError = true;
        _statusMsg = _friendlyError(e);
      });
    } finally {
      if (mounted) setState(() => _saving = false);
    }
  }

  Future<void> _openDesktopWidgetNow() async {
    setState(() {
      _launching = true;
      _isError = false;
      _statusMsg = 'Opening Desktop Floating Widget...';
    });
    try {
      try {
        final cfg = await widget.client.showDesktopWidget();
        if (!mounted) return;
        widget.onSettingsChanged(cfg);
        setState(() {
          _isError = false;
          _statusMsg = 'Desktop Floating Widget requested! Look near the bottom-right corner of your screen (or Brady tray icon).';
        });
        return;
      } catch (_) {
        // Core offline or unreachable — launch Brady Desktop Host directly on Windows
        if (Platform.isWindows) {
          final msg = await BradyHostLauncher.launchDesktopHost();
          if (!mounted) return;
          setState(() {
            _isError = false;
            _statusMsg = msg;
          });
          return;
        }
        rethrow;
      }
    } catch (e) {
      if (!mounted) return;
      setState(() {
        _isError = true;
        _statusMsg = _friendlyError(e);
      });
    } finally {
      if (mounted) setState(() => _launching = false);
    }
  }

  void _toggleOrb(String id, bool next) {
    final current = List<String>.from(_enabledOrbs);
    if (next) {
      if (!current.contains(id)) current.add(id);
    } else {
      if (current.length <= 1) {
        setState(() {
          _isError = true;
          _statusMsg = 'Keep at least one quick option orb enabled.';
        });
        return;
      }
      current.remove(id);
    }
    _applyUpdate({'widget_orbs_enabled': current});
  }

  @override
  Widget build(BuildContext context) {
    final g = BradyTheme.glassOf(context);
    final orbPreviewSize = _desktopSize.clamp(42.0, 108.0);
    final selectedBorder = g.isLight
        ? const Color(0xFF1E2D3D)
        : const Color(0xFF9AD9BD).withValues(alpha: 0.90);

    return RefreshIndicator(
      onRefresh: _loadSettings,
      child: ListView(
        padding: const EdgeInsets.all(16),
        children: [
          if (_loading || _saving || _launching) const LinearProgressIndicator(),
          if (_statusMsg != null)
            Card(
              color: _isError ? g.errorTint : g.cardElevated,
              child: Padding(
                padding: const EdgeInsets.all(12),
                child: Text(
                  _statusMsg!,
                  style: TextStyle(color: _isError ? g.errorText : g.textPrimary, fontSize: 12.5),
                ),
              ),
            ),

          // Live Visual Preview Card
          Card(
            child: Padding(
              padding: const EdgeInsets.all(18),
              child: Row(
                children: [
                  SizedBox(
                    width: 126,
                    height: 126,
                    child: Center(
                      child: Opacity(
                        opacity: _desktopOpacity,
                        child: AnimatedContainer(
                          duration: const Duration(milliseconds: 180),
                          width: orbPreviewSize,
                          height: orbPreviewSize,
                          decoration: BoxDecoration(
                            shape: BoxShape.circle,
                            gradient: LinearGradient(
                              begin: Alignment.topLeft,
                              end: Alignment.bottomRight,
                              colors: g.isLight
                                  ? [const Color(0xFFFFFFFF), const Color(0xFFDCE2EB)]
                                  : [const Color(0xFF2E3440), const Color(0xFF101319)],
                            ),
                            border: Border.all(
                              color: g.rimBright.withValues(alpha: g.isLight ? 0.90 : 0.65),
                              width: 1.5,
                            ),
                            boxShadow: [
                              BoxShadow(color: g.shadowColor, blurRadius: 16, offset: const Offset(0, 6)),
                            ],
                          ),
                          child: Stack(
                            alignment: Alignment.center,
                            children: [
                              Padding(
                                padding: EdgeInsets.all(orbPreviewSize * 0.19),
                                child: const BradySlothIcon(),
                              ),
                              Positioned(
                                right: orbPreviewSize * 0.08,
                                bottom: orbPreviewSize * 0.08,
                                child: Container(
                                  width: (orbPreviewSize * 0.19).clamp(8.0, 14.0),
                                  height: (orbPreviewSize * 0.19).clamp(8.0, 14.0),
                                  decoration: BoxDecoration(
                                    shape: BoxShape.circle,
                                    color: g.statusOnline,
                                    border: Border.all(
                                      color: g.isLight ? Colors.white : const Color(0xFF101319),
                                      width: 1.6,
                                    ),
                                  ),
                                ),
                              ),
                            ],
                          ),
                        ),
                      ),
                    ),
                  ),
                  const SizedBox(width: 16),
                  Expanded(
                    child: Column(
                      crossAxisAlignment: CrossAxisAlignment.start,
                      children: [
                        Text('Desktop Floating Widget Studio', style: Theme.of(context).textTheme.titleMedium),
                        const SizedBox(height: 6),
                        Text(
                          'Live preview of your always-on-top Windows desktop orb. '
                          'Changes sync immediately across your desktop.',
                          style: Theme.of(context).textTheme.bodySmall,
                        ),
                        const SizedBox(height: 10),
                        Wrap(
                          spacing: 6,
                          runSpacing: 6,
                          children: [
                            Chip(
                              visualDensity: VisualDensity.compact,
                              label: Text(
                                'Desktop: ${_desktopSize.round()} px',
                                style: TextStyle(fontSize: 11, color: g.textPrimary, fontWeight: FontWeight.w600),
                              ),
                            ),
                            Chip(
                              visualDensity: VisualDensity.compact,
                              label: Text(
                                'Layout: ${_layout == 'arc' ? 'Inward Arc' : 'Full Ring'}',
                                style: TextStyle(fontSize: 11, color: g.textPrimary, fontWeight: FontWeight.w600),
                              ),
                            ),
                          ],
                        ),
                        const SizedBox(height: 12),
                        Wrap(
                          spacing: 8,
                          runSpacing: 8,
                          children: [
                            FilledButton.icon(
                              onPressed: _launching ? null : _openDesktopWidgetNow,
                              icon: const Icon(Icons.open_in_new_rounded, size: 17),
                              label: Text(_launching ? 'Opening...' : 'Open Desktop Widget Now'),
                            ),
                            if (_desktopEnabled)
                              OutlinedButton.icon(
                                onPressed: _saving ? null : () => _applyUpdate({'desktop_widget_enabled': false}),
                                icon: const Icon(Icons.visibility_off_outlined, size: 17),
                                label: const Text('Hide Widget'),
                              ),
                          ],
                        ),
                      ],
                    ),
                  ),
                ],
              ),
            ),
          ),

          const SizedBox(height: 12),

          // Primary Windows Desktop Widget Settings
          Card(
            child: Padding(
              padding: const EdgeInsets.all(16),
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  Text('Primary Desktop Widget (Always-on-Top)', style: Theme.of(context).textTheme.titleMedium),
                  const SizedBox(height: 8),
                  SwitchListTile(
                    contentPadding: EdgeInsets.zero,
                    title: const Text('Show Desktop Floating Widget'),
                    subtitle: const Text('Keeps the glossy Brady orb floating over Chrome, VS Code & other apps'),
                    value: _desktopEnabled,
                    onChanged: (v) => _applyUpdate({'desktop_widget_enabled': v}),
                  ),
                  SwitchListTile(
                    contentPadding: EdgeInsets.zero,
                    title: const Text('Adapt Color to Screen Behind Orb'),
                    subtitle: const Text('Switches seamlessly between Royal Obsidian and Royal Pearl glass'),
                    value: _autoTheme,
                    onChanged: (v) => _applyUpdate({'desktop_widget_auto_theme': v}),
                  ),
                  const SizedBox(height: 8),
                  Row(
                    children: [
                      const Expanded(child: Text('Desktop Orb Size')),
                      const SizedBox(width: 8),
                      Text('${_desktopSize.round()} px', style: BradyTheme.mono(size: 11.5, color: g.textSecondary)),
                    ],
                  ),
                  Slider(
                    value: _desktopSize,
                    min: 44,
                    max: 108,
                    divisions: 16,
                    activeColor: g.primaryButtonBg,
                    onChanged: (v) => widget.onSettingsChanged(
                      Map<String, dynamic>.from(widget.widgetSettings)..['desktop_widget_size'] = v.round(),
                    ),
                    onChangeEnd: (v) => _applyUpdate({'desktop_widget_size': v.round()}),
                  ),
                  Wrap(
                    spacing: 8,
                    runSpacing: 6,
                    children: [
                      for (final preset in const [('Compact', 48), ('Standard', 60), ('Large', 76), ('Studio', 92)])
                        Builder(
                          builder: (context) {
                            final isSelected = (_desktopSize.round() - preset.$2).abs() <= 2;
                            return ChoiceChip(
                              selected: isSelected,
                              showCheckmark: true,
                              checkmarkColor: const Color(0xFF9AD9BD),
                              backgroundColor: g.pillSurface,
                              selectedColor: g.pillActiveBg,
                              side: BorderSide(
                                color: isSelected ? selectedBorder : g.rimSubtle,
                                width: isSelected ? 1.3 : 1.0,
                              ),
                              label: Text(
                                '${preset.$1} (${preset.$2})',
                                style: TextStyle(
                                  fontFamily: BradyTheme.fontFamily,
                                  fontSize: 12,
                                  fontWeight: isSelected ? FontWeight.w700 : FontWeight.w500,
                                  color: isSelected ? g.pillActiveFg : g.textPrimary,
                                ),
                              ),
                              onSelected: (_) => _applyUpdate({'desktop_widget_size': preset.$2}),
                            );
                          },
                        ),
                    ],
                  ),
                  const SizedBox(height: 14),
                  Row(
                    children: [
                      const Expanded(child: Text('Widget Glass Opacity')),
                      const SizedBox(width: 8),
                      Text('${(_desktopOpacity * 100).round()}%', style: BradyTheme.mono(size: 11.5, color: g.textSecondary)),
                    ],
                  ),
                  Slider(
                    value: _desktopOpacity,
                    min: 0.50,
                    max: 1.0,
                    divisions: 10,
                    activeColor: g.primaryButtonBg,
                    onChanged: (v) => widget.onSettingsChanged(
                      Map<String, dynamic>.from(widget.widgetSettings)..['desktop_widget_opacity'] = v,
                    ),
                    onChangeEnd: (v) => _applyUpdate({'desktop_widget_opacity': double.parse(v.toStringAsFixed(2))}),
                  ),
                  const SizedBox(height: 8),
                  Wrap(
                    crossAxisAlignment: WrapCrossAlignment.center,
                    spacing: 12,
                    runSpacing: 6,
                    children: [
                      const Text('Option Orbs Layout:'),
                      BradyGlassDropdown<String>(
                        value: _layout,
                        maxWidth: 260,
                        items: const {
                          'arc': 'Smart Inward Arc (Recommended)',
                          'ring': 'Full 360° Orbit Ring',
                        },
                        onChanged: (val) => _applyUpdate({'desktop_widget_layout': val}),
                      ),
                    ],
                  ),
                ],
              ),
            ),
          ),

          const SizedBox(height: 12),

          // Quick Option Orbs Customizer
          Card(
            child: Padding(
              padding: const EdgeInsets.all(16),
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  Text('Floating Option Orbs', style: Theme.of(context).textTheme.titleMedium),
                  const SizedBox(height: 4),
                  Text(
                    'Pick which quick-action orbs fan out when you click the desktop floating widget.',
                    style: Theme.of(context).textTheme.bodySmall,
                  ),
                  const SizedBox(height: 12),
                  Wrap(
                    spacing: 8,
                    runSpacing: 8,
                    children: [
                      for (final orb in _allOrbs)
                        Builder(
                          builder: (context) {
                            final isSelected = _enabledOrbs.contains(orb.$1);
                            return FilterChip(
                              selected: isSelected,
                              showCheckmark: true,
                              checkmarkColor: const Color(0xFF9AD9BD),
                              backgroundColor: g.pillSurface,
                              selectedColor: g.pillActiveBg,
                              side: BorderSide(
                                color: isSelected ? selectedBorder : g.rimSubtle,
                                width: isSelected ? 1.3 : 1.0,
                              ),
                              avatar: Icon(
                                orb.$3,
                                size: 16,
                                color: isSelected ? const Color(0xFF9AD9BD) : g.textSecondary,
                              ),
                              label: Text(
                                orb.$2,
                                style: TextStyle(
                                  fontFamily: BradyTheme.fontFamily,
                                  fontSize: 12.2,
                                  fontWeight: isSelected ? FontWeight.w700 : FontWeight.w500,
                                  color: isSelected ? g.pillActiveFg : g.textPrimary,
                                ),
                              ),
                              onSelected: (sel) => _toggleOrb(orb.$1, sel),
                            );
                          },
                        ),
                    ],
                  ),
                ],
              ),
            ),
          ),
        ],
      ),
    );
  }
}

