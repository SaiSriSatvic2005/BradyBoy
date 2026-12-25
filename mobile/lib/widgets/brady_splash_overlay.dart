import 'dart:math' as math;
import 'dart:ui';
import 'package:flutter/material.dart';
import '../theme/brady_theme.dart';

/// 5-act luxury startup splash (3.6s) transitioning seamlessly into Brady Studio:
/// 1. Centered glass emblem blooms inside rotating double platinum orbital rings + sheen sweep
/// 2. Script "Brady" + "AI COMPANION" gently shimmers beneath over a hairline progress glow
/// 3. Subtitle dissolves & rings collapse as emblem glides along a curved Bezier arc to top-left
/// 4. Soft arrival ripple at corner as the real script wordmark springs/pops out of the icon
/// 5. Frosted veil lifts smoothly revealing Brady Studio settling from 0.96x -> 1.00x
class BradySplashOverlay extends StatefulWidget {
  final GlobalKey targetLogoKey;
  final VoidCallback onComplete;

  const BradySplashOverlay({
    super.key,
    required this.targetLogoKey,
    required this.onComplete,
  });

  @override
  State<BradySplashOverlay> createState() => _BradySplashOverlayState();
}

class _BradySplashOverlayState extends State<BradySplashOverlay>
    with SingleTickerProviderStateMixin {
  late final AnimationController _ctrl;
  Rect? _targetRect;
  bool _completed = false;

  @override
  void initState() {
    super.initState();
    _ctrl = AnimationController(
      vsync: this,
      duration: const Duration(milliseconds: 3600),
    );
    _ctrl.addStatusListener((status) {
      if (status == AnimationStatus.completed && !_completed) {
        _completed = true;
        widget.onComplete();
      }
    });
    WidgetsBinding.instance.addPostFrameCallback((_) {
      _measureTarget();
      if (mounted) _ctrl.forward();
    });
  }

  void _measureTarget() {
    try {
      final ctx = widget.targetLogoKey.currentContext;
      if (ctx != null) {
        final box = ctx.findRenderObject() as RenderBox?;
        if (box != null && box.hasSize) {
          final pos = box.localToGlobal(Offset.zero);
          setState(() => _targetRect = pos & box.size);
        }
      }
    } catch (_) {}
  }

  @override
  void dispose() {
    _ctrl.dispose();
    super.dispose();
  }

  Offset _quadBezier(Offset p0, Offset p1, Offset p2, double t) {
    final u = 1.0 - t;
    return Offset(
      u * u * p0.dx + 2 * u * t * p1.dx + t * t * p2.dx,
      u * u * p0.dy + 2 * u * t * p1.dy + t * t * p2.dy,
    );
  }

  @override
  Widget build(BuildContext context) {
    final g = BradyTheme.glassOf(context);
    final size = MediaQuery.of(context).size;
    final startSize = math.min(156.0, size.shortestSide * 0.32);
    final startCenter = Offset(size.width * 0.5, size.height * 0.43);
    final endRect = _targetRect ?? const Rect.fromLTWH(20, 16, 40, 40);
    final controlPt = Offset(
      startCenter.dx * 0.28 + endRect.center.dx * 0.72,
      startCenter.dy * 0.85,
    );

    return AnimatedBuilder(
      animation: _ctrl,
      builder: (context, _) {
        final t = _ctrl.value;

        // Choreographed normalized timelines
        final emblemIn = Curves.easeOutBack.transform((t / 0.18).clamp(0.0, 1.0));
        final titleIn = Curves.easeOutCubic.transform(((t - 0.16) / 0.16).clamp(0.0, 1.0));
        final titleOut = 1.0 - Curves.easeInCubic.transform(((t - 0.44) / 0.14).clamp(0.0, 1.0));
        final centerTitleAlpha = (titleIn * titleOut).clamp(0.0, 1.0);
        final progressVal = ((t - 0.10) / 0.42).clamp(0.0, 1.0);

        // Flight to top-left corner along curved Bezier arc (0.52 -> 0.76)
        final moveT = Curves.easeInOutCubic.transform(((t - 0.52) / 0.24).clamp(0.0, 1.0));
        final curCenter = _quadBezier(startCenter, controlPt, endRect.center, moveT);
        final curSize = lerpDouble(startSize, endRect.width, moveT)! * (t < 0.18 ? (0.72 + 0.28 * emblemIn) : 1.0);
        final curRect = Rect.fromCenter(center: curCenter, width: curSize, height: curSize);
        final curRadius = lerpDouble(startSize * 0.32, 13.0, moveT)!;

        // Gentle breathing & diagonal glass sheen sweep
        final sheenPhase = ((t - 0.12) / 0.34).clamp(0.0, 1.0);
        final ringsAlpha = (1.0 - Curves.easeIn.transform(((t - 0.46) / 0.18).clamp(0.0, 1.0))).clamp(0.0, 1.0);

        // Corner arrival ripple & popping script wordmark (0.74 -> 0.94)
        final rippleT = ((t - 0.73) / 0.18).clamp(0.0, 1.0);
        final popRaw = ((t - 0.73) / 0.17).clamp(0.0, 1.0);
        final popT = Curves.easeOutBack.transform(popRaw);
        final veilFade = 1.0 - Curves.easeInOutCubic.transform(((t - 0.68) / 0.26).clamp(0.0, 1.0));
        final overlayExit = 1.0 - Curves.easeIn.transform(((t - 0.92) / 0.08).clamp(0.0, 1.0));

        return IgnorePointer(
          ignoring: t > 0.76,
          child: Stack(
            fit: StackFit.expand,
            children: [
              // Frosted royal glass stage veil dissolving into Brady Studio
              if (veilFade > 0.01)
                Opacity(
                  opacity: veilFade,
                  child: BackdropFilter(
                    filter: ImageFilter.blur(
                      sigmaX: 28.0 * veilFade,
                      sigmaY: 28.0 * veilFade,
                    ),
                    child: DecoratedBox(
                      decoration: BoxDecoration(
                        gradient: RadialGradient(
                          center: const Alignment(0, -0.10),
                          radius: 1.05,
                          colors: g.isLight
                              ? [
                                  const Color(0xFFF8F9FC).withValues(alpha: 0.94),
                                  const Color(0xFFDCE1EA).withValues(alpha: 0.97),
                                ]
                              : [
                                  const Color(0xFF1D222D).withValues(alpha: 0.92),
                                  const Color(0xFF080A0E).withValues(alpha: 0.97),
                                ],
                        ),
                      ),
                    ),
                  ),
                ),

              // Double rotating orbital glass rings around centered emblem
              if (ringsAlpha > 0.01)
                Positioned(
                  left: startCenter.dx - startSize * 1.18,
                  top: startCenter.dy - startSize * 1.18,
                  child: Opacity(
                    opacity: ringsAlpha * (t < 0.16 ? (t / 0.16) : 1.0),
                    child: SizedBox(
                      width: startSize * 2.36,
                      height: startSize * 2.36,
                      child: CustomPaint(
                        painter: _SplashOrbitPainter(
                          glass: g,
                          spin: t * math.pi * 2.4,
                          collapse: moveT,
                        ),
                      ),
                    ),
                  ),
                ),

              // Act 2: Centered stylish script wordmark & hairline progress shimmer
              if (centerTitleAlpha > 0.01)
                Positioned(
                  left: 0,
                  right: 0,
                  top: startCenter.dy + startSize * 0.62,
                  child: Opacity(
                    opacity: centerTitleAlpha,
                    child: Transform.translate(
                      offset: Offset(0, 14.0 * (1.0 - titleIn) - 10.0 * (1.0 - titleOut)),
                      child: Column(
                        mainAxisSize: MainAxisSize.min,
                        children: [
                          const BradyWordmark(fontSize: 42, showSubtitle: false),
                          const SizedBox(height: 6),
                          Text(
                            'AI COMPANION  •  STUDIO',
                            style: TextStyle(
                              fontFamily: BradyTheme.fontFamily,
                              fontSize: 10.5,
                              fontWeight: FontWeight.w600,
                              letterSpacing: 4.2,
                              color: g.textSecondary.withValues(alpha: 0.85),
                            ),
                          ),
                          const SizedBox(height: 20),
                          Container(
                            width: 148,
                            height: 2.2,
                            decoration: BoxDecoration(
                              color: g.rimSubtle,
                              borderRadius: BorderRadius.circular(4),
                            ),
                            alignment: Alignment.centerLeft,
                            child: FractionallySizedBox(
                              widthFactor: Curves.easeOutCubic.transform(progressVal),
                              child: Container(
                                decoration: BoxDecoration(
                                  borderRadius: BorderRadius.circular(4),
                                  gradient: LinearGradient(
                                    colors: g.isLight
                                        ? [const Color(0xFF4F596B), const Color(0xFF141820)]
                                        : [const Color(0xFFB8C2D2), const Color(0xFFFFFFFF)],
                                  ),
                                ),
                              ),
                            ),
                          ),
                        ],
                      ),
                    ),
                  ),
                ),

              // Act 4: Soft corner arrival ripple ring
              if (rippleT > 0.01 && rippleT < 0.99)
                Positioned(
                  left: endRect.center.dx - (endRect.width * 1.8),
                  top: endRect.center.dy - (endRect.width * 1.8),
                  child: Opacity(
                    opacity: (1.0 - rippleT) * 0.55,
                    child: Transform.scale(
                      scale: 0.4 + 0.95 * Curves.easeOutCubic.transform(rippleT),
                      child: Container(
                        width: endRect.width * 3.6,
                        height: endRect.width * 3.6,
                        decoration: BoxDecoration(
                          shape: BoxShape.circle,
                          border: Border.all(
                            color: g.rimBright,
                            width: 1.5,
                          ),
                        ),
                      ),
                    ),
                  ),
                ),

              // Act 4: Stylish script wordmark popping right out of the landed corner icon
              if (popRaw > 0.01)
                Positioned(
                  left: endRect.right + 11,
                  top: endRect.top - 2,
                  child: Opacity(
                    opacity: (popRaw.clamp(0.0, 1.0)) * overlayExit,
                    child: Transform.translate(
                      offset: Offset(-22.0 * (1.0 - popRaw), 0),
                      child: Transform.scale(
                        scale: 0.62 + 0.38 * popT,
                        alignment: Alignment.centerLeft,
                        child: const BradyWordmark(fontSize: 27, showSubtitle: true),
                      ),
                    ),
                  ),
                ),

              // Traveling glossy sloth emblem flying along curved Bezier arc
              Positioned.fromRect(
                rect: curRect,
                child: Opacity(
                  opacity: overlayExit,
                  child: ClipRRect(
                    borderRadius: BorderRadius.circular(curRadius),
                    child: Stack(
                      fit: StackFit.expand,
                      children: [
                        Container(
                          padding: EdgeInsets.all(lerpDouble(22.0, 6.0, moveT)!),
                          decoration: BoxDecoration(
                            borderRadius: BorderRadius.circular(curRadius),
                            gradient: LinearGradient(
                              begin: Alignment.topLeft,
                              end: Alignment.bottomRight,
                              colors: g.isLight
                                  ? [const Color(0xFFFFFFFF), const Color(0xFFE1E6EF)]
                                  : [const Color(0xFF2B313D), const Color(0xFF101319)],
                            ),
                            border: Border.all(
                              color: g.rimBright.withValues(alpha: g.isLight ? 0.92 : 0.60),
                              width: lerpDouble(1.8, 1.2, moveT)!,
                            ),
                            boxShadow: [
                              BoxShadow(
                                color: Colors.black.withValues(alpha: g.isLight ? 0.16 : 0.62),
                                blurRadius: lerpDouble(40.0, 12.0, moveT)!,
                                offset: Offset(0, lerpDouble(16.0, 4.0, moveT)!),
                              ),
                              BoxShadow(
                                color: g.rimBright.withValues(alpha: g.isLight ? 0.65 : 0.22),
                                blurRadius: lerpDouble(26.0, 6.0, moveT)!,
                                spreadRadius: 1,
                              ),
                            ],
                          ),
                          child: const BradySlothIcon(),
                        ),
                        // Silky diagonal glass light sheen sweeping across emblem in Act 1
                        if (sheenPhase > 0.01 && sheenPhase < 0.99)
                          IgnorePointer(
                            child: Transform.translate(
                              offset: Offset((sheenPhase - 0.5) * curSize * 2.2, 0),
                              child: Transform.rotate(
                                angle: 0.42,
                                child: Container(
                                  width: curSize * 0.42,
                                  decoration: BoxDecoration(
                                    gradient: LinearGradient(
                                      colors: [
                                        Colors.transparent,
                                        Colors.white.withValues(alpha: g.isLight ? 0.55 : 0.28),
                                        Colors.transparent,
                                      ],
                                    ),
                                  ),
                                ),
                              ),
                            ),
                          ),
                      ],
                    ),
                  ),
                ),
              ),
            ],
          ),
        );
      },
    );
  }
}

class _SplashOrbitPainter extends CustomPainter {
  final BradyGlassPalette glass;
  final double spin;
  final double collapse;

  const _SplashOrbitPainter({
    required this.glass,
    required this.spin,
    required this.collapse,
  });

  @override
  void paint(Canvas canvas, Size size) {
    final center = Offset(size.width / 2, size.height / 2);
    final baseR = size.width * 0.44 * (1.0 - collapse * 0.45);
    final ringPaint = Paint()
      ..style = PaintingStyle.stroke
      ..strokeWidth = 1.0
      ..color = glass.rimBright.withValues(alpha: glass.isLight ? 0.45 : 0.20);
    canvas.drawCircle(center, baseR, ringPaint);
    canvas.drawCircle(center, baseR * 0.80, ringPaint..color = glass.rimSubtle);

    final arcPaint = Paint()
      ..style = PaintingStyle.stroke
      ..strokeWidth = 2.0
      ..strokeCap = StrokeCap.round
      ..color = glass.rimBright.withValues(alpha: glass.isLight ? 0.85 : 0.65);
    canvas.drawArc(
      Rect.fromCircle(center: center, radius: baseR),
      spin,
      1.35,
      false,
      arcPaint,
    );
    canvas.drawArc(
      Rect.fromCircle(center: center, radius: baseR * 0.80),
      -spin * 1.25 + math.pi,
      0.95,
      false,
      arcPaint..strokeWidth = 1.4,
    );
  }

  @override
  bool shouldRepaint(covariant _SplashOrbitPainter oldDelegate) =>
      oldDelegate.spin != spin || oldDelegate.collapse != collapse || oldDelegate.glass != glass;
}
