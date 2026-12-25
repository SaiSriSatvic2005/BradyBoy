import 'dart:async';
import 'dart:convert';
import 'dart:io';
import 'dart:math' as math;
import 'package:file_picker/file_picker.dart';
import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:web_socket_channel/web_socket_channel.dart';
import '../services/brady_api_client.dart';
import '../services/brady_host_launcher.dart';
import '../services/brady_notification_service.dart';
import '../theme/brady_theme.dart';
import '../widgets/pairing_qr_dialog.dart';

class _PendingAttachment {
  final String name;
  final Uint8List bytes;
  final int sizeBytes;

  const _PendingAttachment({
    required this.name,
    required this.bytes,
    required this.sizeBytes,
  });

  String get formattedSize {
    if (sizeBytes < 1024) return '$sizeBytes B';
    if (sizeBytes < 1024 * 1024) return '${(sizeBytes / 1024).toStringAsFixed(1)} KB';
    return '${(sizeBytes / (1024 * 1024)).toStringAsFixed(1)} MB';
  }
}

/// Crisp 3 vertical lines icon (|||) for Background Tasks.
class _VerticalBarsIcon extends StatelessWidget {
  final Color color;
  final double height;

  const _VerticalBarsIcon({required this.color, this.height = 15});

  @override
  Widget build(BuildContext context) {
    Widget bar() => Container(
          width: 2.0,
          height: height,
          decoration: BoxDecoration(
            color: color,
            borderRadius: BorderRadius.circular(2),
          ),
        );
    return SizedBox(
      width: 18,
      height: height,
      child: Row(
        mainAxisAlignment: MainAxisAlignment.center,
        crossAxisAlignment: CrossAxisAlignment.center,
        children: [
          bar(),
          const SizedBox(width: 3.5),
          bar(),
          const SizedBox(width: 3.5),
          bar(),
        ],
      ),
    );
  }
}

class ChatMessage {
  final String sender;
  final String text;
  final bool isError;
  final List<dynamic> toolEvents;
  final int? latencyMs;
  final String? route;
  final String? turnId;
  final bool streaming;
  final String? retryPrompt;

  const ChatMessage({
    required this.sender,
    required this.text,
    this.isError = false,
    this.toolEvents = const [],
    this.latencyMs,
    this.route,
    this.turnId,
    this.streaming = false,
    this.retryPrompt,
  });
}

/// Animated royal glass waveform visualizer reflecting live mic / sending state.
class _AudioWaveformBar extends StatefulWidget {
  final bool active;
  final bool busy;

  const _AudioWaveformBar({required this.active, required this.busy});

  @override
  State<_AudioWaveformBar> createState() => _AudioWaveformBarState();
}

class _AudioWaveformBarState extends State<_AudioWaveformBar>
    with SingleTickerProviderStateMixin {
  late final AnimationController _ctrl;

  @override
  void initState() {
    super.initState();
    _ctrl = AnimationController(vsync: this, duration: const Duration(milliseconds: 1400));
    if (widget.active || widget.busy) {
      _ctrl.repeat();
    }
  }

  @override
  void didUpdateWidget(covariant _AudioWaveformBar oldWidget) {
    super.didUpdateWidget(oldWidget);
    if (widget.active || widget.busy) {
      if (!_ctrl.isAnimating) _ctrl.repeat();
    } else {
      if (_ctrl.isAnimating) _ctrl.stop();
    }
  }

  @override
  void dispose() {
    _ctrl.dispose();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    final g = BradyTheme.glassOf(context);
    const barCount = 26;
    return AnimatedBuilder(
      animation: _ctrl,
      builder: (context, _) {
        final phase = _ctrl.value * 2 * math.pi;
        return SizedBox(
          height: 24,
          width: 72,
          child: Row(
            mainAxisAlignment: MainAxisAlignment.spaceBetween,
            crossAxisAlignment: CrossAxisAlignment.center,
            children: List.generate(barCount, (i) {
              final norm = (i - (barCount - 1) / 2).abs() / ((barCount - 1) / 2);
              final envelope = math.pow(1.0 - norm * 0.85, 1.35).toDouble();
              final wave = (widget.active || widget.busy)
                  ? (0.35 + 0.65 * (0.5 + 0.5 * math.sin(phase * 2.0 + i * 0.55)))
                  : (0.20 + 0.14 * math.sin(i * 0.8));
              final h = (3.5 + 20.0 * envelope * wave).clamp(3.0, 24.0);
              final col = widget.active
                  ? Color.lerp(g.statusOnline, g.textPrimary, norm * 0.45)!
                  : widget.busy
                      ? g.textPrimary.withValues(alpha: 0.78 - norm * 0.35)
                      : g.textMuted.withValues(alpha: 0.46 - norm * 0.20);
              return Container(
                width: 2.5,
                height: h,
                decoration: BoxDecoration(
                  color: col,
                  borderRadius: BorderRadius.circular(3),
                  boxShadow: widget.active && i % 2 == 0
                      ? [BoxShadow(color: g.statusOnline.withValues(alpha: 0.35), blurRadius: 4)]
                      : null,
                ),
              );
            }),
          ),
        );
      },
    );
  }
}

class ChatScreen extends StatefulWidget {
  final BradyApiClient client;
  final int connectionVersion;
  final Map<String, dynamic>? pendingToolApproval;
  final ValueChanged<Map<String, dynamic>?> onPendingToolChanged;
  final ValueChanged<bool>? onConnectionStatusChanged;
  final ValueChanged<bool>? onLiveMicChanged;
  final ValueChanged<int>? onUnreadRemindersChanged;

  const ChatScreen({
    super.key,
    required this.client,
    this.connectionVersion = 0,
    this.pendingToolApproval,
    required this.onPendingToolChanged,
    this.onConnectionStatusChanged,
    this.onLiveMicChanged,
    this.onUnreadRemindersChanged,
  });

  @override
  State<ChatScreen> createState() => _ChatScreenState();
}

class _ChatScreenState extends State<ChatScreen> {
  final TextEditingController _controller = TextEditingController();
  final ScrollController _scrollController = ScrollController();
  final List<ChatMessage> _messages = [];
  final Set<String> _seenTurnIds = {};
  final Set<int> _expandedDetailsIndices = {};
  final Set<int> _undoneIds = {};
  bool _historyLoaded = false;
  int _sendSeq = 0;
  bool _sending = false;
  bool _interrupting = false;
  bool _liveMicActive = false;
  bool _speakReplies = true;
  bool _wakeWordEnabled = true;
  bool _micBusy = false;
  bool _wsConnected = false;
  bool _disposed = false;
  String? _banner;
  String? _lastBriefing;
  String _voiceStatus = 'Mic Idle';
  _PendingAttachment? _pendingAttachment;
  WebSocketChannel? _ws;
  StreamSubscription? _wsSub;
  Timer? _wsReconnectTimer;

  @override
  void initState() {
    super.initState();
    _bootstrap();
  }

  @override
  void didUpdateWidget(covariant ChatScreen oldWidget) {
    super.didUpdateWidget(oldWidget);
    if (widget.connectionVersion != oldWidget.connectionVersion) {
      _wsReconnectTimer?.cancel();
      _wsSub?.cancel();
      _ws?.sink.close();
      _wsConnected = false;
      _bootstrap();
    }
  }

  void _bootstrap() {
    _loadHistory();
    _loadBriefing();
    _loadVoiceStatus();
    _syncPendingApproval();
    _connectEvents();
  }

  Future<void> _loadHistory() async {
    if (_historyLoaded || _messages.isNotEmpty) return;
    try {
      final rows = await widget.client.getChatHistory(limit: 12);
      if (!mounted || rows.isEmpty || _messages.isNotEmpty) return;
      final restored = <ChatMessage>[];
      for (final raw in rows) {
        if (raw is! Map<String, dynamic>) continue;
        final role = (raw['role'] ?? '').toString();
        final content = (raw['content'] ?? '').toString().trim();
        if (content.isEmpty) continue;
        restored.add(ChatMessage(
          sender: role == 'user' ? 'You' : 'Brady',
          text: content,
        ));
      }
      if (restored.isNotEmpty) {
        _historyLoaded = true;
        setState(() => _messages.insertAll(0, restored));
        _scrollToBottom();
      }
    } catch (_) {}
  }

  Uint8List? _decodePreviewImage(Object? raw) {
    final s = (raw ?? '').toString();
    final idx = s.indexOf('base64,');
    if (idx == -1) return null;
    try {
      return base64Decode(s.substring(idx + 7));
    } catch (_) {
      return null;
    }
  }

  String _friendlyEventLabel(Map<String, dynamic> ev) {
    final disp = ev['display'];
    if (disp is Map<String, dynamic>) {
      final lbl = (disp['label'] ?? '').toString().trim();
      if (lbl.isNotEmpty) return lbl;
    }
    return (ev['tool'] ?? 'step').toString().replaceAll('_', ' ');
  }

  int? _eventUndoId(Map<String, dynamic> ev) {
    final disp = ev['display'];
    if (disp is Map<String, dynamic> && disp['undo_id'] is int) {
      return disp['undo_id'] as int;
    }
    return null;
  }

  Future<void> _triggerInlineUndo(int undoId) async {
    setState(() => _sending = true);
    try {
      await widget.client.undoFileAction(undoId);
      if (!mounted) return;
      setState(() {
        _undoneIds.add(undoId);
        _voiceStatus = 'Change undone.';
        _messages.add(const ChatMessage(sender: 'Brady', text: 'Undone — your files are back where they started.'));
      });
      _scrollToBottom();
    } catch (e) {
      if (!mounted) return;
      setState(() {
        _messages.add(ChatMessage(
          sender: 'Undo Error',
          text: e.toString().replaceFirst('Exception: ', ''),
          isError: true,
        ));
      });
    } finally {
      if (mounted) setState(() => _sending = false);
    }
  }

  Future<void> _syncPendingApproval() async {
    try {
      final pending = await widget.client.getPendingApproval();
      if (!mounted) return;
      widget.onPendingToolChanged(pending);
    } catch (_) {}
  }

  void _scrollToBottom() {
    WidgetsBinding.instance.addPostFrameCallback((_) {
      if (_scrollController.hasClients) {
        _scrollController.animateTo(
          _scrollController.position.maxScrollExtent,
          duration: const Duration(milliseconds: 240),
          curve: Curves.easeOutCubic,
        );
      }
    });
  }

  Future<void> _loadBriefing() async {
    try {
      final briefing = await widget.client.getBriefing();
      widget.onConnectionStatusChanged?.call(true);
      final clean = briefing.trim();
      if (!mounted || clean.isEmpty || clean == _lastBriefing) return;
      _lastBriefing = clean;
      setState(() {
        _messages.add(ChatMessage(sender: 'Brady', text: clean));
      });
      _scrollToBottom();
    } catch (_) {
      widget.onConnectionStatusChanged?.call(false);
    }
  }

  bool _isOfflineError(Object e) {
    final lower = e.toString().toLowerCase();
    return lower.contains('refused') ||
        lower.contains('errno = 1225') ||
        lower.contains('errno = 111') ||
        lower.contains('timed out') ||
        lower.contains('timeoutexception') ||
        lower.contains('socket');
  }

  String get _offlineStatusLabel => Platform.isAndroid
      ? 'Offline — open Settings to set PC IP'
      : 'Core Offline — relaunch Brady or wait for auto-restart';

  void _setLiveMic(bool value) {
    _liveMicActive = value;
    widget.onLiveMicChanged?.call(value);
  }

  Future<void> _loadVoiceStatus() async {
    try {
      final st = await widget.client.getVoiceStatus();
      widget.onConnectionStatusChanged?.call(true);
      if (!mounted) return;
      setState(() {
        _setLiveMic((st['live_running'] as bool?) ?? false);
        _speakReplies = (st['speak_replies'] as bool?) ?? true;
        _wakeWordEnabled = (st['wake_word_enabled'] as bool?) ?? true;
        _voiceStatus = (st['last_status'] ?? (_liveMicActive ? 'Listening...' : 'Mic Idle')).toString();
      });
    } catch (e) {
      if (_isOfflineError(e)) {
        widget.onConnectionStatusChanged?.call(false);
        if (mounted) {
          setState(() {
            _setLiveMic(false);
            _voiceStatus = _offlineStatusLabel;
          });
        }
      }
    }
  }

  void _recordVoiceTurn({
    String? turnId,
    required String heard,
    required String reply,
    required List<dynamic> events,
    Map<String, dynamic>? approval,
    int? latencyMs,
    String? route,
  }) {
    if (turnId != null && turnId.isNotEmpty) {
      if (_seenTurnIds.contains(turnId)) return;
      if (_seenTurnIds.length > 100) {
        _seenTurnIds.clear();
      }
      _seenTurnIds.add(turnId);
    }
    widget.onPendingToolChanged(approval);
    setState(() {
      if (heard.isNotEmpty) {
        _messages.add(ChatMessage(sender: 'You (Voice)', text: heard));
      }
      if (reply.isNotEmpty) {
        _messages.add(ChatMessage(
          sender: 'Brady',
          text: reply,
          toolEvents: events,
          latencyMs: latencyMs,
          route: route,
        ));
      }
    });
    _scrollToBottom();
  }

  void _scheduleWsReconnect() {
    if (_disposed || !mounted) return;
    _wsReconnectTimer?.cancel();
    _wsReconnectTimer = Timer(const Duration(seconds: 3), () {
      if (!_disposed && mounted && !_wsConnected) {
        _connectEvents();
      }
    });
  }

  Future<void> _handleWsDisconnect() async {
    _wsConnected = false;
    widget.onConnectionStatusChanged?.call(false);
    try {
      await widget.client.checkHealth();
      if (!_disposed && mounted) {
        widget.onConnectionStatusChanged?.call(true);
      }
    } catch (_) {
      if (!_disposed && mounted) {
        setState(() {
          _setLiveMic(false);
          _voiceStatus = _offlineStatusLabel;
        });
      }
    }
    _scheduleWsReconnect();
  }

  Future<void> _connectEvents() async {
    if (_disposed || !mounted) return;
    _wsReconnectTimer?.cancel();
    _wsSub?.cancel();
    try {
      final ticket = await widget.client.issueWsTicket();
      if (_disposed || !mounted) return;
      _ws = widget.client.connectWebSocket(ticket: ticket);
      _wsConnected = true;
      _wsSub = _ws!.stream.listen(
        (raw) {
          try {
            final event = jsonDecode(raw.toString()) as Map<String, dynamic>;
            final type = event['type'];
            if (!mounted) return;
            _wsConnected = true;
            widget.onConnectionStatusChanged?.call(true);
            if (_voiceStatus.startsWith('Core Offline') ||
                _voiceStatus == 'Starting Brady Core...' ||
                _voiceStatus.startsWith('Offline —')) {
              setState(() {
                _voiceStatus = _liveMicActive ? 'Listening...' : 'Mic Idle';
              });
            }
            if (type == 'job_completed') {
              final job = event['job'] as Map<String, dynamic>?;
              final jobId = job?['id'] ?? event['job_id'];
              final resultText = (job?['result_text'] ?? event['result'] ?? 'Done.').toString();
              setState(() {
                _banner = 'Background Job #$jobId completed';
                _messages.add(ChatMessage(sender: 'Brady (Job #$jobId)', text: resultText));
              });
              _scrollToBottom();
            } else if (type == 'job_failed') {
              final job = event['job'] as Map<String, dynamic>?;
              final jobId = job?['id'] ?? event['job_id'];
              final errText = (job?['error_text'] ?? event['error'] ?? 'Job failed.').toString();
              setState(() {
                _banner = 'Background Job #$jobId failed';
                _messages.add(ChatMessage(sender: 'Brady (Job #$jobId)', text: errText, isError: true));
              });
              _scrollToBottom();
            } else if (type == 'reminder_due') {
              final rem = event['reminder'] as Map<String, dynamic>?;
              final title = (event['title'] ?? 'Brady Reminder').toString();
              final body = (event['body'] ?? rem?['title'] ?? 'Task due').toString();
              final unread = (event['unread_count'] is int) ? event['unread_count'] as int : 1;
              final remId = (rem?['id'] is int) ? rem!['id'] as int : 9001;
              widget.onUnreadRemindersChanged?.call(unread);
              BradyNotificationService.showReminderNotification(
                id: remId,
                title: title,
                body: body,
                unreadCount: unread,
              );
              setState(() {
                _banner = 'Reminder due ($unread): $body';
              });
            } else if (type == 'reminder_sync') {
              final unread = (event['unread_count'] is int) ? event['unread_count'] as int : 0;
              widget.onUnreadRemindersChanged?.call(unread);
            } else if (type == 'approval_sync') {
              widget.onPendingToolChanged(event['pending_approval'] as Map<String, dynamic>?);
            } else if (type == 'step_start') {
              final lbl = (event['label'] ?? 'Working…').toString();
              setState(() => _voiceStatus = lbl);
            } else if (type == 'step_done') {
              final lbl = (event['label'] ?? 'Step finished').toString();
              setState(() => _voiceStatus = lbl);
            } else if (type == 'turn_delta') {
              final tid = (event['turn_id'] ?? '').toString();
              final delta = (event['delta'] ?? '').toString();
              if (tid.isNotEmpty && delta.isNotEmpty) {
                setState(() {
                  final idx = _messages.lastIndexWhere((m) => m.turnId == tid);
                  if (idx >= 0) {
                    final prev = _messages[idx];
                    _messages[idx] = ChatMessage(
                      sender: prev.sender,
                      text: prev.text + delta,
                      turnId: tid,
                      streaming: true,
                    );
                  } else {
                    _messages.add(ChatMessage(
                      sender: 'Brady',
                      text: delta,
                      turnId: tid,
                      streaming: true,
                    ));
                  }
                });
                _scrollToBottom();
              }
            } else if (type == 'turn') {
              final tid = event['turn_id']?.toString();
              final reply = (event['reply'] ?? '').toString().trim();
              final evs = (event['tool_events'] as List<dynamic>?) ?? const [];
              final approval = event['approval_request'] as Map<String, dynamic>?;
              widget.onPendingToolChanged(approval);
              setState(() {
                _sending = false;
                final idx = (tid != null && tid.isNotEmpty)
                    ? _messages.lastIndexWhere((m) => m.turnId == tid)
                    : -1;
                final nextMsg = ChatMessage(
                  sender: 'Brady',
                  text: reply,
                  toolEvents: evs,
                  latencyMs: event['latency_ms'] is int ? event['latency_ms'] as int : null,
                  route: event['route']?.toString(),
                  turnId: tid,
                  streaming: false,
                );
                if (idx >= 0) {
                  _messages[idx] = nextMsg;
                } else if (reply.isNotEmpty) {
                  _messages.add(nextMsg);
                }
              });
              _scrollToBottom();
            } else if (type == 'turn_interrupted') {
              widget.onPendingToolChanged(null);
              setState(() {
                _sending = false;
                _interrupting = false;
                _voiceStatus = (event['message'] ?? 'Stopped by user.').toString();
              });
            } else if (type == 'voice_status') {
              if (event['clear_approval'] == true) {
                widget.onPendingToolChanged(null);
              }
              setState(() {
                _voiceStatus = (event['message'] ?? _voiceStatus).toString();
                if (event['live_running'] is bool) {
                  _setLiveMic(event['live_running'] as bool);
                }
                if (event['speak_replies'] is bool) {
                  _speakReplies = event['speak_replies'] as bool;
                }
                if (event['wake_word_enabled'] is bool) {
                  _wakeWordEnabled = event['wake_word_enabled'] as bool;
                }
              });
            } else if (type == 'voice_turn') {
              _recordVoiceTurn(
                turnId: event['turn_id']?.toString(),
                heard: (event['heard'] ?? '').toString().trim(),
                reply: (event['reply'] ?? '').toString().trim(),
                events: (event['tool_events'] as List<dynamic>?) ?? const [],
                approval: event['approval_request'] as Map<String, dynamic>?,
                latencyMs: event['latency_ms'] is int ? event['latency_ms'] as int : null,
                route: event['route']?.toString(),
              );
            }
          } catch (_) {}
        },
        onError: (_) => _handleWsDisconnect(),
        onDone: () => _handleWsDisconnect(),
      );
    } catch (_) {
      _handleWsDisconnect();
    }
  }

  @override
  void dispose() {
    _disposed = true;
    _wsReconnectTimer?.cancel();
    _wsSub?.cancel();
    _ws?.sink.close();
    _controller.dispose();
    _scrollController.dispose();
    super.dispose();
  }

  Future<void> _toggleLiveMic() async {
    setState(() => _micBusy = true);
    try {
      final res = _liveMicActive
          ? await widget.client.stopLiveVoice()
          : await widget.client.startLiveVoice();
      if (!mounted) return;
      widget.onConnectionStatusChanged?.call(true);
      setState(() {
        _setLiveMic((res['live_running'] as bool?) ?? !_liveMicActive);
        _voiceStatus = _liveMicActive ? 'Listening (Always-On)...' : 'Mic Idle';
      });
    } catch (e) {
      if (!mounted) return;
      final errStr = e.toString().replaceFirst('Exception: ', '');
      final offline = _isOfflineError(e);
      if (offline) widget.onConnectionStatusChanged?.call(false);
      setState(() {
        if (offline) _setLiveMic(false);
        _voiceStatus = offline ? _offlineStatusLabel : 'Mic Error';
        _messages.add(ChatMessage(
          sender: offline ? 'Connection Error' : 'Voice Error',
          text: errStr,
          isError: true,
        ));
      });
    } finally {
      if (mounted) setState(() => _micBusy = false);
    }
  }

  Future<void> _triggerSingleMic() async {
    if (_micBusy || _sending) return;
    setState(() {
      _micBusy = true;
      _voiceStatus = 'Listening for 1 command...';
    });
    try {
      final turn = await widget.client.triggerMicTurn(speak: _speakReplies);
      if (!mounted) return;
      final heard = (turn.heard ?? '').trim();
      final reply = turn.reply.trim();
      if (heard.isNotEmpty || reply.isNotEmpty || turn.toolEvents.isNotEmpty || turn.approvalRequest != null) {
        _recordVoiceTurn(
          turnId: turn.turnId,
          heard: heard,
          reply: reply,
          events: turn.toolEvents,
          approval: turn.approvalRequest,
          latencyMs: turn.latencyMs,
          route: turn.route,
        );
      }
      setState(() => _voiceStatus = (reply.isEmpty && heard.isEmpty) ? 'No speech detected' : 'Mic Idle');
    } catch (e) {
      if (!mounted) return;
      final errStr = e.toString().replaceFirst('Exception: ', '');
      final offline = _isOfflineError(e);
      if (offline) widget.onConnectionStatusChanged?.call(false);
      setState(() {
        if (offline) _setLiveMic(false);
        _voiceStatus = offline ? _offlineStatusLabel : 'Mic Error';
        _messages.add(ChatMessage(
          sender: offline ? 'Connection Error' : 'Mic Error',
          text: errStr,
          isError: true,
        ));
      });
    } finally {
      if (mounted) setState(() => _micBusy = false);
    }
  }

  Future<void> _toggleSpeakReplies() async {
    final nextVal = !_speakReplies;
    setState(() => _speakReplies = nextVal);
    try {
      await widget.client.updateVoiceSettings(speakReplies: nextVal);
    } catch (_) {}
  }

  Future<void> _toggleWakeWord() async {
    final nextVal = !_wakeWordEnabled;
    setState(() => _wakeWordEnabled = nextVal);
    try {
      final res = await widget.client.updateVoiceSettings(wakeWordEnabled: nextVal);
      if (!mounted) return;
      setState(() {
        _wakeWordEnabled = (res['wake_word_enabled'] as bool?) ?? nextVal;
        _voiceStatus = _wakeWordEnabled
            ? 'Wake gate ON — say "Brady" to command'
            : 'All-speech listening active';
      });
    } catch (_) {
      if (mounted) setState(() => _wakeWordEnabled = !nextVal);
    }
  }

  Future<void> _runWebDigestQuickAction() async {
    if (_sending) return;
    setState(() {
      _sending = true;
      _messages.add(const ChatMessage(sender: 'You', text: 'Analyze my open website and summarize it into a Word doc.'));
    });
    _scrollToBottom();
    try {
      final res = await widget.client.summarizeBrowserToDocx(openAfter: true);
      if (!mounted) return;
      setState(() {
        _messages.add(ChatMessage(
          sender: 'Brady',
          text: 'Created Word digest: ${res['title']}\nSaved to: ${res['path']}\n\n${res['executive_summary']}',
          toolEvents: const [
            {'tool': 'summarize_browser_to_docx'},
          ],
        ));
      });
      _scrollToBottom();
    } catch (e) {
      if (!mounted) return;
      setState(() {
        _messages.add(ChatMessage(
          sender: 'Digest Error',
          text: e.toString().replaceFirst('Exception: ', ''),
          isError: true,
        ));
      });
      _scrollToBottom();
    } finally {
      if (mounted) setState(() => _sending = false);
    }
  }

  Future<void> _interruptActiveWork({String? reason}) async {
    if (_interrupting) return;
    setState(() {
      _interrupting = true;
      _voiceStatus = 'Stopping current action...';
    });
    try {
      await widget.client.interruptChat(reason: reason);
      if (!mounted) return;
      widget.onPendingToolChanged(null);
      setState(() {
        _voiceStatus = 'Stopped. Ready for your next command.';
      });
    } catch (e) {
      if (!mounted) return;
      setState(() => _voiceStatus = e.toString().replaceFirst('Exception: ', ''));
    } finally {
      if (mounted) setState(() => _interrupting = false);
    }
  }

  Future<void> _showPairingPayloadDialog() async {
    final err = await showPairingQrDialog(context, widget.client);
    if (mounted && err != null && err.isNotEmpty) {
      setState(() => _voiceStatus = err);
    }
  }

  static const int _maxUploadBytes = 20 * 1024 * 1024;

  String _cleanPathInput(String raw) {
    var s = raw.trim();
    if (s.length >= 2 &&
        ((s.startsWith('"') && s.endsWith('"')) || (s.startsWith("'") && s.endsWith("'")))) {
      s = s.substring(1, s.length - 1).trim();
    }
    return s;
  }

  Future<void> _stageAttachmentFromPicker() async {
    try {
      final picked = await FilePicker.pickFile(dialogTitle: 'Attach file for Brady');
      if (picked == null) return;
      final knownSize = picked.lengthSync() ?? await picked.length();
      if (knownSize != null && knownSize > _maxUploadBytes) {
        if (!mounted) return;
        setState(() {
          _messages.add(ChatMessage(
            sender: 'Upload Error',
            text:
                '"${picked.name}" is ${(knownSize / (1024 * 1024)).toStringAsFixed(1)} MB — max upload size is 20 MB.',
            isError: true,
          ));
        });
        _scrollToBottom();
        return;
      }
      final bytes = await picked.readAsBytes();
      if (bytes.length > _maxUploadBytes) {
        if (!mounted) return;
        setState(() {
          _messages.add(ChatMessage(
            sender: 'Upload Error',
            text:
                '"${picked.name}" is ${(bytes.length / (1024 * 1024)).toStringAsFixed(1)} MB — max upload size is 20 MB.',
            isError: true,
          ));
        });
        _scrollToBottom();
        return;
      }
      if (!mounted) return;
      setState(() {
        _pendingAttachment = _PendingAttachment(
          name: picked.name,
          bytes: bytes,
          sizeBytes: bytes.length,
        );
        _voiceStatus = 'Attached ${picked.name} — type your prompt and press Send.';
      });
    } catch (e) {
      if (!mounted) return;
      await _showPastePathFallbackDialog(errorHint: e.toString().replaceFirst('Exception: ', ''));
    }
  }

  Future<void> _showPastePathFallbackDialog({String? errorHint}) async {
    final pathCtrl = TextEditingController();
    final ok = await showDialog<bool>(
      context: context,
      builder: (ctx) => AlertDialog(
        title: const Text('Attach File by Path'),
        content: Column(
          mainAxisSize: MainAxisSize.min,
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            if (errorHint != null && errorHint.isNotEmpty) ...[
              Text('Picker unavailable: $errorHint', style: Theme.of(ctx).textTheme.bodySmall),
              const SizedBox(height: 8),
            ],
            TextField(
              controller: pathCtrl,
              autofocus: true,
              decoration: const InputDecoration(
                labelText: 'File path (quotes auto-removed)',
                hintText: 'D:\\path\\to\\file.pdf',
                border: OutlineInputBorder(),
              ),
            ),
          ],
        ),
        actions: [
          TextButton(onPressed: () => Navigator.pop(ctx, false), child: const Text('Cancel')),
          FilledButton(onPressed: () => Navigator.pop(ctx, true), child: const Text('Attach')),
        ],
      ),
    );
    final cleanPath = _cleanPathInput(pathCtrl.text);
    pathCtrl.dispose();
    if (ok != true || cleanPath.isEmpty) return;

    try {
      final f = File(cleanPath);
      if (!await f.exists()) {
        throw Exception('File not found: $cleanPath');
      }
      final sz = await f.length();
      if (sz > _maxUploadBytes) {
        throw Exception(
          'File is ${(sz / (1024 * 1024)).toStringAsFixed(1)} MB — max upload size is 20 MB.',
        );
      }
      final bytes = await f.readAsBytes();
      final fname = f.uri.pathSegments.isNotEmpty ? f.uri.pathSegments.last : 'upload.bin';
      if (!mounted) return;
      setState(() {
        _pendingAttachment = _PendingAttachment(name: fname, bytes: bytes, sizeBytes: bytes.length);
        _voiceStatus = 'Attached $fname — type your prompt and press Send.';
      });
    } catch (e) {
      if (!mounted) return;
      setState(() {
        _messages.add(ChatMessage(
          sender: 'Upload Error',
          text: e.toString().replaceFirst('Exception: ', ''),
          isError: true,
        ));
      });
      _scrollToBottom();
    }
  }

  Future<void> _onBackgroundTasksPressed() async {
    final draft = _controller.text.trim();
    if (draft.isNotEmpty && _pendingAttachment == null) {
      await _sendMessage(runInBackground: true);
      return;
    }
    await _showBackgroundTasksSheet();
  }

  Future<void> _showBackgroundTasksSheet() async {
    final promptCtrl = TextEditingController();
    List<dynamic> jobs = const [];
    bool loading = true;
    bool started = false;
    String? err;

    Future<void> loadJobs(StateSetter setModal) async {
      setModal(() {
        loading = true;
        err = null;
      });
      try {
        final rows = await widget.client.listJobs();
        setModal(() {
          jobs = rows;
          loading = false;
        });
      } catch (e) {
        setModal(() {
          err = e.toString().replaceFirst('Exception: ', '');
          loading = false;
        });
      }
    }

    await showModalBottomSheet<void>(
      context: context,
      isScrollControlled: true,
      builder: (ctx) => StatefulBuilder(
        builder: (ctx, setModal) {
          if (!started) {
            started = true;
            Future.microtask(() => loadJobs(setModal));
          }
          return SafeArea(
            child: Padding(
              padding: EdgeInsets.fromLTRB(
                16,
                14,
                16,
                14 + MediaQuery.of(ctx).viewInsets.bottom,
              ),
              child: ConstrainedBox(
                constraints: BoxConstraints(maxHeight: MediaQuery.of(ctx).size.height * 0.72),
                child: Column(
                  mainAxisSize: MainAxisSize.min,
                  crossAxisAlignment: CrossAxisAlignment.stretch,
                  children: [
                    Row(
                      children: [
                        _VerticalBarsIcon(color: Theme.of(ctx).colorScheme.primary, height: 15),
                        const SizedBox(width: 8),
                        const Expanded(
                          child: Text(
                            'Background Tasks',
                            style: TextStyle(fontSize: 16, fontWeight: FontWeight.w700),
                          ),
                        ),
                        IconButton(
                          tooltip: 'Refresh jobs',
                          icon: const Icon(Icons.refresh, size: 19),
                          onPressed: loading ? null : () => loadJobs(setModal),
                        ),
                        IconButton(
                          tooltip: 'Close',
                          icon: const Icon(Icons.close, size: 19),
                          onPressed: () => Navigator.pop(ctx),
                        ),
                      ],
                    ),
                    const SizedBox(height: 8),
                    Row(
                      children: [
                        Expanded(
                          child: TextField(
                            controller: promptCtrl,
                            decoration: const InputDecoration(
                              isDense: true,
                              hintText: 'Queue a task to run in background...',
                              border: OutlineInputBorder(),
                            ),
                            onSubmitted: (_) async {
                              final txt = promptCtrl.text.trim();
                              if (txt.isEmpty) return;
                              promptCtrl.clear();
                              try {
                                final job = await widget.client.createBackgroundJob(txt);
                                final jobId = job['job_id'] ?? job['id'];
                                if (mounted) {
                                  setState(() {
                                    _messages.add(ChatMessage(
                                      sender: 'Brady (Async)',
                                      text: 'Started background job #$jobId — you can keep chatting!',
                                    ));
                                  });
                                  _scrollToBottom();
                                }
                                await loadJobs(setModal);
                              } catch (e) {
                                setModal(() => err = e.toString().replaceFirst('Exception: ', ''));
                              }
                            },
                          ),
                        ),
                        const SizedBox(width: 8),
                        FilledButton(
                          onPressed: () async {
                            final txt = promptCtrl.text.trim();
                            if (txt.isEmpty) return;
                            promptCtrl.clear();
                            try {
                              final job = await widget.client.createBackgroundJob(txt);
                              final jobId = job['job_id'] ?? job['id'];
                              if (mounted) {
                                setState(() {
                                  _messages.add(ChatMessage(
                                    sender: 'Brady (Async)',
                                    text: 'Started background job #$jobId — you can keep chatting!',
                                  ));
                                });
                                _scrollToBottom();
                              }
                              await loadJobs(setModal);
                            } catch (e) {
                              setModal(() => err = e.toString().replaceFirst('Exception: ', ''));
                            }
                          },
                          child: const Text('Run'),
                        ),
                      ],
                    ),
                    if (err != null) ...[
                      const SizedBox(height: 8),
                      Text(err!, style: TextStyle(color: Theme.of(ctx).colorScheme.error, fontSize: 12)),
                    ],
                    const SizedBox(height: 10),
                    if (loading)
                      const Padding(
                        padding: EdgeInsets.symmetric(vertical: 20),
                        child: Center(child: CircularProgressIndicator()),
                      )
                    else if (jobs.isEmpty)
                      const Padding(
                        padding: EdgeInsets.symmetric(vertical: 20),
                        child: Text(
                          'No background tasks yet. Type a prompt above or in chat and press |||.',
                          textAlign: TextAlign.center,
                        ),
                      )
                    else
                      Flexible(
                        child: ListView.separated(
                          shrinkWrap: true,
                          itemCount: jobs.length,
                          separatorBuilder: (_, __) => const Divider(height: 1),
                          itemBuilder: (ctx, i) {
                            final j = jobs[i] as Map<String, dynamic>;
                            final status = (j['status'] ?? 'unknown').toString();
                            final sub = (j['result_text'] ?? j['error_text'] ?? '').toString().trim();
                            return ListTile(
                              dense: true,
                              contentPadding: EdgeInsets.zero,
                              title: Text('#${j['id']} · [$status] ${j['prompt'] ?? ''}'),
                              subtitle: sub.isEmpty
                                  ? null
                                  : Text(sub, maxLines: 3, overflow: TextOverflow.ellipsis),
                            );
                          },
                        ),
                      ),
                  ],
                ),
              ),
            ),
          );
        },
      ),
    );
    promptCtrl.dispose();
  }

  Future<void> _showDesktopPeekSheet() async {
    Uint8List? frame;
    String status = 'Loading privacy-filtered snapshot...';
    bool busy = true;
    bool started = false;
    final typeCtrl = TextEditingController();

    Future<void> refresh(StateSetter setModal) async {
      setModal(() {
        busy = true;
        status = 'Refreshing...';
      });
      try {
        final jpg = await widget.client.fetchDesktopPeek(maxWidth: 1024, quality: 70);
        setModal(() {
          frame = jpg;
          status = 'Tap anywhere on screen to click (private windows blacked out).';
          busy = false;
        });
      } catch (e) {
        setModal(() {
          status = e.toString().replaceFirst('Exception: ', '');
          busy = false;
        });
      }
    }

    await showModalBottomSheet<void>(
      context: context,
      isScrollControlled: true,
      builder: (ctx) => StatefulBuilder(
        builder: (ctx, setModal) {
          if (!started) {
            started = true;
            Future.microtask(() => refresh(setModal));
          }
          return SafeArea(
            child: Padding(
              padding: EdgeInsets.fromLTRB(
                14,
                14,
                14,
                14 + MediaQuery.of(ctx).viewInsets.bottom,
              ),
              child: Column(
                mainAxisSize: MainAxisSize.min,
                children: [
                  Row(
                    children: [
                      const Expanded(
                        child: Text('PC Peek & Trackpad', style: TextStyle(fontSize: 16, fontWeight: FontWeight.w700)),
                      ),
                      IconButton(
                        tooltip: 'Refresh screen',
                        icon: const Icon(Icons.refresh),
                        onPressed: busy ? null : () => refresh(setModal),
                      ),
                      IconButton(
                        tooltip: 'Close',
                        icon: const Icon(Icons.close),
                        onPressed: () => Navigator.pop(ctx),
                      ),
                    ],
                  ),
                  Text(status, style: Theme.of(ctx).textTheme.bodySmall),
                  const SizedBox(height: 8),
                  if (frame != null)
                    LayoutBuilder(
                      builder: (ctx, box) => GestureDetector(
                        onTapUp: (details) async {
                          final xNorm = (details.localPosition.dx / box.maxWidth).clamp(0.0, 1.0);
                          final yNorm = (details.localPosition.dy / (box.maxWidth * 9 / 16)).clamp(0.0, 1.0);
                          try {
                            await widget.client.sendTrackpadAction(
                              action: 'click',
                              xNorm: xNorm,
                              yNorm: yNorm,
                            );
                            await Future<void>.delayed(const Duration(milliseconds: 300));
                            await refresh(setModal);
                          } catch (e) {
                            setModal(() => status = e.toString().replaceFirst('Exception: ', ''));
                          }
                        },
                        child: ClipRRect(
                          borderRadius: BorderRadius.circular(12),
                          child: AspectRatio(
                            aspectRatio: 16 / 9,
                            child: Image.memory(frame!, fit: BoxFit.fill, gaplessPlayback: true),
                          ),
                        ),
                      ),
                    )
                  else
                    const SizedBox(
                      height: 180,
                      child: Center(child: CircularProgressIndicator()),
                    ),
                  const SizedBox(height: 8),
                  Row(
                    children: [
                      OutlinedButton.icon(
                        onPressed: () async {
                          await widget.client.sendTrackpadAction(action: 'scroll', dy: 4);
                          await refresh(setModal);
                        },
                        icon: const Icon(Icons.arrow_upward, size: 16),
                        label: const Text('Scroll Up'),
                      ),
                      const SizedBox(width: 8),
                      OutlinedButton.icon(
                        onPressed: () async {
                          await widget.client.sendTrackpadAction(action: 'scroll', dy: -4);
                          await refresh(setModal);
                        },
                        icon: const Icon(Icons.arrow_downward, size: 16),
                        label: const Text('Scroll Down'),
                      ),
                    ],
                  ),
                  const SizedBox(height: 8),
                  Row(
                    children: [
                      Expanded(
                        child: TextField(
                          controller: typeCtrl,
                          decoration: const InputDecoration(
                            isDense: true,
                            hintText: 'Type text onto PC (does not press Enter)...',
                            border: OutlineInputBorder(),
                          ),
                        ),
                      ),
                      const SizedBox(width: 6),
                      FilledButton(
                        onPressed: () async {
                          final txt = typeCtrl.text.trim();
                          if (txt.isEmpty) return;
                          try {
                            await widget.client.sendTrackpadAction(action: 'type', text: txt, pressEnter: false);
                            typeCtrl.clear();
                            setModal(() => status = 'Typed onto PC.');
                          } catch (e) {
                            setModal(() => status = e.toString().replaceFirst('Exception: ', ''));
                          }
                        },
                        child: const Text('Type'),
                      ),
                    ],
                  ),
                ],
              ),
            ),
          );
        },
      ),
    );
    typeCtrl.dispose();
  }

  Future<void> _sendMessage({bool runInBackground = false}) async {
    final text = _controller.text.trim();
    final attachment = _pendingAttachment;
    if (text.isEmpty && attachment == null) return;
    final wasWorking = _sending;
    final mySeq = ++_sendSeq;
    _controller.clear();
    setState(() {
      _sending = true;
      _pendingAttachment = null;
      _messages.add(ChatMessage(
        sender: 'You',
        text: attachment != null
            ? '[${attachment.name}] ${text.isEmpty ? 'Analyze this attached file.' : text}'
            : text,
      ));
    });
    _scrollToBottom();

    try {
      if (attachment != null && !runInBackground) {
        if (attachment.name.toLowerCase().endsWith('.wav') && text.isEmpty) {
          final turn = await widget.client.sendVoiceWav(attachment.bytes);
          if (!mounted || mySeq != _sendSeq) return;
          _recordVoiceTurn(
            turnId: turn.turnId,
            heard: (turn.heard ?? attachment.name).trim(),
            reply: turn.reply,
            events: turn.toolEvents,
            approval: turn.approvalRequest,
            latencyMs: turn.latencyMs,
            route: turn.route,
          );
        } else {
          final turn = await widget.client.sendMedia(
            attachment.bytes,
            attachment.name,
            text.isEmpty ? 'Analyze this attached file.' : text,
          );
          if (!mounted || mySeq != _sendSeq) return;
          widget.onPendingToolChanged(turn.approvalRequest);
          setState(() {
            _messages.add(ChatMessage(
              sender: 'Brady',
              text: turn.reply,
              toolEvents: turn.toolEvents,
              latencyMs: turn.latencyMs,
              route: turn.route,
            ));
          });
        }
        widget.onConnectionStatusChanged?.call(true);
        _scrollToBottom();
        return;
      }
      if (wasWorking && !runInBackground) {
        await widget.client.steerChat(text);
        if (!mounted) return;
        setState(() => _voiceStatus = 'Steered active task: $text');
        return;
      }
      if (runInBackground) {
        final job = await widget.client.createBackgroundJob(text);
        final jobId = job['job_id'] ?? job['id'];
        if (!mounted || mySeq != _sendSeq) return;
        setState(() {
          _messages.add(ChatMessage(
            sender: 'Brady (Async)',
            text: 'Started background job #$jobId — you can keep chatting!',
          ));
        });
      } else {
        final turn = await widget.client.sendChat(text);
        if (!mounted || mySeq != _sendSeq) return;
        widget.onPendingToolChanged(turn.approvalRequest);
        setState(() {
          _messages.add(ChatMessage(
            sender: 'Brady',
            text: turn.reply,
            toolEvents: turn.toolEvents,
            latencyMs: turn.latencyMs,
            route: turn.route,
          ));
        });
      }
      widget.onConnectionStatusChanged?.call(true);
      _scrollToBottom();
    } catch (e) {
      if (!mounted || mySeq != _sendSeq) return;
      final offline = _isOfflineError(e);
      if (offline) widget.onConnectionStatusChanged?.call(false);
      setState(() {
        if (attachment != null) {
          _pendingAttachment ??= attachment;
        }
        if (offline) {
          _setLiveMic(false);
          _voiceStatus = _offlineStatusLabel;
        }
        _messages.add(ChatMessage(
          sender: offline ? 'Connection Error' : (attachment != null ? 'Upload Error' : 'Error'),
          text: e.toString().replaceFirst('Exception: ', ''),
          isError: true,
          retryPrompt: attachment == null ? text : null,
        ));
      });
      _scrollToBottom();
    } finally {
      if (mounted && mySeq == _sendSeq) setState(() => _sending = false);
    }
  }

  Future<void> _handleInlineApproval(bool approved) async {
    final approvalId = widget.pendingToolApproval?['approval_id']?.toString();
    setState(() => _sending = true);
    try {
      final turn = await widget.client.resolveToolApproval(approved, approvalId: approvalId);
      if (!mounted) return;
      widget.onPendingToolChanged(turn.approvalRequest);
      setState(() {
        _messages.add(ChatMessage(
          sender: 'Brady',
          text: turn.reply,
          toolEvents: turn.toolEvents,
        ));
      });
      _scrollToBottom();
    } catch (e) {
      if (!mounted) return;
      final isStaleApproval =
          (e is BradyApiException && e.statusCode == 409) ||
          e.toString().contains('No pending tool approval');
      if (isStaleApproval) {
        widget.onPendingToolChanged(null);
        setState(() => _voiceStatus = 'Pending approval already cleared.');
      } else {
        setState(() => _messages.add(ChatMessage(sender: 'Error', text: e.toString(), isError: true)));
        _scrollToBottom();
      }
    } finally {
      if (mounted) setState(() => _sending = false);
    }
  }

  IconData _toolIcon(String name) {
    final n = name.toLowerCase();
    if (n.contains('paint') || n.contains('draw')) return Icons.brush_outlined;
    if (n.contains('docx') || n.contains('digest')) return Icons.description_outlined;
    if (n.contains('screen') || n.contains('image')) return Icons.visibility_outlined;
    if (n.contains('browser') || n.contains('url') || n.contains('web')) return Icons.public_outlined;
    if (n.contains('window')) return Icons.dashboard_outlined;
    if (n.contains('excel') || n.contains('sheet')) return Icons.table_chart_outlined;
    return Icons.search_rounded;
  }

  @override
  Widget build(BuildContext context) {
    final g = BradyTheme.glassOf(context);

    return Column(
      children: [
        // Top glassy voice control capsule bar
        Padding(
          padding: const EdgeInsets.fromLTRB(12, 8, 12, 4),
          child: GlassSurface(
            borderRadius: 18,
            elevated: false,
            fillColor: g.chromeSurface,
            padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 8),
            child: LayoutBuilder(
              builder: (context, constraints) {
                final isCompact = constraints.maxWidth < 560;
                final liveBtn = _GlassActionPill(
                  active: _liveMicActive,
                  highlightColor: _liveMicActive ? g.statusOnline : null,
                  icon: _liveMicActive ? Icons.stop_circle_outlined : Icons.hearing_outlined,
                  label: isCompact
                      ? (_liveMicActive ? 'Stop' : 'Live')
                      : (_liveMicActive ? 'Stop Live Mic' : 'Start Live Mic'),
                  compact: isCompact,
                  onTap: _micBusy ? null : _toggleLiveMic,
                );
                final oneTurnBtn = _GlassActionPill(
                  active: false,
                  icon: Icons.mic_none_outlined,
                  label: isCompact ? '1-Turn' : '1-Turn Mic',
                  compact: isCompact,
                  onTap: (_micBusy || _sending || _liveMicActive) ? null : _triggerSingleMic,
                );
                final wakeBtn = _GlassActionPill(
                  active: _wakeWordEnabled,
                  icon: _wakeWordEnabled ? Icons.record_voice_over_outlined : Icons.graphic_eq_outlined,
                  label: isCompact
                      ? (_wakeWordEnabled ? 'Wake' : 'All')
                      : (_wakeWordEnabled ? 'Wake: Brady' : 'All Speech'),
                  compact: isCompact,
                  onTap: _toggleWakeWord,
                );
                final muteBtn = IconButton(
                  tooltip: _speakReplies ? 'Voice replies ON (click to mute)' : 'Voice replies OFF',
                  visualDensity: VisualDensity.compact,
                  constraints: const BoxConstraints(minWidth: 32, minHeight: 32),
                  padding: EdgeInsets.zero,
                  icon: Icon(
                    _speakReplies ? Icons.volume_up_outlined : Icons.volume_off_outlined,
                    size: 18,
                    color: g.textPrimary,
                  ),
                  onPressed: _toggleSpeakReplies,
                );
                final peekBtn = IconButton(
                  tooltip: 'PC Peek & Trackpad',
                  visualDensity: VisualDensity.compact,
                  constraints: const BoxConstraints(minWidth: 32, minHeight: 32),
                  padding: EdgeInsets.zero,
                  icon: Icon(Icons.desktop_windows_outlined, size: 17.5, color: g.textPrimary),
                  onPressed: _showDesktopPeekSheet,
                );
                final pairBtn = IconButton(
                  tooltip: 'Pair Phone (QR Code)',
                  visualDensity: VisualDensity.compact,
                  constraints: const BoxConstraints(minWidth: 32, minHeight: 32),
                  padding: EdgeInsets.zero,
                  icon: Icon(Icons.qr_code_2_outlined, size: 17.5, color: g.textPrimary),
                  onPressed: _showPairingPayloadDialog,
                );
                final statusTxt = Text(
                  _voiceStatus,
                  maxLines: 1,
                  overflow: TextOverflow.ellipsis,
                  style: TextStyle(
                    fontFamily: BradyTheme.fontFamily,
                    fontSize: 11.5,
                    color: _liveMicActive ? g.statusOnline : g.textSecondary,
                  ),
                );
                final startCoreBtn = (Platform.isWindows && _voiceStatus.startsWith('Core Offline'))
                    ? Padding(
                        padding: const EdgeInsets.only(right: 6),
                        child: _GlassActionPill(
                          active: true,
                          highlightColor: g.statusOffline,
                          icon: Icons.play_arrow_rounded,
                          label: 'Start Core',
                          onTap: () async {
                            setState(() => _voiceStatus = 'Starting Brady Core...');
                            try {
                              bool alreadyUp = false;
                              try {
                                await widget.client.checkHealth();
                                alreadyUp = true;
                              } catch (_) {}
                              if (!alreadyUp) {
                                await BradyHostLauncher.launchDesktopHost();
                                await Future<void>.delayed(const Duration(seconds: 3));
                              }
                              if (mounted) _bootstrap();
                            } catch (e) {
                              if (mounted) {
                                setState(() => _voiceStatus = e.toString().replaceFirst('Exception: ', ''));
                              }
                            }
                          },
                        ),
                      )
                    : null;
                if (constraints.maxWidth >= 780) {
                  return Row(
                    children: [
                      liveBtn,
                      const SizedBox(width: 6),
                      oneTurnBtn,
                      const SizedBox(width: 6),
                      wakeBtn,
                      const SizedBox(width: 10),
                      _AudioWaveformBar(active: _liveMicActive, busy: _sending || _micBusy),
                      const SizedBox(width: 8),
                      Expanded(child: statusTxt),
                      if (startCoreBtn != null) startCoreBtn,
                      peekBtn,
                      pairBtn,
                      muteBtn,
                    ],
                  );
                }
                return Column(
                  crossAxisAlignment: CrossAxisAlignment.stretch,
                  children: [
                    Row(
                      children: [
                        Expanded(child: liveBtn),
                        const SizedBox(width: 6),
                        Expanded(child: oneTurnBtn),
                        const SizedBox(width: 6),
                        Expanded(child: wakeBtn),
                      ],
                    ),
                    const SizedBox(height: 5),
                    Row(
                      children: [
                        if (_liveMicActive || _sending) ...[
                          _AudioWaveformBar(active: _liveMicActive, busy: _sending || _micBusy),
                          const SizedBox(width: 6),
                        ],
                        Expanded(child: statusTxt),
                        if (startCoreBtn != null) startCoreBtn,
                        peekBtn,
                        pairBtn,
                        muteBtn,
                      ],
                    ),
                  ],
                );
              },
            ),
          ),
        ),
        if (_banner != null)
          Padding(
            padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 4),
            child: GlassSurface(
              borderRadius: 14,
              fillColor: g.cardElevated,
              padding: const EdgeInsets.symmetric(horizontal: 14, vertical: 8),
              child: Row(
                children: [
                  Icon(Icons.auto_awesome, size: 15, color: g.textPrimary),
                  const SizedBox(width: 8),
                  Expanded(child: Text(_banner!, style: Theme.of(context).textTheme.bodySmall)),
                  TextButton(
                    onPressed: () => setState(() => _banner = null),
                    child: const Text('Dismiss'),
                  ),
                ],
              ),
            ),
          ),
        // Main chat canvas
        Expanded(
          child: _messages.isEmpty
              ? Center(
                  child: SingleChildScrollView(
                    padding: const EdgeInsets.symmetric(vertical: 8),
                    child: Column(
                      mainAxisSize: MainAxisSize.min,
                      children: [
                        GlassSurface(
                          borderRadius: 28,
                          fillColor: g.cardElevated,
                          borderColor: g.rimBright.withValues(alpha: g.isLight ? 0.85 : 0.40),
                          padding: const EdgeInsets.all(14),
                          child: const BradySlothIcon(size: 46),
                        ),
                        const SizedBox(height: 16),
                        Text(
                          'Ready when you are',
                          style: Theme.of(context).textTheme.titleMedium,
                        ),
                        const SizedBox(height: 6),
                        Padding(
                          padding: const EdgeInsets.symmetric(horizontal: 24),
                          child: Text(
                            'Ask anything, paint from a browser reference, or click Start Live Mic.',
                            textAlign: TextAlign.center,
                            style: Theme.of(context).textTheme.bodySmall,
                          ),
                        ),
                      ],
                    ),
                  ),
                )
              : ListView.builder(
                  controller: _scrollController,
                  padding: const EdgeInsets.fromLTRB(16, 14, 16, 10),
                  itemCount: _messages.length,
                  itemBuilder: (context, idx) {
                    final msg = _messages[idx];
                    final isUser = msg.sender.startsWith('You');
                    return Padding(
                      padding: const EdgeInsets.symmetric(vertical: 6),
                      child: Row(
                        mainAxisAlignment: isUser ? MainAxisAlignment.end : MainAxisAlignment.start,
                        crossAxisAlignment: CrossAxisAlignment.start,
                        children: [
                          if (!isUser) ...[
                            Container(
                              width: 34,
                              height: 34,
                              margin: const EdgeInsets.only(right: 10, top: 2),
                              padding: const EdgeInsets.all(5),
                              decoration: BoxDecoration(
                                shape: BoxShape.circle,
                                color: g.cardElevated,
                                border: Border.all(
                                  color: msg.isError
                                      ? g.errorBorder
                                      : g.rimBright.withValues(alpha: g.isLight ? 0.8 : 0.36),
                                  width: 1,
                                ),
                                boxShadow: [
                                  BoxShadow(color: g.shadowColor, blurRadius: 10, offset: const Offset(0, 3)),
                                ],
                              ),
                              child: const BradySlothIcon(),
                            ),
                          ],
                          Flexible(
                            child: ConstrainedBox(
                              constraints: const BoxConstraints(maxWidth: 740),
                              child: GlassSurface(
                                elevated: true,
                                customRadius: BorderRadius.only(
                                  topLeft: const Radius.circular(20),
                                  topRight: const Radius.circular(20),
                                  bottomLeft: Radius.circular(isUser ? 20 : 6),
                                  bottomRight: Radius.circular(isUser ? 6 : 20),
                                ),
                                // Chat boxes are noticeably MORE opaque glossy glass!
                                fillColor: msg.isError
                                    ? g.errorTint
                                    : isUser
                                        ? g.bubbleUser
                                        : g.bubbleAssistant,
                                borderColor: msg.isError
                                    ? g.errorBorder
                                    : isUser
                                        ? g.rimBright.withValues(alpha: g.isLight ? 0.88 : 0.44)
                                        : g.rimSubtle.withValues(alpha: g.isLight ? 0.90 : 0.24),
                                padding: const EdgeInsets.symmetric(horizontal: 16, vertical: 12),
                                child: Column(
                                  crossAxisAlignment: CrossAxisAlignment.start,
                                  children: [
                                    Row(
                                      mainAxisSize: MainAxisSize.min,
                                      children: [
                                        Text(
                                          msg.sender,
                                          style: TextStyle(
                                            fontFamily: BradyTheme.fontFamily,
                                            fontSize: 11.5,
                                            fontWeight: FontWeight.w600,
                                            color: msg.isError
                                                ? g.errorText
                                                : isUser
                                                    ? g.textPrimary
                                                    : g.textSecondary,
                                          ),
                                        ),
                                        if (msg.latencyMs != null && _expandedDetailsIndices.contains(idx)) ...[
                                          const SizedBox(width: 8),
                                          Text(
                                            '·  ${msg.latencyMs}ms${msg.route != null ? "  ·  ${msg.route}" : ""}',
                                            style: BradyTheme.mono(size: 10, color: g.textMuted),
                                          ),
                                        ],
                                      ],
                                    ),
                                    const SizedBox(height: 5),
                                    SelectableText(
                                      msg.text,
                                      style: Theme.of(context).textTheme.bodyMedium?.copyWith(
                                            color: msg.isError ? g.errorText : g.textPrimary,
                                          ),
                                    ),
                                    if (msg.isError && msg.retryPrompt != null) ...[
                                      const SizedBox(height: 8),
                                      Wrap(
                                        spacing: 6,
                                        children: [
                                          ActionChip(
                                            avatar: const Icon(Icons.refresh, size: 14),
                                            label: const Text('Try Again', style: TextStyle(fontSize: 11)),
                                            onPressed: () {
                                              _controller.text = msg.retryPrompt!;
                                              _sendMessage();
                                            },
                                          ),
                                          ActionChip(
                                            avatar: const Icon(Icons.wifi_off_outlined, size: 14),
                                            label: const Text('Use Offline Mode', style: TextStyle(fontSize: 11)),
                                            onPressed: () async {
                                              try {
                                                await widget.client.updateVoiceSettings(brainMode: 'local');
                                                if (mounted) {
                                                  setState(() => _voiceStatus = 'Switched to Offline mode.');
                                                }
                                              } catch (_) {}
                                            },
                                          ),
                                        ],
                                      ),
                                    ],
                                    if (msg.toolEvents.isNotEmpty) ...[
                                      const SizedBox(height: 9),
                                      Wrap(
                                        spacing: 6,
                                        runSpacing: 5,
                                        children: [
                                          for (final rawEv in msg.toolEvents)
                                            Builder(
                                              builder: (context) {
                                                final ev = rawEv as Map<String, dynamic>;
                                                final undoId = _eventUndoId(ev);
                                                final canUndo = undoId != null && !_undoneIds.contains(undoId);
                                                return Container(
                                                  padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 4),
                                                  decoration: BoxDecoration(
                                                    color: g.pillSurface,
                                                    borderRadius: BorderRadius.circular(18),
                                                    border: Border.all(color: g.rimSubtle, width: 1),
                                                  ),
                                                  child: Row(
                                                    mainAxisSize: MainAxisSize.min,
                                                    children: [
                                                      Icon(
                                                        _toolIcon((ev['tool'] ?? '').toString()),
                                                        size: 12,
                                                        color: g.textSecondary,
                                                      ),
                                                      const SizedBox(width: 5),
                                                      Text(
                                                        _friendlyEventLabel(ev),
                                                        style: TextStyle(
                                                          fontFamily: BradyTheme.fontFamily,
                                                          fontSize: 11,
                                                          color: g.textSecondary,
                                                        ),
                                                      ),
                                                      if (canUndo) ...[
                                                        const SizedBox(width: 6),
                                                        InkWell(
                                                          onTap: _sending ? null : () => _triggerInlineUndo(undoId),
                                                          child: Text(
                                                            'Undo',
                                                            style: TextStyle(
                                                              fontFamily: BradyTheme.fontFamily,
                                                              fontSize: 11,
                                                              fontWeight: FontWeight.w700,
                                                              color: g.statusOnline,
                                                            ),
                                                          ),
                                                        ),
                                                      ],
                                                    ],
                                                  ),
                                                );
                                              },
                                            ),
                                          InkWell(
                                            onTap: () {
                                              setState(() {
                                                if (_expandedDetailsIndices.contains(idx)) {
                                                  _expandedDetailsIndices.remove(idx);
                                                } else {
                                                  _expandedDetailsIndices.add(idx);
                                                }
                                              });
                                            },
                                            child: Padding(
                                              padding: const EdgeInsets.symmetric(horizontal: 6, vertical: 4),
                                              child: Text(
                                                _expandedDetailsIndices.contains(idx) ? 'Hide details' : 'Details',
                                                style: TextStyle(fontSize: 10.5, color: g.textMuted),
                                              ),
                                            ),
                                          ),
                                        ],
                                      ),
                                      if (_expandedDetailsIndices.contains(idx)) ...[
                                        const SizedBox(height: 6),
                                        for (final rawEv in msg.toolEvents)
                                          Text(
                                            '${(rawEv as Map<String, dynamic>)['tool']}',
                                            style: BradyTheme.mono(size: 10, color: g.textMuted),
                                          ),
                                      ],
                                    ],
                                  ],
                                ),
                              ),
                            ),
                          ),
                        ],
                      ),
                    );
                  },
                ),
        ),
        // Inline elevated plain-English visual approval glass banner
        if (widget.pendingToolApproval != null)
          Builder(
            builder: (context) {
              final req = widget.pendingToolApproval!;
              final disp = req['display'] as Map<String, dynamic>?;
              final title = (disp?['title'] ?? 'Allow ${req['tool']}?').toString();
              final body = (disp?['body'] ?? req['reason'] ?? '').toString();
              final cta = (disp?['cta'] ?? 'Approve').toString();
              final previewBytes = _decodePreviewImage(req['preview_image']);
              return Padding(
                padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 4),
                child: GlassSurface(
                  borderRadius: 18,
                  elevated: true,
                  fillColor: g.isLight
                      ? const Color(0xFFF3EFE8).withValues(alpha: 0.95)
                      : const Color(0xFF28251F).withValues(alpha: 0.94),
                  borderColor: g.statusOffline.withValues(alpha: 0.55),
                  padding: const EdgeInsets.all(12),
                  child: Column(
                    crossAxisAlignment: CrossAxisAlignment.start,
                    children: [
                      Row(
                        crossAxisAlignment: CrossAxisAlignment.start,
                        children: [
                          Icon(Icons.shield_outlined, size: 18, color: g.statusOffline),
                          const SizedBox(width: 10),
                          Expanded(
                            child: Column(
                              crossAxisAlignment: CrossAxisAlignment.start,
                              children: [
                                Text(title, style: Theme.of(context).textTheme.titleSmall),
                                if (body.isNotEmpty)
                                  Text(body, style: Theme.of(context).textTheme.bodySmall),
                              ],
                            ),
                          ),
                        ],
                      ),
                      const SizedBox(height: 8),
                      Row(
                        mainAxisAlignment: MainAxisAlignment.end,
                        children: [
                          TextButton(
                            onPressed: _sending ? null : () => _handleInlineApproval(false),
                            child: const Text('Not now'),
                          ),
                          const SizedBox(width: 6),
                          FilledButton(
                            onPressed: _sending ? null : () => _handleInlineApproval(true),
                            child: Text(cta),
                          ),
                        ],
                      ),
                      if (previewBytes != null) ...[
                        const SizedBox(height: 8),
                        ClipRRect(
                          borderRadius: BorderRadius.circular(10),
                          child: Image.memory(previewBytes, height: 110, fit: BoxFit.cover),
                        ),
                      ],
                    ],
                  ),
                ),
              );
            },
          ),
        if (_sending)
          Padding(
            padding: const EdgeInsets.fromLTRB(14, 2, 14, 4),
            child: GlassSurface(
              borderRadius: 14,
              elevated: false,
              fillColor: g.cardElevated,
              padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 6),
              child: Row(
                children: [
                  SizedBox(
                    width: 12,
                    height: 12,
                    child: CircularProgressIndicator(
                      strokeWidth: 1.8,
                      valueColor: AlwaysStoppedAnimation<Color>(g.textPrimary),
                    ),
                  ),
                  const SizedBox(width: 9),
                  Expanded(
                    child: Text(
                      _interrupting
                          ? 'Stopping current action...'
                          : 'Brady is working — type to redirect or press Stop',
                      maxLines: 1,
                      overflow: TextOverflow.ellipsis,
                      style: TextStyle(fontSize: 11.4, color: g.textSecondary),
                    ),
                  ),
                  TextButton.icon(
                    style: TextButton.styleFrom(
                      visualDensity: VisualDensity.compact,
                      padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 2),
                      foregroundColor: g.errorText,
                      backgroundColor: g.errorTint,
                    ),
                    onPressed: _interrupting ? null : () => _interruptActiveWork(),
                    icon: const Icon(Icons.stop_rounded, size: 15),
                    label: const Text('Stop', style: TextStyle(fontSize: 11.5, fontWeight: FontWeight.w600)),
                  ),
                ],
              ),
            ),
          ),
        // Quick action glass pills row
        SingleChildScrollView(
          scrollDirection: Axis.horizontal,
          padding: const EdgeInsets.fromLTRB(12, 6, 12, 4),
          child: Row(
            children: [
              _QuickActionPill(
                icon: Icons.brush_outlined,
                label: 'Paint Figure',
                highlighted: true,
                onTap: () {
                  _controller.text = 'Take a reference from my browser if open and draw a polished comic-ink Spider-Man mask in MS Paint';
                  _controller.selection = TextSelection.fromPosition(TextPosition(offset: _controller.text.length));
                },
              ),
              _QuickActionPill(
                icon: Icons.description_outlined,
                label: 'Web → Word',
                onTap: _runWebDigestQuickAction,
              ),
              for (final preset in const <MapEntry<String, String>>[
                MapEntry('Tile 2 Windows', 'Tile my active work apps side-by-side cleanly'),
                MapEntry('Sort Downloads', 'Plan smart content sorting for Downloads into Receipts, Design Assets, and Contracts'),
                MapEntry('Batch Rename', 'Preview chronological YYYY-MM-DD batch rename in Pictures'),
                MapEntry('PDF to Excel', 'Extract invoice details from PDFs in Downloads and prepare Excel rows'),
                MapEntry('Draft & Park', 'Read what is in my active message box and rewrite it politely without sending'),
              ])
                _QuickActionPill(
                  icon: Icons.auto_fix_high_outlined,
                  label: preset.key,
                  onTap: () {
                    _controller.text = preset.value;
                    _controller.selection = TextSelection.fromPosition(
                      TextPosition(offset: _controller.text.length),
                    );
                  },
                ),
            ],
          ),
        ),
        // Staged file attachment preview chip right above the composer
        if (_pendingAttachment != null)
          Padding(
            padding: const EdgeInsets.fromLTRB(14, 2, 14, 2),
            child: Align(
              alignment: Alignment.centerLeft,
              child: GlassSurface(
                borderRadius: 16,
                elevated: false,
                fillColor: g.cardElevated,
                borderColor: g.rimBright.withValues(alpha: g.isLight ? 0.8 : 0.35),
                padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 6),
                child: Row(
                  mainAxisSize: MainAxisSize.min,
                  children: [
                    Icon(Icons.insert_drive_file_outlined, size: 15, color: g.statusOnline),
                    const SizedBox(width: 6),
                    ConstrainedBox(
                      constraints: const BoxConstraints(maxWidth: 210),
                      child: Text(
                        _pendingAttachment!.name,
                        maxLines: 1,
                        overflow: TextOverflow.ellipsis,
                        style: TextStyle(fontSize: 11.8, fontWeight: FontWeight.w600, color: g.textPrimary),
                      ),
                    ),
                    const SizedBox(width: 6),
                    Text(
                      _pendingAttachment!.formattedSize,
                      style: TextStyle(fontSize: 11, color: g.textMuted),
                    ),
                    const SizedBox(width: 6),
                    InkWell(
                      borderRadius: BorderRadius.circular(12),
                      onTap: () => setState(() => _pendingAttachment = null),
                      child: Icon(Icons.close_rounded, size: 16, color: g.textSecondary),
                    ),
                  ],
                ),
              ),
            ),
          ),
        // Elevated more-opaque rounded glass composer bar
        Padding(
          padding: const EdgeInsets.fromLTRB(12, 4, 12, 12),
          child: GlassSurface(
            borderRadius: 28,
            elevated: true,
            fillColor: g.composerSurface,
            borderColor: g.rimBright.withValues(alpha: g.isLight ? 0.90 : 0.34),
            padding: const EdgeInsets.symmetric(horizontal: 5, vertical: 3),
            child: Row(
              children: [
                IconButton(
                  tooltip: 'Background tasks (|||)',
                  visualDensity: VisualDensity.compact,
                  constraints: const BoxConstraints(minWidth: 34, minHeight: 34),
                  padding: EdgeInsets.zero,
                  icon: _VerticalBarsIcon(color: g.textSecondary, height: 15),
                  onPressed: _onBackgroundTasksPressed,
                ),
                GestureDetector(
                  onLongPress: _sending ? null : () => _showPastePathFallbackDialog(),
                  child: IconButton(
                    tooltip: 'Attach file (long-press to paste path)',
                    visualDensity: VisualDensity.compact,
                    constraints: const BoxConstraints(minWidth: 34, minHeight: 34),
                    padding: EdgeInsets.zero,
                    icon: Icon(
                      Icons.attach_file_rounded,
                      size: 19,
                      color: _pendingAttachment != null ? g.statusOnline : g.textSecondary,
                    ),
                    onPressed: _sending ? null : _stageAttachmentFromPicker,
                  ),
                ),
                Expanded(
                  child: TextField(
                    controller: _controller,
                    textInputAction: TextInputAction.send,
                    onSubmitted: (_) => _sendMessage(),
                    style: TextStyle(color: g.textPrimary, fontSize: 13.5),
                    decoration: InputDecoration(
                      hintText: (Platform.isAndroid || Platform.isIOS)
                          ? 'Ask Brady anything...'
                          : 'Ask Brady anything (Alt+Space quick bar · Esc Esc stops immediately)…',
                      hintStyle: TextStyle(color: g.textMuted, fontSize: 13.0),
                      filled: false,
                      border: InputBorder.none,
                      enabledBorder: InputBorder.none,
                      focusedBorder: InputBorder.none,
                      contentPadding: const EdgeInsets.symmetric(horizontal: 5, vertical: 10),
                      isDense: true,
                    ),
                  ),
                ),
                IconButton(
                  tooltip: '1-Turn voice command',
                  visualDensity: VisualDensity.compact,
                  constraints: const BoxConstraints(minWidth: 34, minHeight: 34),
                  padding: EdgeInsets.zero,
                  icon: Icon(Icons.mic_none_rounded, size: 19.5, color: g.textSecondary),
                  onPressed: (_micBusy || _sending || _liveMicActive) ? null : _triggerSingleMic,
                ),
                const SizedBox(width: 2),
                ValueListenableBuilder<TextEditingValue>(
                  valueListenable: _controller,
                  builder: (context, val, _) {
                    final showStop = _sending && val.text.trim().isEmpty;
                    return Material(
                      color: showStop ? g.errorTint : g.primaryButtonBg,
                      shape: CircleBorder(
                        side: showStop ? BorderSide(color: g.errorBorder, width: 1.0) : BorderSide.none,
                      ),
                      child: InkWell(
                        customBorder: const CircleBorder(),
                        onTap: () {
                          if (showStop) {
                            _interruptActiveWork();
                          } else {
                            _sendMessage();
                          }
                        },
                        child: Container(
                          width: 40,
                          height: 40,
                          alignment: Alignment.center,
                          child: Icon(
                            showStop ? Icons.stop_rounded : Icons.arrow_upward_rounded,
                            size: 20,
                            color: showStop ? g.errorText : g.primaryButtonFg,
                          ),
                        ),
                      ),
                    );
                  },
                ),
              ],
            ),
          ),
        ),
      ],
    );
  }
}

class _GlassActionPill extends StatelessWidget {
  final bool active;
  final Color? highlightColor;
  final IconData icon;
  final String label;
  final bool compact;
  final VoidCallback? onTap;

  const _GlassActionPill({
    required this.active,
    this.highlightColor,
    required this.icon,
    required this.label,
    this.compact = false,
    required this.onTap,
  });

  @override
  Widget build(BuildContext context) {
    final g = BradyTheme.glassOf(context);
    final bg = active
        ? (highlightColor != null ? highlightColor!.withValues(alpha: 0.24) : g.pillActiveBg)
        : g.pillSurface;
    final fg = active
        ? (highlightColor != null ? g.textPrimary : g.pillActiveFg)
        : (onTap == null ? g.textMuted : g.textPrimary);
    final border = active
        ? (highlightColor ?? g.rimBright).withValues(alpha: 0.65)
        : g.rimSubtle;

    return Material(
      color: Colors.transparent,
      child: InkWell(
        borderRadius: BorderRadius.circular(22),
        onTap: onTap,
        child: AnimatedContainer(
          duration: const Duration(milliseconds: 220),
          padding: EdgeInsets.symmetric(horizontal: compact ? 8 : 12, vertical: 7),
          decoration: BoxDecoration(
            color: bg,
            borderRadius: BorderRadius.circular(22),
            border: Border.all(color: border, width: 1),
          ),
          child: Row(
            mainAxisSize: compact ? MainAxisSize.max : MainAxisSize.min,
            mainAxisAlignment: MainAxisAlignment.center,
            children: [
              Icon(icon, size: compact ? 14 : 15, color: fg),
              const SizedBox(width: 5),
              Flexible(
                child: Text(
                  label,
                  maxLines: 1,
                  overflow: TextOverflow.ellipsis,
                  style: TextStyle(
                    fontFamily: BradyTheme.fontFamily,
                    fontSize: compact ? 11.4 : 11.8,
                    fontWeight: FontWeight.w600,
                    color: fg,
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

class _QuickActionPill extends StatelessWidget {
  final IconData icon;
  final String label;
  final bool highlighted;
  final VoidCallback onTap;

  const _QuickActionPill({
    required this.icon,
    required this.label,
    this.highlighted = false,
    required this.onTap,
  });

  @override
  Widget build(BuildContext context) {
    final g = BradyTheme.glassOf(context);
    return Padding(
      padding: const EdgeInsets.only(right: 7),
      child: Material(
        color: Colors.transparent,
        child: InkWell(
          borderRadius: BorderRadius.circular(20),
          onTap: onTap,
          child: Container(
            padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 6.5),
            decoration: BoxDecoration(
              color: highlighted ? g.primaryButtonBg : g.pillSurface,
              borderRadius: BorderRadius.circular(20),
              border: Border.all(
                color: highlighted
                    ? g.rimBright
                    : g.rimSubtle.withValues(alpha: g.isLight ? 0.8 : 0.25),
                width: 1,
              ),
              boxShadow: [
                BoxShadow(
                  color: g.shadowColor.withValues(alpha: g.isLight ? 0.08 : 0.22),
                  blurRadius: 8,
                  offset: const Offset(0, 3),
                ),
              ],
            ),
            child: Row(
              mainAxisSize: MainAxisSize.min,
              children: [
                Icon(
                  icon,
                  size: 13.5,
                  color: highlighted ? g.primaryButtonFg : g.textSecondary,
                ),
                const SizedBox(width: 6),
                Text(
                  label,
                  style: TextStyle(
                    fontFamily: BradyTheme.fontFamily,
                    fontSize: 11.2,
                    fontWeight: FontWeight.w600,
                    color: highlighted ? g.primaryButtonFg : g.textPrimary,
                  ),
                ),
              ],
            ),
          ),
        ),
      ),
    );
  }
}
