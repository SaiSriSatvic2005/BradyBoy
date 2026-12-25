import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:brady_mobile/main.dart';
import 'package:brady_mobile/services/brady_api_client.dart';

MockClient _buildMockHttp({
  Map<String, dynamic>? pendingApproval,
  int approvalResolveStatus = 200,
  String approvalResolveBody = '{"reply": "Done.", "tool_rounds": 1, "tool_events": [], "hit_limit": false, "approval_request": null}',
}) {
  return MockClient((req) async {
    if (req.url.path == '/briefing') {
      return http.Response('{"briefing": ""}', 200);
    }
    if (req.url.path == '/approvals/pending') {
      if (pendingApproval == null) {
        return http.Response('{"pending_approval": null}', 200);
      }
      final tool = pendingApproval['tool'];
      final reason = pendingApproval['reason'];
      return http.Response('{"pending_approval": {"tool": "$tool", "reason": "$reason", "args": {}}}', 200);
    }
    if (req.url.path == '/approvals/tool') {
      return http.Response(approvalResolveBody, approvalResolveStatus);
    }
    if (req.url.path == '/voice/status') {
      return http.Response(
        '{"live_running": false, "speak_replies": true, "wake_word_enabled": false, "fast_tts": true, "stt_model": "tiny.en", "stt_models": ["tiny.en", "base.en"], "brain_mode": "hybrid", "prefer_local_vision": false, "local_vlm_model": "qwen3-vl:2b", "tts_voice": "batman", "tts_presets": ["batman"], "speaker_enrolled": false}',
        200,
      );
    }
    if (req.url.path == '/brain/status') {
      return http.Response(
        '{"brain_mode": "hybrid", "prefer_local_vision": false, "local_vlm_model": "qwen3-vl:2b", "local_server": {"available": false, "server_online": true, "model_installed": false, "backend": "ollama", "models": []}}',
        200,
      );
    }
    if (req.url.path == '/speaker/status') {
      return http.Response('{"enrolled": false, "engine": "neural_campplus_512", "sample_count": 0, "threshold": 0.4}', 200);
    }
    if (req.url.path == '/preferences/pending') {
      return http.Response('{"pending_preferences": []}', 200);
    }
    if (req.url.path == '/widget/settings') {
      return http.Response(
        '{"desktop_widget_enabled": true, "desktop_widget_size": 60, "desktop_widget_opacity": 0.94, "desktop_widget_layout": "arc", "desktop_widget_auto_theme": true, "widget_orbs_enabled": ["mic","chat","cmd","voice","docx","screen","open"], "show_nonce": 0}',
        200,
      );
    }
    if (req.url.path == '/widget/show') {
      return http.Response(
        '{"desktop_widget_enabled": true, "desktop_widget_size": 60, "desktop_widget_opacity": 0.94, "desktop_widget_layout": "arc", "desktop_widget_auto_theme": true, "widget_orbs_enabled": ["mic","chat","cmd","voice","docx","screen","open"], "show_nonce": 1}',
        200,
      );
    }
    if (req.url.path == '/chat/interrupt') {
      return http.Response('{"interrupted": true, "message": "Stopped by user."}', 200);
    }
    return http.Response('{"memories": [], "projects": [], "tasks": [], "reminders": [], "jobs": [], "audit_logs": []}', 200);
  });
}

void main() {
  testWidgets('BradyApp renders desktop navigation shell and tabs', (WidgetTester tester) async {
    final client = BradyApiClient(
      baseUrl: 'http://127.0.0.1:8765',
      apiToken: 'test-token',
      httpClient: _buildMockHttp(),
    );

    await tester.pumpWidget(BradyApp(client: client));
    await tester.pumpAndSettle();

    expect(find.text('Brady'), findsOneWidget);
    expect(find.text('AI COMPANION'), findsOneWidget);
    expect(find.text('Chat'), findsOneWidget);
    expect(find.text('Approvals'), findsOneWidget);
    expect(find.text('Voice'), findsOneWidget);
    expect(find.text('Memory'), findsOneWidget);
    expect(find.text('Widget'), findsOneWidget);
    expect(find.text('Tile 2 Windows'), findsOneWidget);
    expect(find.text('Sort Downloads'), findsOneWidget);

    await tester.tap(find.text('Voice'));
    await tester.pumpAndSettle();
    await tester.scrollUntilVisible(
      find.text('Hybrid Brain & Local VLM Router'),
      250,
      scrollable: find.byType(Scrollable).last,
    );
    expect(find.text('Low-Latency Offline Speech (Fast TTS)'), findsOneWidget);
    expect(find.text('Hybrid Brain & Local VLM Router'), findsOneWidget);
    expect(find.textContaining('not pulled'), findsOneWidget);

    // Open custom royal glass dropdown cleanly and confirm opaque menu renders!
    await tester.tap(find.text('batman (Deep Vigilante DSP)'));
    await tester.pumpAndSettle();
    expect(find.text('batman (Deep Vigilante DSP)'), findsWidgets);
    await tester.tapAt(const Offset(10, 10));
    await tester.pumpAndSettle();

    // Open dedicated Widget Settings page (Desktop Floating Widget only — NO in-app orb!)
    await tester.tap(find.text('Widget'));
    await tester.pumpAndSettle();
    expect(find.text('Desktop Floating Widget Studio'), findsOneWidget);
    expect(find.text('Primary Desktop Widget (Always-on-Top)'), findsOneWidget);
    expect(find.text('Open Desktop Widget Now'), findsOneWidget);
    expect(find.text('In-App Floating Orb'), findsNothing);
    expect(find.text('Show Orb Inside Brady Studio'), findsNothing);
    expect(tester.takeException(), isNull);
  });

  testWidgets('Mobile 360px layout renders without overflow and clears stale 409 approval', (WidgetTester tester) async {
    tester.view.physicalSize = const Size(360, 800);
    tester.view.devicePixelRatio = 1.0;
    addTearDown(tester.view.resetPhysicalSize);
    addTearDown(tester.view.resetDevicePixelRatio);

    final client = BradyApiClient(
      baseUrl: 'http://10.0.2.2:8765',
      apiToken: 'test-token',
      httpClient: _buildMockHttp(
        pendingApproval: {
          'tool': 'browser_navigate',
          'reason': "Tool 'browser_navigate' requires explicit user approval before execution.",
        },
        approvalResolveStatus: 409,
        approvalResolveBody: '{"detail": "No pending tool approval to resolve."}',
      ),
    );

    await tester.pumpWidget(BradyApp(client: client));
    await tester.pumpAndSettle();

    // Pending approval banner renders plain-English wording and clears cleanly on 409 instead of wedging
    expect(find.textContaining('Allow browser_navigate?'), findsOneWidget);
    await tester.tap(find.text('Approve'));
    await tester.pumpAndSettle();
    expect(find.textContaining('Allow browser_navigate?'), findsNothing);
    expect(find.textContaining('Exception: No pending tool approval'), findsNothing);

    // Switch across all 5 bottom navigation tabs cleanly on narrow phone viewport
    for (final label in ['Approvals', 'Voice', 'Memory', 'Widget', 'Chat']) {
      await tester.tap(find.text(label).last);
      await tester.pumpAndSettle();
    }
    expect(tester.takeException(), isNull);
  });

  testWidgets('Desktop widget controls, high-contrast option orb chips, and no in-app orb', (WidgetTester tester) async {
    int showCalls = 0;
    final mock = MockClient((req) async {
      if (req.url.path == '/widget/show') {
        showCalls += 1;
        return http.Response(
          '{"desktop_widget_enabled": true, "desktop_widget_size": 60, "desktop_widget_opacity": 0.94, "desktop_widget_layout": "arc", "desktop_widget_auto_theme": true, "widget_orbs_enabled": ["mic","chat","cmd","voice","docx","screen","open"], "show_nonce": $showCalls}',
          200,
        );
      }
      if (req.url.path == '/widget/settings') {
        return http.Response(
          '{"desktop_widget_enabled": true, "desktop_widget_size": 60, "desktop_widget_opacity": 0.94, "desktop_widget_layout": "arc", "desktop_widget_auto_theme": true, "widget_orbs_enabled": ["mic","chat","cmd","voice","docx","screen","open"], "show_nonce": 0}',
          200,
        );
      }
      if (req.url.path == '/briefing') return http.Response('{"briefing": ""}', 200);
      if (req.url.path == '/approvals/pending') return http.Response('{"pending_approval": null}', 200);
      if (req.url.path == '/voice/status') {
        return http.Response('{"live_running": false, "speak_replies": true, "wake_word_enabled": false, "fast_tts": true, "stt_model": "tiny.en", "stt_models": ["tiny.en"], "brain_mode": "hybrid", "prefer_local_vision": false, "local_vlm_model": "qwen3-vl:2b", "tts_voice": "batman", "tts_presets": ["batman"], "speaker_enrolled": false}', 200);
      }
      if (req.url.path == '/brain/status') {
        return http.Response('{"brain_mode": "hybrid", "local_server": {"available": false, "models": []}}', 200);
      }
      if (req.url.path == '/speaker/status') {
        return http.Response('{"enrolled": false, "engine": "neural_campplus_512", "sample_count": 0, "threshold": 0.4}', 200);
      }
      if (req.url.path == '/preferences/pending') return http.Response('{"pending_preferences": []}', 200);
      return http.Response('{"memories": [], "projects": [], "tasks": [], "reminders": [], "jobs": [], "audit_logs": []}', 200);
    });
    final client = BradyApiClient(
      baseUrl: 'http://127.0.0.1:8765',
      apiToken: 'test-token',
      httpClient: mock,
    );

    await tester.pumpWidget(BradyApp(client: client));
    await tester.pumpAndSettle();

    // No in-app orb mini-chat or floating widget rendered anywhere
    expect(find.byTooltip('Mini Chat'), findsNothing);
    expect(find.text('In-App Floating Orb'), findsNothing);

    await tester.tap(find.text('Widget'));
    await tester.pumpAndSettle();

    await tester.tap(find.text('Open Desktop Widget Now'));
    await tester.pumpAndSettle();
    expect(showCalls, 1);

    await tester.scrollUntilVisible(
      find.text('Floating Option Orbs'),
      250,
      scrollable: find.byType(Scrollable).last,
    );
    expect(find.text('Live Mic ON/OFF'), findsOneWidget);
    expect(find.text('Mini Side Chat'), findsOneWidget);

    // Every selected FilterChip & ChoiceChip MUST have high contrast between background & text color
    for (final chipWidget in tester.widgetList<FilterChip>(find.byType(FilterChip))) {
      if (chipWidget.selected) {
        final bg = chipWidget.selectedColor!;
        final lbl = (chipWidget.label as Text).style!.color!;
        expect((bg.computeLuminance() - lbl.computeLuminance()).abs(), greaterThan(0.35));
      }
    }
    for (final choiceWidget in tester.widgetList<ChoiceChip>(find.byType(ChoiceChip))) {
      if (choiceWidget.selected) {
        final bg = choiceWidget.selectedColor!;
        final lbl = (choiceWidget.label as Text).style!.color!;
        expect((bg.computeLuminance() - lbl.computeLuminance()).abs(), greaterThan(0.35));
      }
    }
    expect(tester.takeException(), isNull);
  });

  testWidgets('Splash intro zooms icon into corner and reveals Brady wordmark cleanly', (WidgetTester tester) async {
    final client = BradyApiClient(
      baseUrl: 'http://127.0.0.1:8765',
      apiToken: 'test-token',
      httpClient: _buildMockHttp(),
    );

    await tester.pumpWidget(BradyApp(client: client, showSplash: true));
    await tester.pump(const Duration(milliseconds: 500));
    await tester.pump(const Duration(milliseconds: 1500));
    await tester.pump(const Duration(milliseconds: 1800));
    await tester.pumpAndSettle();

    expect(find.text('Brady'), findsOneWidget);
    expect(tester.takeException(), isNull);
  });
}
