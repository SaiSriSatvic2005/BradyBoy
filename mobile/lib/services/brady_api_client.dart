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

  Future<BradyTurnResponse> resolveToolApproval(bool approved) async {
    final resp = await _http
        .post(
          _uri('/approvals/tool'),
          headers: _headers,
          body: jsonEncode({'approved': approved}),
        )
        .timeout(const Duration(seconds: 90));
    return BradyTurnResponse.fromJson(_decodeJson(resp));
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

  Future<Map<String, dynamic>> saveSetupConfig({required String geminiApiKey}) async {
    final resp = await _http
        .post(
          _uri('/setup/config'),
          headers: _headers,
          body: jsonEncode({'gemini_api_key': geminiApiKey.trim()}),
        )
        .timeout(const Duration(seconds: 10));
    return _decodeJson(resp);
  }

  Future<Map<String, dynamic>> updateVoiceSettings({
    bool? speakReplies,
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

  Future<List<dynamic>> listMemories() async {
    final resp = await _http.get(_uri('/memories'), headers: _headers).timeout(const Duration(seconds: 15));
    return (_decodeJson(resp)['memories'] as List<dynamic>?) ?? const [];
  }

  Future<void> deleteMemory(int memoryId) async {
    final resp = await _http.delete(_uri('/memories/$memoryId'), headers: _headers).timeout(const Duration(seconds: 15));
    _decodeJson(resp);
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

  Future<void> cancelReminder(int reminderId) async {
    final resp = await _http.post(_uri('/reminders/$reminderId/cancel'), headers: _headers).timeout(const Duration(seconds: 15));
    _decodeJson(resp);
  }

  Future<List<dynamic>> listAuditLogs() async {
    final resp = await _http.get(_uri('/audit?limit=30'), headers: _headers).timeout(const Duration(seconds: 15));
    return (_decodeJson(resp)['audit_logs'] as List<dynamic>?) ?? const [];
  }

  WebSocketChannel connectWebSocket() {
    final httpUri = _uri('/ws/chat');
    final wsScheme = httpUri.scheme == 'https' ? 'wss' : 'ws';
    final wsUri = httpUri.replace(
      scheme: wsScheme,
      queryParameters: {
        if (_cleanToken.isNotEmpty) 'token': _cleanToken,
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
