import 'dart:convert';
import 'dart:typed_data';
import 'package:http/http.dart' as http;
import 'package:web_socket_channel/web_socket_channel.dart';

class BradyApiException implements Exception {
  final int statusCode;
  final String detail;

  const BradyApiException(this.statusCode, this.detail);

  @override
  String toString() => 'Exception: $detail';
}

class BradyTurnResponse {
  final String reply;
  final int toolRounds;
  final List<dynamic> toolEvents;
  final bool hitLimit;
  final Map<String, dynamic>? approvalRequest;
  final bool? verified;
  final String? heard;
  final int? latencyMs;
  final String? route;
  final String? turnId;
  final Map<String, dynamic>? timings;

  BradyTurnResponse({
    required this.reply,
    required this.toolRounds,
    required this.toolEvents,
    required this.hitLimit,
    this.approvalRequest,
    this.verified,
    this.heard,
    this.latencyMs,
    this.route,
    this.turnId,
    this.timings,
  });

  factory BradyTurnResponse.fromJson(Map<String, dynamic> json) {
    return BradyTurnResponse(
      reply: (json['reply'] ?? '').toString(),
      toolRounds: (json['tool_rounds'] ?? 0) as int,
      toolEvents: (json['tool_events'] as List<dynamic>?) ?? const [],
      hitLimit: (json['hit_limit'] ?? false) as bool,
      approvalRequest: json['approval_request'] as Map<String, dynamic>?,
      verified: json['verified'] as bool?,
      heard: json['heard']?.toString(),
      latencyMs: json['latency_ms'] is int ? json['latency_ms'] as int : null,
      route: json['route']?.toString(),
      turnId: json['turn_id']?.toString(),
      timings: json['timings'] is Map<String, dynamic>
          ? json['timings'] as Map<String, dynamic>
          : null,
    );
  }
}

class BradyApiClient {
  String baseUrl;
  String apiToken;
  final http.Client _http;

  BradyApiClient({
    required this.baseUrl,
    required this.apiToken,
    http.Client? httpClient,
  }) : _http = httpClient ?? http.Client();

  static String normalizeBaseUrl(String raw) {
    var clean = raw.replaceAll('\ufeff', '').replaceAll('\u200b', '').trim();
    if (clean.isEmpty) return '';
    if (!clean.startsWith('http://') && !clean.startsWith('https://')) {
      clean = 'http://$clean';
    }
    return clean.replaceAll(RegExp(r'/+$'), '');
  }

  static String normalizeToken(String raw) {
    var clean = raw
        .replaceAll('\ufeff', '')
        .replaceAll('\u200b', '')
        .replaceAll('\r', '')
        .replaceAll('\n', '')
        .trim();
    if (clean.toUpperCase().startsWith('BRADY_API_TOKEN=')) {
      clean = clean.substring('BRADY_API_TOKEN='.length).trim();
    } else if (clean.toLowerCase().startsWith('bearer ')) {
      clean = clean.substring(7).trim();
    }
    if (clean.length >= 2 &&
        ((clean.startsWith('"') && clean.endsWith('"')) ||
            (clean.startsWith("'") && clean.endsWith("'")))) {
      clean = clean.substring(1, clean.length - 1).trim();
    }
    return clean;
  }

  String get _cleanBase => normalizeBaseUrl(baseUrl);
  String get _cleanToken => normalizeToken(apiToken);

  Map<String, String> get _headers => {
        'Content-Type': 'application/json',
        if (_cleanToken.isNotEmpty) 'Authorization': 'Bearer $_cleanToken',
      };

  Uri _uri(String path) => Uri.parse('$_cleanBase$path');

  Future<Map<String, dynamic>> checkHealth() async {
    final resp = await _http.get(_uri('/health')).timeout(const Duration(seconds: 5));
    return _decodeJson(resp);
  }

  Future<String> getBriefing() async {
    final resp = await _http.get(_uri('/briefing'), headers: _headers).timeout(const Duration(seconds: 15));
    final data = _decodeJson(resp);
    return (data['briefing'] ?? '').toString();
  }

  Future<BradyTurnResponse> sendChat(String message) async {
    final resp = await _http
        .post(
          _uri('/chat'),
          headers: _headers,
          body: jsonEncode({'message': message}),
        )
        .timeout(const Duration(seconds: 90));
    return BradyTurnResponse.fromJson(_decodeJson(resp));
  }

  Future<Map<String, dynamic>?> getPendingApproval() async {
    final resp = await _http.get(_uri('/approvals/pending'), headers: _headers).timeout(const Duration(seconds: 10));
    final data = _decodeJson(resp);
    return data['pending_approval'] as Map<String, dynamic>?;
  }

  Future<BradyTurnResponse> resolveToolApproval(bool approved, {String? approvalId}) async {
    final resp = await _http
        .post(
          _uri('/approvals/tool'),
          headers: _headers,
          body: jsonEncode({
            'approved': approved,
            if (approvalId != null && approvalId.isNotEmpty) 'approval_id': approvalId,
          }),
        )
        .timeout(const Duration(seconds: 90));
    return BradyTurnResponse.fromJson(_decodeJson(resp));
  }

  Future<Map<String, dynamic>> getQrPairingPayload() async {
    final resp = await _http
        .get(_uri('/pairing/qr_payload'), headers: _headers)
        .timeout(const Duration(seconds: 8));
    return _decodeJson(resp);
  }

  void dispose() {
    _http.close();
  }

  Future<BradyTurnResponse> sendVoiceWav(
    Uint8List wavBytes, {
    String? passphrase,
  }) async {
    final req = http.MultipartRequest('POST', _uri('/voice'));
    if (_cleanToken.isNotEmpty) {
      req.headers['Authorization'] = 'Bearer $_cleanToken';
    }
    req.files.add(
      http.MultipartFile.fromBytes('file', wavBytes, filename: 'voice.wav'),
    );
    if (passphrase != null && passphrase.trim().isNotEmpty) {
      req.fields['passphrase'] = passphrase.trim();
    }
    final streamed = await req.send().timeout(const Duration(seconds: 90));
    final resp = await http.Response.fromStream(streamed);
    return BradyTurnResponse.fromJson(_decodeJson(resp));
  }

  Future<BradyTurnResponse> sendMedia(
    Uint8List bytes,
    String filename,
    String message,
  ) async {
    final req = http.MultipartRequest('POST', _uri('/chat/media'));
    if (_cleanToken.isNotEmpty) {
      req.headers['Authorization'] = 'Bearer $_cleanToken';
    }
    req.files.add(http.MultipartFile.fromBytes('file', bytes, filename: filename));
    req.fields['message'] = message;
    final streamed = await req.send().timeout(const Duration(seconds: 90));
    final resp = await http.Response.fromStream(streamed);
    return BradyTurnResponse.fromJson(_decodeJson(resp));
  }

  Future<Map<String, dynamic>> getSpeakerStatus() async {
    final resp = await _http.get(_uri('/speaker/status'), headers: _headers).timeout(const Duration(seconds: 10));
    return _decodeJson(resp);
  }

  Future<Map<String, dynamic>> enrollSpeakerFromMic({int phrases = 5, String? passphrase}) async {
    final resp = await _http
        .post(
          _uri('/speaker/enroll/mic'),
          headers: _headers,
          body: jsonEncode({
            'phrases': phrases,
            if (passphrase != null && passphrase.trim().isNotEmpty) 'passphrase': passphrase.trim(),
          }),
        )
        .timeout(const Duration(seconds: 90));
    return _decodeJson(resp);
  }

  Future<Map<String, dynamic>> deleteSpeakerEnroll() async {
    final resp = await _http.delete(_uri('/speaker/enroll'), headers: _headers).timeout(const Duration(seconds: 10));
    return _decodeJson(resp);
  }

  Future<Map<String, dynamic>> getVoiceStatus() async {
    final resp = await _http.get(_uri('/voice/status'), headers: _headers).timeout(const Duration(seconds: 10));
    return _decodeJson(resp);
  }

  Future<Map<String, dynamic>> getBrainStatus() async {
    final resp = await _http.get(_uri('/brain/status'), headers: _headers).timeout(const Duration(seconds: 10));
    return _decodeJson(resp);
  }

  Future<Map<String, dynamic>> getNetworkInfo() async {
    final resp = await _http.get(_uri('/network/info'), headers: _headers).timeout(const Duration(seconds: 6));
    return _decodeJson(resp);
  }

  Future<Map<String, dynamic>> getSetupStatus() async {
    final resp = await _http.get(_uri('/setup/status'), headers: _headers).timeout(const Duration(seconds: 8));
    return _decodeJson(resp);
  }

  Future<Map<String, dynamic>> saveSetupConfig({
    required String geminiApiKey,
    String? comfortPreset,
    bool? onboardingCompleted,
  }) async {
    final resp = await _http
        .post(
          _uri('/setup/config'),
          headers: _headers,
          body: jsonEncode({
            'gemini_api_key': geminiApiKey.trim(),
            if (comfortPreset != null) 'comfort_preset': comfortPreset,
            if (onboardingCompleted != null) 'onboarding_completed': onboardingCompleted,
          }),
        )
        .timeout(const Duration(seconds: 10));
    return _decodeJson(resp);
  }

  Future<Map<String, dynamic>> saveComfortPreferences({
    required String comfortPreset,
    bool? onboardingCompleted,
  }) async {
    final resp = await _http
        .post(
          _uri('/setup/preferences'),
          headers: _headers,
          body: jsonEncode({
            'comfort_preset': comfortPreset,
            if (onboardingCompleted != null) 'onboarding_completed': onboardingCompleted,
          }),
        )
        .timeout(const Duration(seconds: 10));
    return _decodeJson(resp);
  }

  Future<List<dynamic>> getChatHistory({int limit = 16}) async {
    final resp = await _http
        .get(_uri('/chat/history?limit=$limit'), headers: _headers)
        .timeout(const Duration(seconds: 10));
    return (_decodeJson(resp)['messages'] as List<dynamic>?) ?? const [];
  }

  Future<Map<String, dynamic>> undoFileAction(int undoId) async {
    final resp = await _http
        .post(_uri('/undo/$undoId'), headers: _headers)
        .timeout(const Duration(seconds: 20));
    return _decodeJson(resp);
  }

  Future<String?> issueWsTicket() async {
    try {
      final resp = await _http
          .post(_uri('/auth/ws_ticket'), headers: _headers)
          .timeout(const Duration(seconds: 5));
      if (resp.statusCode == 200) {
        final data = _decodeJson(resp);
        final ticket = (data['ticket'] ?? '').toString().trim();
        return ticket.isNotEmpty ? ticket : null;
      }
    } catch (_) {}
    return null;
  }

  Future<Map<String, dynamic>> updateVoiceSettings({
    bool? speakReplies,
    String? voiceReplyMode,
    bool? wakeWordEnabled,
    String? ttsVoice,
    String? sttModel,
    bool? fastTts,
    String? liveEngine,
    String? brainMode,
    bool? preferLocalVision,
    String? localVlmModel,
    String? localChatModel,
    String? cloudModel,
    String? geminiLiveModel,
  }) async {
    final resp = await _http
        .post(
          _uri('/voice/settings'),
          headers: _headers,
          body: jsonEncode({
            if (speakReplies != null) 'speak_replies': speakReplies,
            if (voiceReplyMode != null) 'voice_reply_mode': voiceReplyMode,
            if (wakeWordEnabled != null) 'wake_word_enabled': wakeWordEnabled,
            if (ttsVoice != null) 'tts_voice': ttsVoice,
            if (sttModel != null) 'stt_model': sttModel,
            if (fastTts != null) 'fast_tts': fastTts,
            if (liveEngine != null) 'live_engine': liveEngine,
            if (brainMode != null) 'brain_mode': brainMode,
            if (preferLocalVision != null) 'prefer_local_vision': preferLocalVision,
            if (localVlmModel != null) 'local_vlm_model': localVlmModel,
            if (localChatModel != null) 'local_chat_model': localChatModel,
            if (cloudModel != null) 'cloud_model': cloudModel,
            if (geminiLiveModel != null) 'gemini_live_model': geminiLiveModel,
          }),
        )
        .timeout(const Duration(seconds: 12));
    return _decodeJson(resp);
  }

  Future<Map<String, dynamic>> previewVoice({String? ttsVoice, bool? fastTts}) async {
    final resp = await _http
        .post(
          _uri('/voice/preview'),
          headers: _headers,
          body: jsonEncode({
            if (ttsVoice != null) 'tts_voice': ttsVoice,
            if (fastTts != null) 'fast_tts': fastTts,
          }),
        )
        .timeout(const Duration(seconds: 25));
    return _decodeJson(resp);
  }

  Future<BradyTurnResponse> triggerMicTurn({double? durationSeconds, bool? speak}) async {
    final resp = await _http
        .post(
          _uri('/voice/mic'),
          headers: _headers,
          body: jsonEncode({
            if (durationSeconds != null) 'duration_seconds': durationSeconds,
            if (speak != null) 'speak': speak,
          }),
        )
        .timeout(const Duration(seconds: 90));
    return BradyTurnResponse.fromJson(_decodeJson(resp));
  }

  Future<Map<String, dynamic>> startLiveVoice() async {
    final resp = await _http.post(_uri('/voice/live/start'), headers: _headers).timeout(const Duration(seconds: 10));
    return _decodeJson(resp);
  }

  Future<Map<String, dynamic>> stopLiveVoice() async {
    final resp = await _http.post(_uri('/voice/live/stop'), headers: _headers).timeout(const Duration(seconds: 10));
    return _decodeJson(resp);
  }

  Future<Map<String, dynamic>> createBackgroundJob(String prompt) async {
    final resp = await _http
        .post(
          _uri('/jobs'),
          headers: _headers,
          body: jsonEncode({'prompt': prompt}),
        )
        .timeout(const Duration(seconds: 15));
    return _decodeJson(resp);
  }

  Future<List<dynamic>> listJobs() async {
    final resp = await _http.get(_uri('/jobs'), headers: _headers).timeout(const Duration(seconds: 15));
    return (_decodeJson(resp)['jobs'] as List<dynamic>?) ?? const [];
  }

  Future<List<dynamic>> listMemories({String? keyword}) async {
    final q = (keyword != null && keyword.trim().isNotEmpty)
        ? '?keyword=${Uri.encodeQueryComponent(keyword.trim())}'
        : '';
    final resp = await _http.get(_uri('/memories$q'), headers: _headers).timeout(const Duration(seconds: 15));
    return (_decodeJson(resp)['memories'] as List<dynamic>?) ?? const [];
  }

  Future<Map<String, dynamic>> createMemory({
    required String category,
    required String content,
    String? memoryKey,
  }) async {
    final resp = await _http
        .post(
          _uri('/memories'),
          headers: _headers,
          body: jsonEncode({
            'category': category,
            'content': content.trim(),
            if (memoryKey != null && memoryKey.trim().isNotEmpty) 'memory_key': memoryKey.trim(),
          }),
        )
        .timeout(const Duration(seconds: 15));
    return _decodeJson(resp);
  }

  Future<Map<String, dynamic>> updateMemory(int memoryId, String content) async {
    final resp = await _http
        .put(
          _uri('/memories/$memoryId'),
          headers: _headers,
          body: jsonEncode({'content': content.trim()}),
        )
        .timeout(const Duration(seconds: 15));
    return _decodeJson(resp);
  }

  Future<void> deleteMemory(int memoryId) async {
    final resp = await _http.delete(_uri('/memories/$memoryId'), headers: _headers).timeout(const Duration(seconds: 15));
    _decodeJson(resp);
  }

  Future<Uint8List> fetchDesktopPeek({int maxWidth = 1024, int quality = 70}) async {
    final resp = await _http
        .get(_uri('/desktop/peek?max_width=$maxWidth&quality=$quality'), headers: _headers)
        .timeout(const Duration(seconds: 15));
    if (resp.statusCode >= 400) {
      throw BradyApiException(resp.statusCode, 'Desktop peek failed (${resp.statusCode})');
    }
    return resp.bodyBytes;
  }

  Future<Map<String, dynamic>> sendTrackpadAction({
    required String action,
    double? xNorm,
    double? yNorm,
    int dx = 0,
    int dy = 0,
    String? text,
    bool pressEnter = false,
  }) async {
    final resp = await _http
        .post(
          _uri('/desktop/trackpad'),
          headers: _headers,
          body: jsonEncode({
            'action': action,
            if (xNorm != null) 'x_norm': xNorm,
            if (yNorm != null) 'y_norm': yNorm,
            'dx': dx,
            'dy': dy,
            if (text != null) 'text': text,
            'press_enter': pressEnter,
          }),
        )
        .timeout(const Duration(seconds: 12));
    return _decodeJson(resp);
  }

  Future<List<dynamic>> listSkills({String? query}) async {
    final q = (query != null && query.trim().isNotEmpty)
        ? '?q=${Uri.encodeQueryComponent(query.trim())}'
        : '';
    final resp = await _http.get(_uri('/skills$q'), headers: _headers).timeout(const Duration(seconds: 15));
    return (_decodeJson(resp)['skills'] as List<dynamic>?) ?? const [];
  }

  Future<Map<String, dynamic>> runSkill(dynamic skillId, {Map<String, dynamic>? params}) async {
    final resp = await _http
        .post(
          _uri('/skills/$skillId/run'),
          headers: _headers,
          body: jsonEncode({'params': params ?? const {}}),
        )
        .timeout(const Duration(seconds: 60));
    return _decodeJson(resp);
  }

  Future<void> deleteSkill(dynamic skillId) async {
    final resp = await _http.delete(_uri('/skills/$skillId'), headers: _headers).timeout(const Duration(seconds: 15));
    _decodeJson(resp);
  }

  Future<List<dynamic>> searchRecall({String query = '', int limit = 25}) async {
    final q = Uri.encodeQueryComponent(query.trim());
    final resp = await _http
        .get(_uri('/recall/search?q=$q&limit=$limit'), headers: _headers)
        .timeout(const Duration(seconds: 15));
    return (_decodeJson(resp)['events'] as List<dynamic>?) ?? const [];
  }

  Future<Map<String, dynamic>> clearRecall() async {
    final resp = await _http.delete(_uri('/recall'), headers: _headers).timeout(const Duration(seconds: 15));
    return _decodeJson(resp);
  }

  Future<Map<String, dynamic>> getRecentTraces({int limit = 50}) async {
    final resp = await _http
        .get(_uri('/traces/recent?limit=$limit'), headers: _headers)
        .timeout(const Duration(seconds: 15));
    return _decodeJson(resp);
  }

  Future<List<dynamic>> listPendingPreferences() async {
    final resp = await _http.get(_uri('/preferences/pending'), headers: _headers).timeout(const Duration(seconds: 15));
    return (_decodeJson(resp)['pending_preferences'] as List<dynamic>?) ?? const [];
  }

  Future<Map<String, dynamic>> resolvePreference(int pendingId, String confirmation) async {
    final resp = await _http
        .post(
          _uri('/preferences/$pendingId'),
          headers: _headers,
          body: jsonEncode({'confirmation': confirmation}),
        )
        .timeout(const Duration(seconds: 15));
    return _decodeJson(resp);
  }

  Future<List<dynamic>> listProjects() async {
    final resp = await _http.get(_uri('/projects'), headers: _headers).timeout(const Duration(seconds: 15));
    return (_decodeJson(resp)['projects'] as List<dynamic>?) ?? const [];
  }

  Future<List<dynamic>> listTasks() async {
    final resp = await _http.get(_uri('/tasks'), headers: _headers).timeout(const Duration(seconds: 15));
    return (_decodeJson(resp)['tasks'] as List<dynamic>?) ?? const [];
  }

  Future<void> completeTask(int taskId) async {
    final resp = await _http.post(_uri('/tasks/$taskId/complete'), headers: _headers).timeout(const Duration(seconds: 15));
    _decodeJson(resp);
  }

  Future<List<dynamic>> listReminders() async {
    final resp = await _http.get(_uri('/reminders'), headers: _headers).timeout(const Duration(seconds: 15));
    return (_decodeJson(resp)['reminders'] as List<dynamic>?) ?? const [];
  }

  Future<Map<String, dynamic>> listRemindersPayload() async {
    final resp = await _http.get(_uri('/reminders'), headers: _headers).timeout(const Duration(seconds: 15));
    return _decodeJson(resp);
  }

  Future<Map<String, dynamic>> createReminder({
    required String title,
    int minutesFromNow = 15,
  }) async {
    final resp = await _http
        .post(
          _uri('/reminders'),
          headers: _headers,
          body: jsonEncode({
            'title': title.trim(),
            'minutes_from_now': minutesFromNow,
          }),
        )
        .timeout(const Duration(seconds: 15));
    return _decodeJson(resp);
  }

  Future<Map<String, dynamic>> ackReminder(int reminderId) async {
    final resp = await _http
        .post(_uri('/reminders/$reminderId/ack'), headers: _headers)
        .timeout(const Duration(seconds: 15));
    return _decodeJson(resp);
  }

  Future<Map<String, dynamic>> ackAllReminders() async {
    final resp = await _http
        .post(_uri('/reminders/ack_all'), headers: _headers)
        .timeout(const Duration(seconds: 15));
    return _decodeJson(resp);
  }

  Future<Map<String, dynamic>> snoozeReminder(int reminderId, {int minutes = 10}) async {
    final resp = await _http
        .post(
          _uri('/reminders/$reminderId/snooze'),
          headers: _headers,
          body: jsonEncode({'minutes': minutes}),
        )
        .timeout(const Duration(seconds: 15));
    return _decodeJson(resp);
  }

  Future<void> cancelReminder(int reminderId) async {
    final resp = await _http.post(_uri('/reminders/$reminderId/cancel'), headers: _headers).timeout(const Duration(seconds: 15));
    _decodeJson(resp);
  }

  Future<List<dynamic>> listAuditLogs() async {
    final resp = await _http.get(_uri('/audit?limit=30'), headers: _headers).timeout(const Duration(seconds: 15));
    return (_decodeJson(resp)['audit_logs'] as List<dynamic>?) ?? const [];
  }

  Future<Map<String, dynamic>> summarizeBrowserToDocx({
    String? url,
    String? instruction,
    bool openAfter = false,
  }) async {
    final resp = await _http
        .post(
          _uri('/tools/summarize_browser_to_docx'),
          headers: _headers,
          body: jsonEncode({
            if (url != null && url.trim().isNotEmpty) 'url': url.trim(),
            if (instruction != null && instruction.trim().isNotEmpty) 'instruction': instruction.trim(),
            'open_after': openAfter,
          }),
        )
        .timeout(const Duration(seconds: 90));
    return _decodeJson(resp);
  }

  Future<Map<String, dynamic>> explainScreen({String? question}) async {
    final resp = await _http
        .post(
          _uri('/tools/explain_screen'),
          headers: _headers,
          body: jsonEncode({
            if (question != null && question.trim().isNotEmpty) 'question': question.trim(),
          }),
        )
        .timeout(const Duration(seconds: 45));
    return _decodeJson(resp);
  }

  Future<Map<String, dynamic>> openLocalFile(String path) async {
    final resp = await _http
        .post(
          _uri('/tools/open_file'),
          headers: _headers,
          body: jsonEncode({'path': path}),
        )
        .timeout(const Duration(seconds: 10));
    return _decodeJson(resp);
  }

  Future<Map<String, dynamic>> interruptChat({String? reason}) async {
    final resp = await _http
        .post(
          _uri('/chat/interrupt'),
          headers: _headers,
          body: jsonEncode({
            if (reason != null && reason.trim().isNotEmpty) 'reason': reason.trim(),
          }),
        )
        .timeout(const Duration(seconds: 6));
    return _decodeJson(resp);
  }

  Future<Map<String, dynamic>> steerChat(String instruction) async {
    final resp = await _http
        .post(
          _uri('/chat/steer'),
          headers: _headers,
          body: jsonEncode({'instruction': instruction.trim()}),
        )
        .timeout(const Duration(seconds: 6));
    return _decodeJson(resp);
  }

  Future<Map<String, dynamic>> getWidgetSettings() async {
    final resp = await _http
        .get(_uri('/widget/settings'), headers: _headers)
        .timeout(const Duration(seconds: 8));
    return _decodeJson(resp);
  }

  Future<Map<String, dynamic>> updateWidgetSettings(Map<String, dynamic> updates) async {
    final resp = await _http
        .post(
          _uri('/widget/settings'),
          headers: _headers,
          body: jsonEncode(updates),
        )
        .timeout(const Duration(seconds: 10));
    return _decodeJson(resp);
  }

  Future<Map<String, dynamic>> showDesktopWidget() async {
    final resp = await _http
        .post(_uri('/widget/show'), headers: _headers)
        .timeout(const Duration(seconds: 10));
    return _decodeJson(resp);
  }

  WebSocketChannel connectWebSocket({String? ticket}) {
    final httpUri = _uri('/ws/chat');
    final wsScheme = httpUri.scheme == 'https' ? 'wss' : 'ws';
    final wsUri = httpUri.replace(
      scheme: wsScheme,
      queryParameters: {
        if (ticket != null && ticket.isNotEmpty)
          'ticket': ticket
        else if (_cleanToken.isNotEmpty)
          'token': _cleanToken,
      },
    );
    return WebSocketChannel.connect(wsUri);
  }

  Map<String, dynamic> _decodeJson(http.Response resp) {
    dynamic decoded;
    try {
      decoded = jsonDecode(resp.body);
    } catch (_) {
      if (resp.statusCode >= 400) {
        throw BradyApiException(resp.statusCode, 'Request failed (${resp.statusCode})');
      }
      throw Exception('Invalid JSON response from server.');
    }
    if (decoded is! Map<String, dynamic>) {
      throw BradyApiException(resp.statusCode, 'Unexpected server response format (${resp.statusCode}).');
    }
    if (resp.statusCode >= 400) {
      throw BradyApiException(
        resp.statusCode,
        (decoded['detail'] ?? 'Request failed (${resp.statusCode})').toString(),
      );
    }
    return decoded;
  }
}
