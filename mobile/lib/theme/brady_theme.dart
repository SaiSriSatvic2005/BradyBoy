import 'dart:math' as math;
import 'dart:ui';
import 'package:flutter/material.dart';

enum GlassThemeMode { auto, obsidian, pearl }

/// Shared optical tokens for Brady's Royal Eye-Comfort Glassy White & Black system.
///
/// Transparency hierarchy:
/// - Outer window shell & canvas: airy translucent glass showing blurred backdrop
/// - Navigation rail / top bar: medium frosted glass
/// - Chat bubbles, composer bar, primary buttons, cards & dialogs: noticeably
///   MORE opaque elevated glass with specular top-edge sheen for effortless legibility.
@immutable
class BradyGlassPalette extends ThemeExtension<BradyGlassPalette> {
  final bool isLight;
  final Color ambientTint;
  final double transparencyLevel; // 0.0 (solid) .. 1.0 (very glassy)

  // Window / chrome layers
  final Color shellTint;
  final Color chromeSurface;
  final Color sidebarSurface;

  // Elevated interactive layers (more opaque!)
  final Color bubbleAssistant;
  final Color bubbleUser;
  final Color cardElevated;
  final Color composerSurface;
  final Color primaryButtonBg;
  final Color primaryButtonFg;
  final Color pillSurface;
  final Color pillActiveBg;
  final Color pillActiveFg;

  // Specular highlights & borders
  final Color rimBright;
  final Color rimSubtle;
  final Color rimActive;
  final Color specularTop;
  final Color shadowColor;

  // Eye-comfort royal typography
  final Color textPrimary;
  final Color textSecondary;
  final Color textMuted;

  // Restrained status indicators
  final Color statusOnline;
  final Color statusOffline;
  final Color errorTint;
  final Color errorBorder;
  final Color errorText;

  const BradyGlassPalette({
    required this.isLight,
    required this.ambientTint,
    required this.transparencyLevel,
    required this.shellTint,
    required this.chromeSurface,
    required this.sidebarSurface,
    required this.bubbleAssistant,
    required this.bubbleUser,
    required this.cardElevated,
    required this.composerSurface,
    required this.primaryButtonBg,
    required this.primaryButtonFg,
    required this.pillSurface,
    required this.pillActiveBg,
    required this.pillActiveFg,
    required this.rimBright,
    required this.rimSubtle,
    required this.rimActive,
    required this.specularTop,
    required this.shadowColor,
    required this.textPrimary,
    required this.textSecondary,
    required this.textMuted,
    required this.statusOnline,
    required this.statusOffline,
    required this.errorTint,
    required this.errorBorder,
    required this.errorText,
  });

  /// Compute an eye-comfort royal obsidian or pearl glass palette softly tinted
  /// by the sampled screen/wallpaper color directly behind Brady.
  factory BradyGlassPalette.adaptive({
    required bool isLight,
    Color? sampledTint,
    double transparency = 0.62,
  }) {
    final t = transparency.clamp(0.15, 0.92);
    // Keep the tint very subtle & royal (never loud neon washes).
    final raw = sampledTint ?? (isLight ? const Color(0xFFDDE2EB) : const Color(0xFF1F242E));
    final hsl = HSLColor.fromColor(raw);
    final calmTint = hsl
        .withSaturation((hsl.saturation * 0.28).clamp(0.0, 0.20))
        .withLightness(isLight ? 0.88 : 0.16)
        .toColor();

    if (isLight) {
      // Royal Pearl — silky frosted alabaster glass with soft obsidian ink
      final base = Color.lerp(const Color(0xFFF1F3F6), calmTint, 0.34)!;
      final elevated = Color.lerp(const Color(0xFFF7F8FB), calmTint, 0.16)!;
      final userTint = Color.lerp(const Color(0xFFE6EAF0), calmTint, 0.24)!;
      return BradyGlassPalette(
        isLight: true,
        ambientTint: calmTint,
        transparencyLevel: t,
        shellTint: base.withValues(alpha: (0.66 - t * 0.30).clamp(0.30, 0.72)),
        chromeSurface: base.withValues(alpha: (0.74 - t * 0.24).clamp(0.42, 0.78)),
        sidebarSurface: base.withValues(alpha: (0.76 - t * 0.24).clamp(0.44, 0.80)),
        // Chat bubbles & important buttons are deliberately MORE opaque for crisp reading!
        bubbleAssistant: elevated.withValues(alpha: 0.86),
        bubbleUser: userTint.withValues(alpha: 0.90),
        cardElevated: elevated.withValues(alpha: 0.84),
        composerSurface: elevated.withValues(alpha: 0.88),
        primaryButtonBg: const Color(0xFF1D2B38).withValues(alpha: 0.96),
        primaryButtonFg: const Color(0xFFF4F7FA),
        pillSurface: const Color(0xFFE1E6EE).withValues(alpha: 0.90),
        pillActiveBg: const Color(0xFF1E2D3D).withValues(alpha: 0.96),
        pillActiveFg: const Color(0xFFF7F9FC),
        rimBright: Colors.white.withValues(alpha: 0.92),
        rimSubtle: const Color(0xFF181C24).withValues(alpha: 0.13),
        rimActive: const Color(0xFF181C24).withValues(alpha: 0.28),
        specularTop: Colors.white.withValues(alpha: 0.68),
        shadowColor: const Color(0xFF12161E).withValues(alpha: 0.12),
        textPrimary: const Color(0xFF15181F),
        textSecondary: const Color(0xFF47505E),
        textMuted: const Color(0xFF6B7484),
        statusOnline: const Color(0xFF2E8B63),
        statusOffline: const Color(0xFF8C7A62),
        errorTint: const Color(0xFFF9EAEA).withValues(alpha: 0.92),
        errorBorder: const Color(0xFFC77D7D).withValues(alpha: 0.45),
        errorText: const Color(0xFF6F2424),
      );
    }

    // Royal Obsidian — smoked crystal dark glass with warm pearl-white ink
    final base = Color.lerp(const Color(0xFF111419), calmTint, 0.36)!;
    final elevated = Color.lerp(const Color(0xFF191D25), calmTint, 0.22)!;
    final userTint = Color.lerp(const Color(0xFF252A34), calmTint, 0.28)!;
    return BradyGlassPalette(
      isLight: false,
      ambientTint: calmTint,
      transparencyLevel: t,
      shellTint: base.withValues(alpha: (0.68 - t * 0.30).clamp(0.32, 0.72)),
      chromeSurface: base.withValues(alpha: (0.76 - t * 0.22).clamp(0.46, 0.80)),
      sidebarSurface: base.withValues(alpha: (0.74 - t * 0.24).clamp(0.42, 0.78)),
      // Chat bubbles & important buttons are deliberately MORE opaque for crisp reading!
      bubbleAssistant: elevated.withValues(alpha: 0.82),
      bubbleUser: userTint.withValues(alpha: 0.88),
      cardElevated: elevated.withValues(alpha: 0.80),
      composerSurface: elevated.withValues(alpha: 0.86),
      primaryButtonBg: const Color(0xFFC5E3D7).withValues(alpha: 0.96),
      primaryButtonFg: const Color(0xFF0E1A16),
      pillSurface: const Color(0xFF232A36).withValues(alpha: 0.88),
      pillActiveBg: const Color(0xFF2E4658).withValues(alpha: 0.96),
      pillActiveFg: const Color(0xFFF5F8FC),
      rimBright: const Color(0xFFF6F8FC).withValues(alpha: 0.42),
      rimSubtle: const Color(0xFFEAF0FA).withValues(alpha: 0.14),
      rimActive: const Color(0xFFF7F9FD).withValues(alpha: 0.46),
      specularTop: const Color(0xFFF7F9FC).withValues(alpha: 0.17),
      shadowColor: Colors.black.withValues(alpha: 0.38),
      textPrimary: const Color(0xFFF1F3F7),
      textSecondary: const Color(0xFFB3BCC8),
      textMuted: const Color(0xFF7D8796),
      statusOnline: const Color(0xFF9AD9BD),
      statusOffline: const Color(0xFFC9C0B4),
      errorTint: const Color(0xFF3A1E22).withValues(alpha: 0.88),
      errorBorder: const Color(0xFFD68D87).withValues(alpha: 0.42),
      errorText: const Color(0xFFF7D5D2),
    );
  }

  @override
  BradyGlassPalette copyWith({bool? isLight, Color? ambientTint, double? transparencyLevel}) {
    return BradyGlassPalette.adaptive(
      isLight: isLight ?? this.isLight,
      sampledTint: ambientTint ?? this.ambientTint,
      transparency: transparencyLevel ?? this.transparencyLevel,
    );
  }

  @override
  BradyGlassPalette lerp(ThemeExtension<BradyGlassPalette>? other, double t) {
    if (other is! BradyGlassPalette) return this;
    return BradyGlassPalette(
      isLight: t < 0.5 ? isLight : other.isLight,
      ambientTint: Color.lerp(ambientTint, other.ambientTint, t)!,
      transparencyLevel: lerpDouble(transparencyLevel, other.transparencyLevel, t)!,
      shellTint: Color.lerp(shellTint, other.shellTint, t)!,
      chromeSurface: Color.lerp(chromeSurface, other.chromeSurface, t)!,
      sidebarSurface: Color.lerp(sidebarSurface, other.sidebarSurface, t)!,
      bubbleAssistant: Color.lerp(bubbleAssistant, other.bubbleAssistant, t)!,
      bubbleUser: Color.lerp(bubbleUser, other.bubbleUser, t)!,
      cardElevated: Color.lerp(cardElevated, other.cardElevated, t)!,
      composerSurface: Color.lerp(composerSurface, other.composerSurface, t)!,
      primaryButtonBg: Color.lerp(primaryButtonBg, other.primaryButtonBg, t)!,
      primaryButtonFg: Color.lerp(primaryButtonFg, other.primaryButtonFg, t)!,
      pillSurface: Color.lerp(pillSurface, other.pillSurface, t)!,
      pillActiveBg: Color.lerp(pillActiveBg, other.pillActiveBg, t)!,
      pillActiveFg: Color.lerp(pillActiveFg, other.pillActiveFg, t)!,
      rimBright: Color.lerp(rimBright, other.rimBright, t)!,
      rimSubtle: Color.lerp(rimSubtle, other.rimSubtle, t)!,
      rimActive: Color.lerp(rimActive, other.rimActive, t)!,
      specularTop: Color.lerp(specularTop, other.specularTop, t)!,
      shadowColor: Color.lerp(shadowColor, other.shadowColor, t)!,
      textPrimary: Color.lerp(textPrimary, other.textPrimary, t)!,
      textSecondary: Color.lerp(textSecondary, other.textSecondary, t)!,
      textMuted: Color.lerp(textMuted, other.textMuted, t)!,
      statusOnline: Color.lerp(statusOnline, other.statusOnline, t)!,
      statusOffline: Color.lerp(statusOffline, other.statusOffline, t)!,
      errorTint: Color.lerp(errorTint, other.errorTint, t)!,
      errorBorder: Color.lerp(errorBorder, other.errorBorder, t)!,
      errorText: Color.lerp(errorText, other.errorText, t)!,
    );
  }
}

class BradyTheme {
  BradyTheme._();

  // Kept for backward compatibility across screens/widgets
  static const Color bgTop = Color(0xFF0E1116);
  static const Color bgMid = Color(0xFF13171E);
  static const Color bgBottom = Color(0xFF191D26);

  static const Color surfaceMatte = Color(0xD8181C24);
  static const Color surfaceCard = Color(0xCC191D25);
  static const Color surfaceElevated = Color(0xE0222731);
  static const Color surfaceUserBubble = Color(0xE0252A34);
  static const Color surfaceAssistantBubble = Color(0xD2191D25);

  static const Color borderHairline = Color(0x24F2F5FA);
  static const Color borderAccent = Color(0x66F0F4FA);

  static const Color accentSage = Color(0xFFE5E9F0);
  static const Color accentSageBright = Color(0xFFF3F5F8);
  static const Color accentSageSoft = Color(0x28F2F5FA);
  static const Color accentSand = Color(0xFFD1CCC2);
  static const Color accentSandContainer = Color(0xCC2A2824);

  static const Color statusOnline = Color(0xFF9AD9BD);
  static const Color statusOffline = Color(0xFFC9C0B4);

  static const Color errorMuted = Color(0xFFD68D87);
  static const Color errorContainer = Color(0xDF3A1E22);

  static const Color textPrimary = Color(0xFFF1F3F7);
  static const Color textSecondary = Color(0xFFB3BCC8);
  static const Color textMuted = Color(0xFF7D8796);

  static const String fontFamily = 'PlusJakartaSans';
  static const String monoFontFamily = 'JetBrainsMono';
  static const String scriptFontFamily = 'Segoe Script';

  static BradyGlassPalette glassOf(BuildContext context) {
    return Theme.of(context).extension<BradyGlassPalette>() ??
        BradyGlassPalette.adaptive(isLight: Theme.of(context).brightness == Brightness.light);
  }

  static TextStyle mono({
    double size = 12,
    Color? color,
    FontWeight weight = FontWeight.w500,
  }) {
    return TextStyle(
      fontFamily: monoFontFamily,
      fontSize: size,
      fontWeight: weight,
      color: color ?? textSecondary,
      fontVariations: [FontVariation('wght', weight.value.toDouble())],
    );
  }

  static TextStyle scriptTitle({
    double size = 27,
    Color color = textPrimary,
    FontWeight weight = FontWeight.w700,
  }) {
    return TextStyle(
      fontFamily: scriptFontFamily,
      fontFamilyFallback: const ['Gabriola', 'Brush Script MT', 'Georgia', fontFamily],
      fontSize: size,
      fontWeight: weight,
      height: 1.0,
      letterSpacing: 0.4,
      color: color,
    );
  }

  static ThemeData buildTheme(BradyGlassPalette glass) {
    final brightness = glass.isLight ? Brightness.light : Brightness.dark;
    final scheme = (glass.isLight ? const ColorScheme.light() : const ColorScheme.dark()).copyWith(
      brightness: brightness,
      primary: glass.primaryButtonBg,
      onPrimary: glass.primaryButtonFg,
      primaryContainer: glass.bubbleUser,
      onPrimaryContainer: glass.textPrimary,
      secondary: glass.pillActiveBg,
      onSecondary: glass.pillActiveFg,
      secondaryContainer: glass.cardElevated,
      onSecondaryContainer: glass.textPrimary,
      tertiary: glass.isLight ? const Color(0xFF5A544A) : const Color(0xFFD6CFC4),
      onTertiary: glass.isLight ? const Color(0xFFF6F5F2) : const Color(0xFF171511),
      tertiaryContainer: glass.isLight
          ? const Color(0xFFECE8E0).withValues(alpha: 0.90)
          : const Color(0xFF282520).withValues(alpha: 0.88),
      onTertiaryContainer: glass.textPrimary,
      error: glass.isLight ? const Color(0xFFB54949) : const Color(0xFFE09792),
      onError: glass.isLight ? Colors.white : const Color(0xFF2A1012),
      errorContainer: glass.errorTint,
      onErrorContainer: glass.errorText,
      surface: glass.shellTint,
      onSurface: glass.textPrimary,
      onSurfaceVariant: glass.textSecondary,
      surfaceContainerLow: glass.chromeSurface,
      surfaceContainerHighest: glass.cardElevated,
      outline: glass.rimActive,
      outlineVariant: glass.rimSubtle,
    );

    final baseText = TextTheme(
      titleLarge: TextStyle(
        fontFamily: fontFamily,
        fontSize: 19,
        fontWeight: FontWeight.w600,
        letterSpacing: -0.3,
        color: glass.textPrimary,
        fontVariations: const [FontVariation('wght', 600)],
      ),
      titleMedium: TextStyle(
        fontFamily: fontFamily,
        fontSize: 15,
        fontWeight: FontWeight.w600,
        letterSpacing: -0.15,
        color: glass.textPrimary,
        fontVariations: const [FontVariation('wght', 600)],
      ),
      titleSmall: TextStyle(
        fontFamily: fontFamily,
        fontSize: 13,
        fontWeight: FontWeight.w600,
        color: glass.textPrimary,
        fontVariations: const [FontVariation('wght', 600)],
      ),
      bodyLarge: TextStyle(
        fontFamily: fontFamily,
        fontSize: 14.5,
        height: 1.48,
        color: glass.textPrimary,
        fontVariations: const [FontVariation('wght', 400)],
      ),
      bodyMedium: TextStyle(
        fontFamily: fontFamily,
        fontSize: 13.5,
        height: 1.46,
        color: glass.textPrimary,
        fontVariations: const [FontVariation('wght', 400)],
      ),
      bodySmall: TextStyle(
        fontFamily: fontFamily,
        fontSize: 12,
        height: 1.38,
        color: glass.textSecondary,
        fontVariations: const [FontVariation('wght', 400)],
      ),
      labelLarge: TextStyle(
        fontFamily: fontFamily,
        fontSize: 13,
        fontWeight: FontWeight.w600,
        letterSpacing: 0.1,
        color: glass.textPrimary,
        fontVariations: const [FontVariation('wght', 600)],
      ),
      labelMedium: TextStyle(
        fontFamily: fontFamily,
        fontSize: 12,
        fontWeight: FontWeight.w500,
        letterSpacing: 0.15,
        color: glass.textSecondary,
        fontVariations: const [FontVariation('wght', 500)],
      ),
      labelSmall: TextStyle(
        fontFamily: fontFamily,
        fontSize: 11,
        fontWeight: FontWeight.w500,
        letterSpacing: 0.2,
        color: glass.textSecondary,
        fontVariations: const [FontVariation('wght', 500)],
      ),
    );

    final solidPopupBg = glass.isLight
        ? const Color(0xF6F6F7FA)
        : const Color(0xF6141820);

    return ThemeData(
      useMaterial3: true,
      brightness: brightness,
      colorScheme: scheme,
      canvasColor: solidPopupBg,
      fontFamily: fontFamily,
      textTheme: baseText,
      extensions: [glass],
      scaffoldBackgroundColor: Colors.transparent,
      tooltipTheme: TooltipThemeData(
        waitDuration: const Duration(milliseconds: 120),
        padding: const EdgeInsets.symmetric(horizontal: 11, vertical: 6),
        textStyle: TextStyle(
          fontFamily: fontFamily,
          fontSize: 11.2,
          fontWeight: FontWeight.w600,
          color: glass.primaryButtonFg,
        ),
        decoration: BoxDecoration(
          color: glass.primaryButtonBg,
          borderRadius: BorderRadius.circular(14),
          border: Border.all(color: glass.rimBright.withValues(alpha: 0.65), width: 1),
          boxShadow: [
            BoxShadow(color: glass.shadowColor, blurRadius: 12, offset: const Offset(0, 4)),
          ],
        ),
      ),
      popupMenuTheme: PopupMenuThemeData(
        color: solidPopupBg,
        surfaceTintColor: Colors.transparent,
        elevation: 16,
        shadowColor: glass.shadowColor,
        shape: RoundedRectangleBorder(
          borderRadius: BorderRadius.circular(18),
          side: BorderSide(color: glass.rimBright.withValues(alpha: glass.isLight ? 0.85 : 0.34), width: 1),
        ),
        textStyle: TextStyle(fontFamily: fontFamily, fontSize: 13, color: glass.textPrimary),
      ),
      menuTheme: MenuThemeData(
        style: MenuStyle(
          backgroundColor: WidgetStatePropertyAll(solidPopupBg),
          surfaceTintColor: const WidgetStatePropertyAll(Colors.transparent),
          elevation: const WidgetStatePropertyAll(16),
          shape: WidgetStatePropertyAll(
            RoundedRectangleBorder(
              borderRadius: BorderRadius.circular(18),
              side: BorderSide(color: glass.rimBright.withValues(alpha: glass.isLight ? 0.85 : 0.34), width: 1),
            ),
          ),
        ),
      ),
      scrollbarTheme: ScrollbarThemeData(
        thickness: const WidgetStatePropertyAll(5),
        radius: const Radius.circular(8),
        thumbVisibility: const WidgetStatePropertyAll(false),
        thumbColor: WidgetStatePropertyAll(
          glass.isLight
              ? const Color(0xFF1A1E26).withValues(alpha: 0.28)
              : const Color(0xFFE6ECF5).withValues(alpha: 0.30),
        ),
        trackColor: const WidgetStatePropertyAll(Colors.transparent),
      ),
      appBarTheme: AppBarTheme(
        backgroundColor: Colors.transparent,
        surfaceTintColor: Colors.transparent,
        elevation: 0,
        scrolledUnderElevation: 0,
        iconTheme: IconThemeData(color: glass.textSecondary, size: 20),
        titleTextStyle: baseText.titleMedium,
      ),
      cardTheme: CardThemeData(
        color: glass.cardElevated,
        surfaceTintColor: Colors.transparent,
        elevation: 0,
        margin: const EdgeInsets.symmetric(vertical: 5),
        shape: RoundedRectangleBorder(
          borderRadius: BorderRadius.circular(20),
          side: BorderSide(color: glass.rimSubtle, width: 1.0),
        ),
      ),
      dialogTheme: DialogThemeData(
        backgroundColor: glass.isLight
            ? const Color(0xF2F5F7FA)
            : const Color(0xF2171B22),
        surfaceTintColor: Colors.transparent,
        shape: RoundedRectangleBorder(
          borderRadius: BorderRadius.circular(24),
          side: BorderSide(color: glass.rimBright, width: 1.0),
        ),
      ),
      inputDecorationTheme: InputDecorationTheme(
        filled: true,
        fillColor: glass.composerSurface,
        contentPadding: const EdgeInsets.symmetric(horizontal: 15, vertical: 12),
        hintStyle: TextStyle(color: glass.textMuted, fontSize: 13.5),
        labelStyle: TextStyle(color: glass.textSecondary, fontSize: 13),
        border: OutlineInputBorder(
          borderRadius: BorderRadius.circular(16),
          borderSide: BorderSide(color: glass.rimSubtle),
        ),
        enabledBorder: OutlineInputBorder(
          borderRadius: BorderRadius.circular(16),
          borderSide: BorderSide(color: glass.rimSubtle),
        ),
        focusedBorder: OutlineInputBorder(
          borderRadius: BorderRadius.circular(16),
          borderSide: BorderSide(color: glass.rimActive, width: 1.3),
        ),
      ),
      filledButtonTheme: FilledButtonThemeData(
        style: FilledButton.styleFrom(
          backgroundColor: glass.primaryButtonBg,
          foregroundColor: glass.primaryButtonFg,
          elevation: 0,
          padding: const EdgeInsets.symmetric(horizontal: 16, vertical: 11),
          shape: RoundedRectangleBorder(
            borderRadius: BorderRadius.circular(14),
          ),
          textStyle: const TextStyle(
            fontFamily: fontFamily,
            fontSize: 13,
            fontWeight: FontWeight.w600,
            fontVariations: [FontVariation('wght', 600)],
          ),
        ),
      ),
      outlinedButtonTheme: OutlinedButtonThemeData(
        style: OutlinedButton.styleFrom(
          foregroundColor: glass.textPrimary,
          side: BorderSide(color: glass.rimActive.withValues(alpha: 0.65), width: 1),
          backgroundColor: glass.pillSurface,
          padding: const EdgeInsets.symmetric(horizontal: 14, vertical: 10),
          shape: RoundedRectangleBorder(
            borderRadius: BorderRadius.circular(14),
          ),
        ),
      ),
      textButtonTheme: TextButtonThemeData(
        style: TextButton.styleFrom(
          foregroundColor: glass.textPrimary,
          shape: RoundedRectangleBorder(
            borderRadius: BorderRadius.circular(12),
          ),
        ),
      ),
      chipTheme: ChipThemeData(
        backgroundColor: glass.pillSurface,
        selectedColor: glass.pillActiveBg,
        disabledColor: glass.pillSurface.withValues(alpha: 0.45),
        checkmarkColor: glass.isLight ? const Color(0xFF9AD9BD) : const Color(0xFF9AD9BD),
        deleteIconColor: glass.pillActiveFg,
        side: WidgetStateBorderSide.resolveWith((states) {
          if (states.contains(WidgetState.selected)) {
            return BorderSide(
              color: glass.isLight
                  ? const Color(0xFF1E2D3D)
                  : const Color(0xFF9AD9BD).withValues(alpha: 0.85),
              width: 1.25,
            );
          }
          return BorderSide(color: glass.rimSubtle, width: 1.0);
        }),
        shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(13)),
        labelStyle: TextStyle(
          fontFamily: fontFamily,
          fontSize: 12.0,
          fontWeight: FontWeight.w500,
          color: WidgetStateColor.resolveWith((states) {
            if (states.contains(WidgetState.selected)) return glass.pillActiveFg;
            if (states.contains(WidgetState.disabled)) return glass.textMuted;
            return glass.textPrimary;
          }),
        ),
        secondaryLabelStyle: TextStyle(
          fontFamily: fontFamily,
          fontSize: 12.0,
          fontWeight: FontWeight.w600,
          color: glass.pillActiveFg,
        ),
        iconTheme: IconThemeData(
          size: 15,
          color: glass.isLight ? glass.textPrimary : glass.textSecondary,
        ),
        padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 4),
      ),
      navigationBarTheme: NavigationBarThemeData(
        backgroundColor: glass.chromeSurface,
        surfaceTintColor: Colors.transparent,
        indicatorColor: glass.pillActiveBg.withValues(alpha: glass.isLight ? 0.16 : 0.45),
        elevation: 0,
        labelTextStyle: WidgetStateProperty.resolveWith((states) {
          final selected = states.contains(WidgetState.selected);
          return TextStyle(
            fontFamily: fontFamily,
            fontSize: 11,
            fontWeight: selected ? FontWeight.w600 : FontWeight.w400,
            color: selected ? glass.textPrimary : glass.textMuted,
          );
        }),
        iconTheme: WidgetStateProperty.resolveWith((states) {
          final selected = states.contains(WidgetState.selected);
          return IconThemeData(
            color: selected ? glass.textPrimary : glass.textMuted,
            size: 22,
          );
        }),
      ),
      segmentedButtonTheme: SegmentedButtonThemeData(
        style: ButtonStyle(
          side: WidgetStateProperty.resolveWith((states) {
            return BorderSide(
              color: states.contains(WidgetState.selected)
                  ? (glass.isLight ? const Color(0xFF1E2D3D) : const Color(0xFF9AD9BD).withValues(alpha: 0.72))
                  : glass.rimSubtle,
              width: states.contains(WidgetState.selected) ? 1.2 : 1.0,
            );
          }),
          shape: WidgetStateProperty.all(
            RoundedRectangleBorder(borderRadius: BorderRadius.circular(13)),
          ),
          backgroundColor: WidgetStateProperty.resolveWith((states) {
            return states.contains(WidgetState.selected)
                ? glass.pillActiveBg
                : glass.pillSurface;
          }),
          foregroundColor: WidgetStateProperty.resolveWith((states) {
            return states.contains(WidgetState.selected)
                ? glass.pillActiveFg
                : glass.textPrimary;
          }),
          iconColor: WidgetStateProperty.resolveWith((states) {
            return states.contains(WidgetState.selected)
                ? const Color(0xFF9AD9BD)
                : glass.textSecondary;
          }),
          textStyle: WidgetStateProperty.resolveWith((states) {
            return TextStyle(
              fontFamily: fontFamily,
              fontSize: 12.5,
              fontWeight: states.contains(WidgetState.selected) ? FontWeight.w700 : FontWeight.w500,
            );
          }),
        ),
      ),
      switchTheme: SwitchThemeData(
        thumbColor: WidgetStateProperty.resolveWith((states) {
          return states.contains(WidgetState.selected)
              ? glass.primaryButtonFg
              : glass.textSecondary;
        }),
        trackColor: WidgetStateProperty.resolveWith((states) {
          return states.contains(WidgetState.selected)
              ? glass.primaryButtonBg
              : glass.pillSurface;
        }),
        trackOutlineColor: WidgetStateProperty.all(glass.rimSubtle),
      ),
      dividerTheme: DividerThemeData(
        color: glass.rimSubtle,
        thickness: 1,
        space: 1,
      ),
    );
  }

  static ThemeData buildDarkTheme() => buildTheme(BradyGlassPalette.adaptive(isLight: false));
}

/// Shared sculpted notched window metrics (kept pixel-matched with flutter_window.cpp).
class BradySculptedMetrics {
  static const double cornerRadius = 26.0;
  static const double leftShoulderW = 258.0;
  static const double rightShoulderW = 304.0;
  static const double notchDepth = 26.0;
  static const double transitionW = 44.0;

  static Path buildPath(Size size, {bool sculpted = true}) {
    final w = size.width;
    final h = size.height;
    final path = Path();
    if (!sculpted || w < 120 || h < 120) {
      path.addRect(Rect.fromLTWH(0, 0, w, h));
      return path;
    }

    final r = math.min(cornerRadius, math.min(w * 0.12, h * 0.12));
    final useNotch = w >= 680.0;
    final d = useNotch ? notchDepth : 0.0;
    final t = useNotch ? transitionW : 0.0;

    if (useNotch) {
      var ls = math.min(leftShoulderW, w * 0.34);
      var rs = w - math.min(rightShoulderW, w * 0.36);
      if (rs - ls < t * 2.4) {
        ls = w * 0.30;
        rs = w * 0.70;
      }

      path.moveTo(0, r);
      path.arcToPoint(Offset(r, 0), radius: Radius.circular(r));
      path.lineTo(ls, 0);
      path.cubicTo(ls + t * 0.56, 0, ls + t * 0.44, d, ls + t, d);
      path.lineTo(rs - t, d);
      path.cubicTo(rs - t * 0.44, d, rs - t * 0.56, 0, rs, 0);
      path.lineTo(w - r, 0);
      path.arcToPoint(Offset(w, r), radius: Radius.circular(r));
    } else {
      path.moveTo(0, r);
      path.arcToPoint(Offset(r, 0), radius: Radius.circular(r));
      path.lineTo(w - r, 0);
      path.arcToPoint(Offset(w, r), radius: Radius.circular(r));
    }

    path.lineTo(w, h - r);
    path.arcToPoint(Offset(w - r, h), radius: Radius.circular(r));
    path.lineTo(r, h);
    path.arcToPoint(Offset(0, h - r), radius: Radius.circular(r));
    path.close();
    return path;
  }
}

class BradySculptedClipper extends CustomClipper<Path> {
  final bool sculpted;
  const BradySculptedClipper({this.sculpted = true});

  @override
  Path getClip(Size size) => BradySculptedMetrics.buildPath(size, sculpted: sculpted);

  @override
  bool shouldReclip(covariant BradySculptedClipper oldClipper) => oldClipper.sculpted != sculpted;
}

/// Specular royal glass bezel painted around the sculpted window outline.
class BradySculptedBorderPainter extends CustomPainter {
  final BradyGlassPalette glass;
  final bool sculpted;

  const BradySculptedBorderPainter({required this.glass, this.sculpted = true});

  @override
  void paint(Canvas canvas, Size size) {
    final path = BradySculptedMetrics.buildPath(size, sculpted: sculpted);

    // Subtle soft glow along the sculpted top glass ridge
    final glowPaint = Paint()
      ..style = PaintingStyle.stroke
      ..strokeWidth = 4.5
      ..maskFilter = const MaskFilter.blur(BlurStyle.normal, 5)
      ..shader = LinearGradient(
        begin: Alignment.topLeft,
        end: Alignment.bottomRight,
        colors: [
          glass.rimBright.withValues(alpha: glass.isLight ? 0.55 : 0.34),
          glass.rimSubtle.withValues(alpha: 0.08),
          glass.rimBright.withValues(alpha: glass.isLight ? 0.30 : 0.16),
          Colors.transparent,
        ],
        stops: const [0.0, 0.38, 0.65, 1.0],
      ).createShader(Offset.zero & size);
    canvas.drawPath(path, glowPaint);

    // Crisp refractive glass edge line
    final rimPaint = Paint()
      ..style = PaintingStyle.stroke
      ..strokeWidth = 1.4
      ..shader = LinearGradient(
        begin: Alignment.topLeft,
        end: Alignment.bottomRight,
        colors: [
          glass.rimBright,
          glass.rimSubtle,
          glass.rimBright.withValues(alpha: glass.isLight ? 0.65 : 0.30),
          glass.rimSubtle,
        ],
        stops: const [0.0, 0.35, 0.62, 1.0],
      ).createShader(Offset.zero & size);
    canvas.drawPath(path, rimPaint);
  }

  @override
  bool shouldRepaint(covariant BradySculptedBorderPainter oldDelegate) =>
      oldDelegate.glass != glass || oldDelegate.sculpted != sculpted;
}

/// Glossy optical glass container with multi-stop diagonal sheen, specular rim,
/// and subtle depth shadow (never matte!).
class GlassSurface extends StatelessWidget {
  final Widget child;
  final double borderRadius;
  final BorderRadius? customRadius;
  final EdgeInsetsGeometry? padding;
  final EdgeInsetsGeometry? margin;
  final Color? fillColor;
  final Color? borderColor;
  final double blurSigma;
  final bool elevated;
  final bool enableBlur;

  const GlassSurface({
    super.key,
    required this.child,
    this.borderRadius = 20,
    this.customRadius,
    this.padding,
    this.margin,
    this.fillColor,
    this.borderColor,
    this.blurSigma = 18,
    this.elevated = true,
    this.enableBlur = false,
  });

  @override
  Widget build(BuildContext context) {
    final g = BradyTheme.glassOf(context);
    final br = customRadius ?? BorderRadius.circular(borderRadius);
    final base = fillColor ?? (elevated ? g.cardElevated : g.chromeSurface);
    final rim = borderColor ?? (elevated ? g.rimActive.withValues(alpha: g.isLight ? 0.72 : 0.42) : g.rimSubtle);

    final inner = Container(
      padding: padding,
      decoration: BoxDecoration(
        borderRadius: br,
        gradient: LinearGradient(
          begin: Alignment.topLeft,
          end: Alignment.bottomRight,
          colors: [
            Color.alphaBlend(g.specularTop.withValues(alpha: g.isLight ? 0.55 : 0.16), base),
            base,
            Color.alphaBlend(
              (g.isLight ? Colors.black : Colors.white).withValues(alpha: 0.03),
              base,
            ),
          ],
          stops: const [0.0, 0.42, 1.0],
        ),
        border: Border.all(color: rim, width: 1.0),
      ),
      child: child,
    );

    final body = enableBlur
        ? ClipRRect(
            borderRadius: br,
            child: BackdropFilter(
              filter: ImageFilter.blur(sigmaX: blurSigma, sigmaY: blurSigma),
              child: inner,
            ),
          )
        : inner;

    return Container(
      margin: margin,
      decoration: BoxDecoration(
        borderRadius: br,
        boxShadow: elevated
            ? [
                BoxShadow(
                  color: g.shadowColor,
                  blurRadius: 20,
                  spreadRadius: -2,
                  offset: const Offset(0, 8),
                ),
              ]
            : null,
      ),
      child: body,
    );
  }
}

/// Background-free crisp Brady sloth silhouette that automatically matches
/// Royal Obsidian (pearl-white sloth) and Royal Pearl (obsidian-black sloth).
class BradySlothIcon extends StatelessWidget {
  final double? size;
  final bool? onLightBackground;

  const BradySlothIcon({super.key, this.size, this.onLightBackground});

  @override
  Widget build(BuildContext context) {
    final g = BradyTheme.glassOf(context);
    final useDarkInk = onLightBackground ?? g.isLight;
    final asset = useDarkInk
        ? 'assets/images/brady_sloth_obsidian.png'
        : 'assets/images/brady_sloth_pearl.png';
    return Image.asset(
      asset,
      width: size,
      height: size,
      fit: BoxFit.contain,
      errorBuilder: (_, __, ___) => Image.asset(
        'assets/images/brady_logo.png',
        width: size,
        height: size,
        fit: BoxFit.contain,
        errorBuilder: (_, __, ___) => Icon(
          Icons.blur_circular_outlined,
          size: size ?? 20,
          color: useDarkInk ? const Color(0xFF161A22) : const Color(0xFFF2F5FA),
        ),
      ),
    );
  }
}

/// Custom glossy royal-glass dropdown with an opaque frosted popup card,
/// specular border, thin scrollbar, hover highlight, and active checkmark pill.
class BradyGlassDropdown<T> extends StatefulWidget {
  final T value;
  final Map<T, String> items;
  final ValueChanged<T> onChanged;
  final bool enabled;
  final double maxWidth;
  final String? hint;

  const BradyGlassDropdown({
    super.key,
    required this.value,
    required this.items,
    required this.onChanged,
    this.enabled = true,
    this.maxWidth = 300,
    this.hint,
  });

  @override
  State<BradyGlassDropdown<T>> createState() => _BradyGlassDropdownState<T>();
}

class _BradyGlassDropdownState<T> extends State<BradyGlassDropdown<T>> {
  final LayerLink _layerLink = LayerLink();
  OverlayEntry? _entry;
  bool _open = false;

  @override
  void dispose() {
    _closeMenu(notify: false);
    super.dispose();
  }

  void _toggleMenu() {
    if (!widget.enabled || widget.items.isEmpty) return;
    if (_open) {
      _closeMenu();
    } else {
      _openMenu();
    }
  }

  void _closeMenu({bool notify = true}) {
    _entry?.remove();
    _entry = null;
    if (notify && mounted) {
      setState(() => _open = false);
    } else {
      _open = false;
    }
  }

  void _openMenu() {
    final overlay = Overlay.of(context, rootOverlay: true);
    final renderBox = context.findRenderObject() as RenderBox?;
    if (renderBox == null || !renderBox.hasSize) return;
    final triggerSize = renderBox.size;
    final triggerOffset = renderBox.localToGlobal(Offset.zero);
    final screenH = MediaQuery.of(context).size.height;
    final screenW = MediaQuery.of(context).size.width;
    final estimatedH = math.min(310.0, widget.items.length * 42.0 + 16.0);
    final spaceBelow = screenH - (triggerOffset.dy + triggerSize.height) - 16.0;
    final openUpward = spaceBelow < estimatedH && triggerOffset.dy > estimatedH;
    final menuW = math.min(math.max(triggerSize.width, 240.0), screenW - 24.0);
    final g = BradyTheme.glassOf(context);
    final popupBg = g.isLight ? const Color(0xF8F5F7FA) : const Color(0xF813171F);

    _entry = OverlayEntry(
      builder: (overlayCtx) {
        return Stack(
          children: [
            Positioned.fill(
              child: GestureDetector(
                behavior: HitTestBehavior.opaque,
                onTap: () => _closeMenu(),
              ),
            ),
            CompositedTransformFollower(
              link: _layerLink,
              showWhenUnlinked: false,
              targetAnchor: openUpward ? Alignment.topLeft : Alignment.bottomLeft,
              followerAnchor: openUpward ? Alignment.bottomLeft : Alignment.topLeft,
              offset: Offset(0, openUpward ? -6 : 6),
              child: Material(
                type: MaterialType.transparency,
                child: TweenAnimationBuilder<double>(
                  tween: Tween(begin: 0.0, end: 1.0),
                  duration: const Duration(milliseconds: 165),
                  curve: Curves.easeOutCubic,
                  builder: (ctx, val, child) => Opacity(
                    opacity: val,
                    child: Transform.translate(
                      offset: Offset(0, (openUpward ? 6 : -6) * (1 - val)),
                      child: Transform.scale(
                        scale: 0.96 + 0.04 * val,
                        alignment: openUpward ? Alignment.bottomLeft : Alignment.topLeft,
                        child: child,
                      ),
                    ),
                  ),
                  child: Container(
                    width: menuW,
                    constraints: BoxConstraints(maxHeight: estimatedH),
                    decoration: BoxDecoration(
                      borderRadius: BorderRadius.circular(18),
                      boxShadow: [
                        BoxShadow(
                          color: Colors.black.withValues(alpha: g.isLight ? 0.18 : 0.56),
                          blurRadius: 28,
                          spreadRadius: 1,
                          offset: const Offset(0, 12),
                        ),
                      ],
                    ),
                    child: ClipRRect(
                      borderRadius: BorderRadius.circular(18),
                      child: BackdropFilter(
                        filter: ImageFilter.blur(sigmaX: 22, sigmaY: 22),
                        child: Container(
                          padding: const EdgeInsets.symmetric(vertical: 6, horizontal: 6),
                          decoration: BoxDecoration(
                            borderRadius: BorderRadius.circular(18),
                            color: popupBg,
                            gradient: LinearGradient(
                              begin: Alignment.topLeft,
                              end: Alignment.bottomRight,
                              colors: [
                                Color.alphaBlend(
                                  g.specularTop.withValues(alpha: g.isLight ? 0.38 : 0.12),
                                  popupBg,
                                ),
                                popupBg,
                              ],
                            ),
                            border: Border.all(
                              color: g.rimBright.withValues(alpha: g.isLight ? 0.90 : 0.36),
                              width: 1.1,
                            ),
                          ),
                          child: Scrollbar(
                            child: SingleChildScrollView(
                              child: Column(
                                mainAxisSize: MainAxisSize.min,
                                crossAxisAlignment: CrossAxisAlignment.stretch,
                                children: [
                                  for (final entry in widget.items.entries)
                                    _BradyGlassDropdownOption(
                                      label: entry.value,
                                      selected: entry.key == widget.value,
                                      glass: g,
                                      onTap: () {
                                        final chosen = entry.key;
                                        _closeMenu();
                                        widget.onChanged(chosen);
                                      },
                                    ),
                                ],
                              ),
                            ),
                          ),
                        ),
                      ),
                    ),
                  ),
                ),
              ),
            ),
          ],
        );
      },
    );

    overlay.insert(_entry!);
    setState(() => _open = true);
  }

  @override
  Widget build(BuildContext context) {
    final g = BradyTheme.glassOf(context);
    final label = widget.items[widget.value] ?? widget.hint ?? widget.value.toString();
    return CompositedTransformTarget(
      link: _layerLink,
      child: ConstrainedBox(
        constraints: BoxConstraints(maxWidth: widget.maxWidth, minWidth: 132),
        child: Material(
          color: Colors.transparent,
          child: InkWell(
            borderRadius: BorderRadius.circular(14),
            onTap: widget.enabled ? _toggleMenu : null,
            child: AnimatedContainer(
              duration: const Duration(milliseconds: 160),
              padding: const EdgeInsets.symmetric(horizontal: 13, vertical: 9),
              decoration: BoxDecoration(
                borderRadius: BorderRadius.circular(14),
                color: g.composerSurface,
                border: Border.all(
                  color: _open
                      ? g.rimBright.withValues(alpha: g.isLight ? 0.95 : 0.62)
                      : g.rimActive.withValues(alpha: g.isLight ? 0.55 : 0.30),
                  width: _open ? 1.3 : 1.0,
                ),
                boxShadow: [
                  BoxShadow(
                    color: g.shadowColor.withValues(alpha: g.isLight ? 0.08 : 0.24),
                    blurRadius: 10,
                    offset: const Offset(0, 3),
                  ),
                ],
              ),
              child: Row(
                mainAxisSize: MainAxisSize.min,
                children: [
                  Expanded(
                    child: Text(
                      label,
                      maxLines: 1,
                      overflow: TextOverflow.ellipsis,
                      style: TextStyle(
                        fontFamily: BradyTheme.fontFamily,
                        fontSize: 12.6,
                        fontWeight: FontWeight.w500,
                        color: widget.enabled ? g.textPrimary : g.textMuted,
                      ),
                    ),
                  ),
                  const SizedBox(width: 8),
                  AnimatedRotation(
                    turns: _open ? 0.5 : 0.0,
                    duration: const Duration(milliseconds: 180),
                    child: Icon(
                      Icons.keyboard_arrow_down_rounded,
                      size: 18,
                      color: widget.enabled ? g.textSecondary : g.textMuted,
                    ),
                  ),
                ],
              ),
            ),
          ),
        ),
      ),
    );
  }
}

class _BradyGlassDropdownOption extends StatefulWidget {
  final String label;
  final bool selected;
  final BradyGlassPalette glass;
  final VoidCallback onTap;

  const _BradyGlassDropdownOption({
    required this.label,
    required this.selected,
    required this.glass,
    required this.onTap,
  });

  @override
  State<_BradyGlassDropdownOption> createState() => _BradyGlassDropdownOptionState();
}

class _BradyGlassDropdownOptionState extends State<_BradyGlassDropdownOption> {
  bool _hover = false;

  @override
  Widget build(BuildContext context) {
    final g = widget.glass;
    final bg = widget.selected
        ? g.pillActiveBg
        : (_hover ? g.pillSurface.withValues(alpha: 0.92) : Colors.transparent);
    final fg = widget.selected ? g.pillActiveFg : g.textPrimary;

    return MouseRegion(
      onEnter: (_) => setState(() => _hover = true),
      onExit: (_) => setState(() => _hover = false),
      child: GestureDetector(
        behavior: HitTestBehavior.opaque,
        onTap: widget.onTap,
        child: AnimatedContainer(
          duration: const Duration(milliseconds: 110),
          margin: const EdgeInsets.symmetric(vertical: 1.5),
          padding: const EdgeInsets.symmetric(horizontal: 11, vertical: 9),
          decoration: BoxDecoration(
            color: bg,
            borderRadius: BorderRadius.circular(11),
            border: widget.selected
                ? Border.all(color: g.rimBright.withValues(alpha: 0.45), width: 0.8)
                : null,
          ),
          child: Row(
            children: [
              Expanded(
                child: Text(
                  widget.label,
                  maxLines: 1,
                  overflow: TextOverflow.ellipsis,
                  style: TextStyle(
                    fontFamily: BradyTheme.fontFamily,
                    fontSize: 12.6,
                    fontWeight: widget.selected ? FontWeight.w600 : FontWeight.w500,
                    color: fg,
                  ),
                ),
              ),
              if (widget.selected) ...[
                const SizedBox(width: 8),
                Icon(Icons.check_rounded, size: 15, color: fg),
              ],
            ],
          ),
        ),
      ),
    );
  }
}

/// Stylish calligraphic Brady brand wordmark with subtle metallic glass sheen.
class BradyWordmark extends StatelessWidget {
  final double fontSize;
  final bool showSubtitle;
  final bool compact;

  const BradyWordmark({
    super.key,
    this.fontSize = 27,
    this.showSubtitle = true,
    this.compact = false,
  });

  @override
  Widget build(BuildContext context) {
    final g = BradyTheme.glassOf(context);
    final shaderColors = g.isLight
        ? [const Color(0xFF0F1218), const Color(0xFF3E4654), const Color(0xFF141820)]
        : [const Color(0xFFFFFFFF), const Color(0xFFD2D8E2), const Color(0xFFF6F7FA)];

    return Column(
      mainAxisSize: MainAxisSize.min,
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        Transform.rotate(
          angle: -0.028,
          alignment: Alignment.centerLeft,
          child: Row(
            mainAxisSize: MainAxisSize.min,
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              ShaderMask(
                blendMode: BlendMode.srcIn,
                shaderCallback: (bounds) => LinearGradient(
                  begin: Alignment.topLeft,
                  end: Alignment.bottomRight,
                  colors: shaderColors,
                ).createShader(bounds),
                child: Text(
                  'Brady',
                  maxLines: 1,
                  softWrap: false,
                  style: BradyTheme.scriptTitle(
                    size: compact ? fontSize * 0.85 : fontSize,
                    color: Colors.white,
                  ),
                ),
              ),
              Padding(
                padding: const EdgeInsets.only(top: 1, left: 2),
                child: Icon(
                  Icons.auto_awesome,
                  size: compact ? 10 : 12,
                  color: g.textPrimary.withValues(alpha: 0.78),
                ),
              ),
            ],
          ),
        ),
        if (showSubtitle && !compact)
          Padding(
            padding: const EdgeInsets.only(left: 2, top: 2),
            child: Text(
              'AI COMPANION',
              maxLines: 1,
              softWrap: false,
              style: TextStyle(
                fontFamily: BradyTheme.fontFamily,
                fontSize: 8.6,
                fontWeight: FontWeight.w600,
                letterSpacing: 3.1,
                color: g.textSecondary.withValues(alpha: 0.88),
              ),
            ),
          ),
      ],
    );
  }
}

/// Optical royal glass window backdrop combining a soft live desktop-screen
/// blur (when available on Windows), specular glass light pools, and subtle refraction.
class BradyBackground extends StatelessWidget {
  final Widget child;
  final ImageProvider? backdropImage;

  const BradyBackground({
    super.key,
    required this.child,
    this.backdropImage,
  });

  @override
  Widget build(BuildContext context) {
    final g = BradyTheme.glassOf(context);
    final topGrad = g.isLight
        ? Color.lerp(const Color(0xFFE7EBF2), g.ambientTint, 0.35)!
        : Color.lerp(const Color(0xFF0C0F14), g.ambientTint, 0.35)!;
    final botGrad = g.isLight
        ? Color.lerp(const Color(0xFFD9DFE9), g.ambientTint, 0.25)!
        : Color.lerp(const Color(0xFF181C24), g.ambientTint, 0.28)!;

    return Stack(
      fit: StackFit.expand,
      children: [
        // Fallback base tone
        DecoratedBox(
          decoration: BoxDecoration(
            gradient: LinearGradient(
              begin: Alignment.topLeft,
              end: Alignment.bottomRight,
              colors: [topGrad, botGrad],
            ),
          ),
        ),
        // Real live desktop / wallpaper behind Brady — blurred for optical frosted glass!
        if (backdropImage != null)
          IgnorePointer(
            child: ClipRect(
              child: ImageFiltered(
                imageFilter: ImageFilter.blur(sigmaX: 28, sigmaY: 28),
                child: Transform.scale(
                  scale: 1.12,
                  child: Image(
                    image: backdropImage!,
                    fit: BoxFit.cover,
                    gaplessPlayback: true,
                    errorBuilder: (_, __, ___) => const SizedBox.shrink(),
                  ),
                ),
              ),
            ),
          ),
        // Adaptive translucent glass tint wash (very transparent shell layer!)
        IgnorePointer(
          child: AnimatedContainer(
            duration: const Duration(milliseconds: 520),
            curve: Curves.easeOutCubic,
            decoration: BoxDecoration(
              gradient: LinearGradient(
                begin: Alignment.topLeft,
                end: Alignment.bottomRight,
                colors: [
                  g.shellTint.withValues(alpha: (g.shellTint.a + 0.14).clamp(0.28, 0.78)),
                  g.shellTint,
                  Color.lerp(g.shellTint, g.ambientTint, 0.28)!
                      .withValues(alpha: (g.shellTint.a + 0.10).clamp(0.24, 0.76)),
                ],
                stops: const [0.0, 0.48, 1.0],
              ),
            ),
          ),
        ),
        // Specular royal diagonal light sheen across the glass pane
        IgnorePointer(
          child: DecoratedBox(
            decoration: BoxDecoration(
              gradient: RadialGradient(
                center: const Alignment(-0.82, -0.88),
                radius: 1.18,
                colors: [
                  (g.isLight ? Colors.white : const Color(0xFFF3F6FC))
                      .withValues(alpha: g.isLight ? 0.34 : 0.10),
                  Colors.transparent,
                ],
              ),
            ),
          ),
        ),
        IgnorePointer(
          child: DecoratedBox(
            decoration: BoxDecoration(
              gradient: RadialGradient(
                center: const Alignment(0.88, 0.92),
                radius: 1.05,
                colors: [
                  (g.isLight ? const Color(0xFF1A1F28) : const Color(0xFFD5DBE6))
                      .withValues(alpha: g.isLight ? 0.045 : 0.065),
                  Colors.transparent,
                ],
              ),
            ),
          ),
        ),
        child,
      ],
    );
  }
}
