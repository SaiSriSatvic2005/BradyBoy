import 'dart:async';
import 'dart:io';
import 'package:flutter/foundation.dart';
import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import '../theme/brady_theme.dart';

/// Bridges Brady's Flutter UI to the native Win32 sculpted glass shell:
/// frameless drag/resize/min/max/close, sculpted HRGN silhouette, and real-time
/// desktop-background sampling for adaptive royal obsidian/pearl glass colors.
class DesktopBackdropService extends ChangeNotifier {
  static const MethodChannel _channel = MethodChannel('com.brady.desktop/window');

  bool get isSupported => !kIsWeb && Platform.isWindows;

  GlassThemeMode _mode = GlassThemeMode.auto;
  double _transparency = 0.62;
  bool _isMaximized = false;
  bool _autoIsLight = false;
  Color _sampledTint = const Color(0xFF202530);
  double _lastLuminance = 0.18;
  Uint8List? _backdropBytes;
  String? _wallpaperPath;
  ImageProvider? _imageProvider;
  Timer? _pollTimer;
  Timer? _debounce;
  bool _sampling = false;
  bool _disposed = false;

  GlassThemeMode get mode => _mode;
  double get transparency => _transparency;
  bool get isMaximized => _isMaximized;
  double get lastLuminance => _lastLuminance;
  Color get sampledTint => _sampledTint;
  ImageProvider? get backdropImage => _imageProvider;

  bool get effectiveIsLight {
    switch (_mode) {
      case GlassThemeMode.pearl:
        return true;
      case GlassThemeMode.obsidian:
        return false;
      case GlassThemeMode.auto:
        return _autoIsLight;
    }
  }

  BradyGlassPalette get palette => BradyGlassPalette.adaptive(
        isLight: effectiveIsLight,
        sampledTint: _sampledTint,
        transparency: _transparency,
      );

  void start() {
    if (!isSupported) return;
    _channel.setMethodCallHandler((call) async {
      if (call.method == 'onWindowMovedOrResized') {
        if (call.arguments is bool) {
          final nextMax = call.arguments as bool;
          if (nextMax != _isMaximized) {
            _isMaximized = nextMax;
            notifyListeners();
          }
        }
        _scheduleSample(const Duration(milliseconds: 220));
      }
      return null;
    });
    _syncMaximized();
    _sampleNow();
    _pollTimer?.cancel();
    _pollTimer = Timer.periodic(const Duration(milliseconds: 1800), (_) => _sampleNow());
  }

  @override
  void dispose() {
    _disposed = true;
    _pollTimer?.cancel();
    _debounce?.cancel();
    if (isSupported) {
      _channel.setMethodCallHandler(null);
    }
    super.dispose();
  }

  void setMode(GlassThemeMode next) {
    if (_mode == next) return;
    _mode = next;
    notifyListeners();
  }

  void cycleMode() {
    const values = GlassThemeMode.values;
    _mode = values[(_mode.index + 1) % values.length];
    notifyListeners();
  }

  void setTransparency(double value) {
    final next = value.clamp(0.15, 0.92);
    if ((_transparency - next).abs() < 0.005) return;
    _transparency = next;
    notifyListeners();
  }

  Future<void> _syncMaximized() async {
    if (!isSupported) return;
    try {
      final max = await _channel.invokeMethod<bool>('isMaximized');
      if (!_disposed && max != null && max != _isMaximized) {
        _isMaximized = max;
        notifyListeners();
      }
    } catch (_) {}
  }

  void _scheduleSample(Duration delay) {
    _debounce?.cancel();
    _debounce = Timer(delay, _sampleNow);
  }

  Future<void> _sampleNow() async {
    if (!isSupported || _sampling || _disposed) return;
    _sampling = true;
    try {
      final raw = await _channel.invokeMapMethod<String, dynamic>('sampleBackdrop');
      if (raw == null || _disposed) return;

      bool changed = false;
      final source = (raw['source'] ?? '').toString();
      if (source == 'live_screen' && raw['bmpBytes'] is Uint8List) {
        final bytes = raw['bmpBytes'] as Uint8List;
        final lum = (raw['luminance'] as num?)?.toDouble() ?? _lastLuminance;
        final r = (raw['r'] as num?)?.toInt() ?? (_sampledTint.r * 255).round();
        final g = (raw['g'] as num?)?.toInt() ?? (_sampledTint.g * 255).round();
        final b = (raw['b'] as num?)?.toInt() ?? (_sampledTint.b * 255).round();
        final nextTint = Color.fromARGB(255, r.clamp(0, 255), g.clamp(0, 255), b.clamp(0, 255));

        // Hysteresis so borderline 0.50 screens never flicker between pearl and obsidian.
        final prevLight = _autoIsLight;
        if (_autoIsLight && lum < 0.46) {
          _autoIsLight = false;
        } else if (!_autoIsLight && lum > 0.58) {
          _autoIsLight = true;
        }

        if (_backdropBytes == null ||
            bytes.length != _backdropBytes!.length ||
            (lum - _lastLuminance).abs() > 0.015 ||
            prevLight != _autoIsLight ||
            _colorDelta(_sampledTint, nextTint) > 8) {
          _backdropBytes = bytes;
          _imageProvider = MemoryImage(bytes);
          _lastLuminance = lum;
          _sampledTint = nextTint;
          changed = true;
        }
      } else {
        final wp = (raw['wallpaperPath'] ?? '').toString().trim();
        if (wp.isNotEmpty && wp != _wallpaperPath && File(wp).existsSync()) {
          _wallpaperPath = wp;
          _imageProvider = FileImage(File(wp));
          changed = true;
        }
        if (raw.containsKey('luminance') && raw['luminance'] is num) {
          final lum = (raw['luminance'] as num).toDouble();
          final r = (raw['r'] as num?)?.toInt() ?? (_sampledTint.r * 255).round();
          final g = (raw['g'] as num?)?.toInt() ?? (_sampledTint.g * 255).round();
          final b = (raw['b'] as num?)?.toInt() ?? (_sampledTint.b * 255).round();
          final nextTint = Color.fromARGB(255, r.clamp(0, 255), g.clamp(0, 255), b.clamp(0, 255));
          final prevLight = _autoIsLight;
          if (_autoIsLight && lum < 0.46) {
            _autoIsLight = false;
          } else if (!_autoIsLight && lum > 0.58) {
            _autoIsLight = true;
          }
          if ((lum - _lastLuminance).abs() > 0.015 ||
              prevLight != _autoIsLight ||
              _colorDelta(_sampledTint, nextTint) > 8) {
            _lastLuminance = lum;
            _sampledTint = nextTint;
            changed = true;
          }
        }
      }

      if (changed && !_disposed) {
        notifyListeners();
      }
    } catch (_) {
    } finally {
      _sampling = false;
    }
  }

  static double _colorDelta(Color a, Color b) {
    final dr = (a.r - b.r).abs() * 255.0;
    final dg = (a.g - b.g).abs() * 255.0;
    final db = (a.b - b.b).abs() * 255.0;
    return dr + dg + db;
  }

  Future<void> startDrag() async {
    if (!isSupported) return;
    try {
      await _channel.invokeMethod('startDrag');
    } catch (_) {}
  }

  Future<void> minimize() async {
    if (!isSupported) return;
    try {
      await _channel.invokeMethod('minimize');
    } catch (_) {}
  }

  Future<void> toggleMaximize() async {
    if (!isSupported) return;
    try {
      final nowMax = await _channel.invokeMethod<bool>('toggleMaximize');
      if (!_disposed && nowMax != null) {
        _isMaximized = nowMax;
        notifyListeners();
      }
    } catch (_) {}
  }

  Future<void> closeWindow() async {
    if (!isSupported) return;
    try {
      await _channel.invokeMethod('close');
    } catch (_) {}
  }
}
